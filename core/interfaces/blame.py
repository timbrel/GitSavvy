from __future__ import annotations
import codecs
from dataclasses import dataclass
from functools import lru_cache
import os
import re
from collections import defaultdict
from itertools import chain, groupby, zip_longest
import unicodedata

import sublime
from sublime_plugin import EventListener

from .. import history_navigation as revision_nav
from . import util as interface_util
from ..commands.navigate import GsNavigateBase
from ..fns import filter_
from ..file_history import FileRevision
from ..git_mixins.history import CommitInfo, LogEntry, is_dynamic_ref
from ..runtime import enqueue_on_ui, enqueue_on_worker, on_worker, run_as_text_command, throttled
from ..ui_mixins.quick_panel import PanelCommandMixin, show_log_panel
from ..types import CommitHash, FullHash, FullPath, LineNo, Row, ShortHash, ShortPath
from ..view import create_scratch_view, scroll_to_pt, y_offset, Position
from GitSavvy.core import app_state
from GitSavvy.core.dates import fuzzy
from GitSavvy.core.base_commands import GsTextCommand
from GitSavvy.core.caches import cached
from GitSavvy.core.utils import flash, focus_view
from GitSavvy.core.view import replace_view_content


__all__ = (
    "gs_blame",
    "gs_blame_open_log",
    "gs_blame_refresh",
    "gs_blame_action",
    "gs_blame_open_commit",
    "gs_blame_open_previous_commit",
    "gs_blame_open_next_commit",
    "gs_blame_open_commit_before_cursor_commit",
    "gs_blame_focus_commit",
    "gs_blame_return_to_newer_commit",
    "gs_blame_open_file_at_current_commit",
    "gs_blame_open_file_at_cursor_commit",
    "gs_blame_open_file_on_working_dir",
    "gs_blame_toggle_setting",
    "gs_blame_toggle_format",
    "gs_blame_toggle_verbose_format",
    "gs_blame_open_graph_context",
    "gs_blame_navigate_chunk",
    "gs_blame_navigate_head",
    "GsBlameController",
)


from typing import cast, DefaultDict, Dict, Literal, Iterator, NamedTuple
from typing_extensions import TypeAlias


"""
Blame data flows through three shapes:

Parse `git blame --porcelain` into a list of `BlamedLine` records,
one for each line (1..EOF) in the source file we blame, plus a
commit metadata table (`_CommitsByHash`).

Render those parsed records into verbose blame text.  The rendered view
can have more rows than the source file because commit metadata appears on
the left side of a chunk.

While rendering, collect compact `BlameRowInfo` records keyed by rendered
view row.  That row map lets cursor commands answer "which commit/line am
I on?" without reparsing buffer text, and is small enough to persist on
the view across plugin reloads.
"""


BlamedCommit: TypeAlias = 'ShortHash | Literal[""]'


class BlamedLine(NamedTuple):
    contents: str
    commit_hash: BlamedCommit
    lineno: LineNo
    origin_path: ShortPath | None = None
    origin_lineno: LineNo | None = None


_CommitInfo: TypeAlias = DefaultDict[str, str]
_CommitsByHash: TypeAlias = DefaultDict[FullHash, _CommitInfo]
_RenderedCommitInfo: TypeAlias = "list[str]"
_CompactBlameFormat: TypeAlias = 'Literal["hash", "message", "date", "author"]'
_BlameFormat: TypeAlias = 'Literal["hash", "message", "date", "author", "verbose"]'


class BlameRowInfo(NamedTuple):
    # This is the persistable subset of `BlamedLine`: the source contents already
    # live in the view buffer, so settings only store cursor/navigation data.
    commit_hash: BlamedCommit
    lineno: LineNo
    origin_path: ShortPath | None = None
    origin_lineno: LineNo | None = None


BlameInfoByRow: TypeAlias = Dict[Row, BlameRowInfo]


@dataclass
class NavigationInfo:
    source_start_column: int
    by_row: BlameInfoByRow

    def commit_hash_for_row(self, row: Row) -> BlamedCommit:
        blame_info = self.by_row.get(row)
        return blame_info.commit_hash if blame_info else ""

    def lineno_for_row(self, row: Row) -> LineNo:
        blame_info = self.by_row.get(row)
        return blame_info.lineno if blame_info else 1

    def point_for_lineno(self, view: sublime.View, lineno: LineNo) -> int | None:
        row = self.row_for_lineno(lineno)
        if row is None:
            return None
        return view.text_point(row, self.source_start_column)

    def row_for_lineno(self, lineno: LineNo) -> Row | None:
        for row, blame_info in sorted(self.by_row.items()):
            if blame_info.lineno == lineno:
                return row
        return None


class RenderResult(NamedTuple):
    content: str
    navigation_info: NavigationInfo


class GsBlameController(EventListener):
    def on_close(self, view: sublime.View) -> None:
        _navigation_info_by_view_id.pop(view.id(), None)


BLAME_NAVIGATION_INFO_KEY = "git_savvy.blame_navigation_info"
BLAME_HISTORICAL_PATH = "git_savvy.blame_view.historical_filepath"
BLAME_FORMAT_SETTING = "git_savvy.blame_view.format"
LAST_BLAME_FORMAT_KEY = "last_blame_format"
LAST_COMPACT_BLAME_FORMAT_KEY = "last_compact_blame_format"
COMPACT_BLAME_FORMATS: tuple[_CompactBlameFormat, ...] = ("hash", "date", "message", "author")
DEFAULT_BLAME_FORMAT: _CompactBlameFormat = COMPACT_BLAME_FORMATS[0]
UNCOMMITTED_HASHES = {"0" * 40, "0" * 64}
BLAME_TITLE = "BLAME: {}{}"
_navigation_info_by_view_id: Dict[sublime.ViewId, NavigationInfo] = {}


def commit_under_cursor(view: sublime.View) -> BlamedCommit:
    row, _ = view.rowcol(cursor_pos(view))
    return navigation_info_for_view(view).commit_hash_for_row(row)


def current_lineno(view: sublime.View) -> LineNo:
    row, _ = view.rowcol(cursor_pos(view))
    return navigation_info_for_view(view).lineno_for_row(row)


def cursor_pos(view: sublime.View) -> int:
    try:
        return view.sel()[0].b
    except Exception:
        return 0


def navigation_info_for_view(view: sublime.View) -> NavigationInfo:
    view_id = view.id()
    try:
        return _navigation_info_by_view_id[view_id]
    except KeyError:
        navigation_info = _navigation_info_by_view_id[view_id] = \
            restore_navigation_info(view)
        return navigation_info


def remember_navigation_info(
    view: sublime.View,
    navigation_info: NavigationInfo
) -> None:
    _navigation_info_by_view_id[view.id()] = navigation_info
    view.settings().set(
        BLAME_NAVIGATION_INFO_KEY,
        serialize_navigation_info(navigation_info)
    )


def restore_navigation_info(view: sublime.View) -> NavigationInfo:
    stored_navigation_info: dict = view.settings().get(BLAME_NAVIGATION_INFO_KEY, {})
    stored_row_info = stored_navigation_info.get("row_info", [])
    return NavigationInfo(
        stored_navigation_info.get("source_start_column", 0),
        {
            row: BlameRowInfo(*info)
            for row, *info in stored_row_info
        }
    )


def serialize_navigation_info(navigation_info: NavigationInfo) -> dict[str, object]:
    return {
        "source_start_column": navigation_info.source_start_column,
        "row_info": [
            (row, *blame_info)
            for row, blame_info in navigation_info.by_row.items()
        ]
    }


def blame_format_for_view(view: sublime.View) -> _BlameFormat:
    default = last_blame_format()
    blame_format: _BlameFormat = view.settings().get(BLAME_FORMAT_SETTING, default)
    if blame_format in COMPACT_BLAME_FORMATS or blame_format == "verbose":
        return blame_format
    return default


def remember_blame_format(blame_format: _BlameFormat) -> None:
    app_state.set(LAST_BLAME_FORMAT_KEY, blame_format)
    if blame_format in COMPACT_BLAME_FORMATS:
        app_state.set(LAST_COMPACT_BLAME_FORMAT_KEY, blame_format)


def last_blame_format() -> _BlameFormat:
    blame_format = app_state.get(LAST_BLAME_FORMAT_KEY, DEFAULT_BLAME_FORMAT)
    if blame_format in COMPACT_BLAME_FORMATS or blame_format == "verbose":
        return blame_format
    return DEFAULT_BLAME_FORMAT


def last_compact_blame_format() -> _CompactBlameFormat:
    blame_format = app_state.get(LAST_COMPACT_BLAME_FORMAT_KEY, DEFAULT_BLAME_FORMAT)
    if blame_format in COMPACT_BLAME_FORMATS:
        return blame_format
    return DEFAULT_BLAME_FORMAT


def scroll_to_lineno(
    view: sublime.View,
    lineno: LineNo,
    y_offset_: float | None
) -> None:
    point = select_blame_line(view, lineno)
    if point is None:
        return

    if y_offset_ is not None:
        scroll_to_pt(view, point, y_offset_)
    else:
        view.show(point)


def select_blame_line(view: sublime.View, lineno: LineNo) -> int | None:
    point = navigation_info_for_view(view).point_for_lineno(view, lineno)
    if point is None:
        return None

    view.sel().clear()
    view.sel().add(sublime.Region(point))
    return point


def compute_identifier_for_view(view: sublime.View) -> tuple | None:
    settings = view.settings()
    return (
        settings.get('git_savvy.repo_path'),
        settings.get('git_savvy.file_path'),
        settings.get('git_savvy.commit_hash'),
        settings.get(BLAME_HISTORICAL_PATH),
    ) if settings.get('git_savvy.blame_view') else None


class gs_blame(GsTextCommand):
    def run(
        self,
        edit,
        file_path: FullPath = None,
        repo_path: str = None,
        commit_hash: ShortHash | FullHash | Literal["HEAD"] | None = None,
        position: Position = None,
        historical_filepath: FullPath | None = None
    ):
        if not repo_path:
            repo_path = self.repo_path
        if not file_path:
            file_path = self.file_path
            if not file_path:
                flash(self.view, "Can't extract a file name from the view.")
                return

        if commit_hash == "HEAD":
            commit_hash = self.get_commit_hash_for_head()
            historical_filepath = historical_filepath or file_path

        commit_hash_: ShortHash | None = (
            self.to_short_hash(commit_hash)
            if commit_hash else
            None
        )
        active_view = self.view
        av_settings = active_view.settings()
        blame_format = blame_format_for_view(active_view)

        revision = None
        if commit_hash_:
            historical_filepath = historical_filepath or self.check_path_from_head(file_path, commit_hash_)
            revision = FileRevision(commit_hash_, historical_filepath)

        if position:
            position = Position(*position) if position else None
            lineno = position.row + 1
            offset = position.offset

        elif av_settings.get("git_savvy.blame_view"):
            lineno = map_blame_lineno(
                self, shown_revision(self), revision, current_lineno(active_view), file_path
            )
            offset = None

        elif (source := active_view.file_name()) and os.path.normcase(source) == os.path.normcase(file_path):
            row, _ = active_view.rowcol(cursor_pos(active_view))
            if revision:
                lineno = self.reverse_find_matching_lineno_between_files(
                    revision,
                    (None, file_path),
                    row + 1
                )
            else:
                lineno = row + 1
            offset = None

        else:
            # A graph row (or a cursor in another file) is not a source line.
            lineno, offset = 1, None

        this_id = (
            repo_path,
            file_path,
            commit_hash_,
            historical_filepath,
        )
        for view in self.window.views():
            if compute_identifier_for_view(view) == this_id:
                if commit_hash_:
                    revision_nav.inherit_navigation(active_view, view, commit_hash_)
                focus_view(view)
                run_as_text_command(scroll_to_lineno, view, lineno, offset)
                break
        else:
            view = create_scratch_view(
                self.window,
                "blame",
                {
                    "syntax": "Packages/GitSavvy/syntax/blame.sublime-syntax",
                    "git_savvy.repo_path": repo_path,
                    "git_savvy.file_path": file_path,
                    "git_savvy.commit_hash": commit_hash_,
                    BLAME_HISTORICAL_PATH: historical_filepath,
                    "git_savvy.blame_view.ignore_whitespace":
                        av_settings.get("git_savvy.blame_view.ignore_whitespace", False),
                    "git_savvy.blame_view.detect_move_or_copy_within":
                        av_settings.get("git_savvy.blame_view.detect_move_or_copy_within", None),
                    BLAME_FORMAT_SETTING: blame_format,
                    "git_savvy.original_syntax": av_settings.get('syntax')
                }
            )

            if commit_hash_:
                revision_nav.inherit_navigation(active_view, view, commit_hash_)
            view.run_command("gs_blame_refresh", {"scroll_to": (lineno, offset)})
            interface_util.handle_vintageous(view)


class gs_blame_open_log(GsTextCommand):
    """
    Show a panel of commits of this blamed file and live-preview
    highlighted commits in the current blame view.
    """
    selected_index: int = 0

    @on_worker
    def run(self, edit: sublime.Edit) -> None:
        assert self.file_path
        view = self.view
        self.initial_revision = shown_revision(self)
        self.initial_commit = self.initial_revision.commit_hash if self.initial_revision else None
        self.initial_lineno = current_lineno(view)
        self.initial_y_offset = y_offset(view, cursor_pos(view))
        file_path = self.file_path
        shown_commit = self.initial_commit

        if shown_commit:
            try:
                nav = revision_nav.navigation_for(view)
                branch_hint = nav.branch_for(shown_commit, self.get_branch_hint_for_commit)
            except ValueError:
                branch_hint = shown_commit
        else:
            branch_hint = None

        tip = self.resolve(branch_hint or "HEAD")
        if self.initial_revision:
            file_path = self.check_path_at_newer_commit(self.initial_revision, tip)
        self.log_anchor = FileRevision(tip, file_path)
        entries = self.log_generator(
            file_path=file_path,
            branch=tip,
            follow=True,
            topo_order=True
        )

        leading = [self.workdir_log_entry()]
        if shown_commit:
            for idx, entry in enumerate(entries):
                leading.append(entry)
                if entry.long_hash.startswith(shown_commit):
                    self.selected_index = idx + 1
                    break
            else:
                flash(self.view, f"No commits found for {self.to_short_path(file_path)}.")
                return

        enqueue_on_ui(
            show_log_panel,
            chain(leading, entries),
            self.on_done,
            selected_index=self.selected_index,
            on_highlight=self.on_highlight
        )

    def workdir_log_entry(self) -> LogEntry:
        short_hash_length = self.get_short_hash_length()
        placeholder = (".-" * short_hash_length)[:short_hash_length]
        return LogEntry(
            placeholder,   # type: ignore[arg-type] # quick'n'dirty
            "",            # type: ignore[arg-type]
            "", "HEAD / WORKTREE", "", "", "", "")

    def on_done(self, commit) -> None:
        if commit is not None:
            return  # nothing further to do as we already updated `on_highlight`

        # Revert
        set_shown_revision(self.view, self.initial_revision)
        self.view.run_command("gs_blame_refresh", {
            "scroll_to": (self.initial_lineno, self.initial_y_offset)
        })

    @lru_cache(1)
    def on_highlight(self, commit) -> None:
        if commit is not None:
            sublime.set_timeout_async(throttled(self._on_highlight, commit), 10)

    def _on_highlight(self, commit) -> None:
        assert self.file_path
        view = self.view
        target = None
        if commit:
            commit = self.to_short_hash(commit)
            target = FileRevision(commit, self.check_path_at_older_commit(self.log_anchor, commit))
        lineno = map_blame_lineno(self, shown_revision(self), target, current_lineno(view), self.file_path)
        set_shown_revision(view, target)
        view.run_command("gs_blame_refresh", {
            "scroll_to": (lineno, y_offset(view, cursor_pos(view)))
        })


class gs_blame_refresh(GsTextCommand):
    _highlighted_count = 0  # to be implemented
    _original_color_scheme = None  # to be implemented
    _theme = None  # to be implemented
    _detect_move_or_copy_dict = {
        "file": "-M",
        "commit": "-C",
        "all_commits": "-CCC"
    }

    def run(self, edit, scroll_to: tuple[int, float | None] | None = None) -> None:
        settings = self.view.settings()
        file_path: FullPath = settings.get("git_savvy.file_path")
        commit_hash: ShortHash | None = settings.get("git_savvy.commit_hash", None)

        enqueue_on_worker(self.update_commit_details, commit_hash, file_path)

        within_what = settings.get("git_savvy.blame_view.detect_move_or_copy_within")
        if not within_what:
            within_what = self.app_settings.get("blame_detect_move_or_copy_within")

        blame_format = blame_format_for_view(self.view)
        remember_blame_format(blame_format)

        rendered_blame = self.render_blame(
            revision.filename if (revision := shown_revision(self)) else file_path,
            commit_hash,
            blame_format,
            ignore_whitespace=settings.get("git_savvy.ignore_whitespace", False),
            detect_options=self._detect_move_or_copy_dict[within_what]
        )
        content = rendered_blame.content
        remember_navigation_info(self.view, rendered_blame.navigation_info)

        # only if the content changes
        if content == self.view.substr(sublime.Region(0, self.view.size())):
            if scroll_to is not None:
                lineno, initial_y_offset = scroll_to
                scroll_to_lineno(self.view, lineno, initial_y_offset)
            return

        was_empty = self.view.size() == 0
        # store viewport for later restoration
        if len(self.view.sel()) > 0:
            yoffset = y_offset(self.view, self.view.sel()[0].begin())
        else:
            yoffset = 0

        replace_view_content(self.view, content)

        initial_y_offset = None
        if scroll_to is not None:
            lineno, initial_y_offset = scroll_to
            select_blame_line(self.view, lineno)

        if len(self.view.sel()) > 0:
            if initial_y_offset is not None:
                scroll_to_pt(self.view, self.view.sel()[0].begin(), initial_y_offset)
            elif was_empty:
                # if it was opened as a new file
                self.view.show_at_center(self.view.line(self.view.sel()[0].begin()).begin())
            else:
                scroll_to_pt(self.view, self.view.sel()[0].begin(), yoffset)

    def update_commit_details(
        self,
        commit_hash: ShortHash | None,
        file_path: FullPath
    ) -> None:
        if commit_hash:
            commit_details = self.commit_subject_and_date(commit_hash)
            self.update_title(commit_details, file_path)
            self.update_status_bar(commit_details)
        else:
            self.view.set_name(BLAME_TITLE.format(self.to_short_path(file_path), ""))

    def update_status_bar(self, commit_details: CommitInfo) -> None:
        view = self.view
        settings = view.settings()
        window = view.window()
        if not window:
            return
        message = "On commit {}{}{}".format(
            commit_details.short_hash,
            f": {commit_details.subject}" if commit_details.subject else "",
            f" ({commit_details.date})" if commit_details.date else "")

        # Status messages are only temporary shown and in this case
        # the roundabout 4 seconds just aren't enough. Loop here to
        # extend Sublime Text's hardcoded duration.
        def sink(n=0):
            if (
                view != window.active_view()
                or commit_details.short_hash != settings.get("git_savvy.commit_hash")
            ):
                return

            flash(self.view, message)
            if n < 4:
                sublime.set_timeout_async(lambda: sink(n + 1), 3000)

        sink()

    def update_title(self, commit_details: CommitInfo, file_path: str) -> None:
        details = ", ".join(filter_((commit_details.subject, commit_details.date)))
        message = "{}{}".format(
            commit_details.short_hash,
            f" {details}" if details else ""
        )
        self.view.set_name(BLAME_TITLE.format(
            self.to_short_path(file_path),
            f", {message}"
        ))

    def render_blame(
        self,
        file_path: FullPath,
        commit_hash: ShortHash | None,
        blame_format: _BlameFormat,
        ignore_whitespace=False,
        detect_options=None
    ) -> RenderResult:
        blamed_lines, commits = self._run_blame_and_parse(
            file_path, commit_hash, ignore_whitespace, detect_options
        )
        if blame_format == "verbose":
            return self._verbose_format_blame(commit_hash, blamed_lines, commits)
        return self._compact_format_blame(blame_format, commit_hash, blamed_lines, commits)

    @cached(not_if={"commit_hash": is_dynamic_ref})
    def _run_blame_and_parse(
        self,
        file_path: FullPath,
        commit_hash: ShortHash | None,
        ignore_whitespace=False,
        detect_options=None
    ):
        blame_porcelain = self.git(
            "blame", "-p", '-w' if ignore_whitespace else None, detect_options,
            commit_hash, "--", file_path
        )
        return self.parse_blame(blame_porcelain.split('\n'))

    def _verbose_format_blame(self, commit_hash: ShortHash | None, blamed_lines, commits) -> RenderResult:
        commit_infos = {
            commit["short_hash"]: self.short_commit_info(commit, current_commit_hash=commit_hash)
            for commit in commits.values()
        }

        blame_chunks = tuple(self.group_consecutive_lines(blamed_lines))

        longest_commit_line = max(
            (line
             for commit_info in commit_infos.values()
             for line in commit_info),
            key=len)

        longest_code_line = max(
            (line.contents for chunk in blame_chunks for line in chunk),
            key=len
        )

        line_number_width = line_number_width_for_blame_chunks(blame_chunks)

        source_column = source_column_for_left_pad(
            len(longest_commit_line),
            line_number_width
        )

        spacer = (
            "-" * len(longest_commit_line) +
            " | " +
            "-" * (line_number_width + 1 + len(longest_code_line)) +
            "\n"
        )

        content_parts: list[str] = []
        blame_info_by_row: BlameInfoByRow = {}
        last_blame_info: BlameRowInfo | None = None
        row = 0
        for idx, chunk in enumerate(blame_chunks):
            if idx:
                content_parts.append(spacer)
                if last_blame_info:
                    blame_info_by_row[row] = last_blame_info
                row += 1

            chunk_lines, chunk_blame_info_by_row = self.format_blame_chunk(
                chunk,
                commit_infos[chunk[0].commit_hash],
                len(longest_commit_line),
                line_number_width,
                row
            )
            content_parts.extend(chunk_lines)
            blame_info_by_row.update(chunk_blame_info_by_row)
            last_blame_info = blame_row_info(chunk[-1])
            row += len(chunk_lines)

        return RenderResult(
            "".join(content_parts),
            NavigationInfo(source_column, blame_info_by_row)
        )

    def _compact_format_blame(
        self,
        blame_format: _CompactBlameFormat,
        commit_hash: ShortHash | None,
        blamed_lines,
        commits
    ) -> RenderResult:
        commit_infos = {
            commit["short_hash"]: self.compact_commit_info(
                commit, blame_format, current_commit_hash=commit_hash
            )
            for commit in commits.values()
        }
        blame_chunks = tuple(self.group_consecutive_lines(blamed_lines))
        line_number_width = line_number_width_for_blame_chunks(blame_chunks)
        left_pad = max(
            default_compact_blame_left_pad(commits),
            max(len(line) for line in commit_infos.values())
        )
        source_column = source_column_for_left_pad(left_pad, line_number_width)

        content_parts: list[str] = []
        blame_info_by_row: BlameInfoByRow = {}
        row = 0
        for chunk in blame_chunks:
            commit_info = commit_infos[chunk[0].commit_hash]
            for idx, blame_line in enumerate(chunk):
                right = "{lineno: >{width}} {contents}".format(
                    lineno=blame_line.lineno,
                    width=line_number_width,
                    contents=blame_line.contents
                )
                left = commit_info if idx == 0 else ""
                content_parts.append("{left: <{left_pad}} | {right}\n".format(
                    left=left,
                    left_pad=left_pad,
                    right=right
                ))
                blame_info_by_row[row] = blame_row_info(blame_line)
                row += 1

        return RenderResult(
            "".join(content_parts),
            NavigationInfo(source_column, blame_info_by_row)
        )

    def parse_blame(
        self,
        blame_porcelain: list[str]
    ) -> tuple[list[BlamedLine], _CommitsByHash]:
        if blame_porcelain[-1] == '':
            blame_porcelain = blame_porcelain[:-1]

        lines_iter = iter(blame_porcelain)

        blamed_lines: list[BlamedLine] = []
        commits: _CommitsByHash = defaultdict(lambda: defaultdict(str))

        for line in lines_iter:
            match = re.match(
                r"(?P<commit>[0-9a-f]{40}|[0-9a-f]{64}) (?P<origin_lineno>\d+) (?P<lineno>\d+)(?: \d+)?",
                line
            )
            assert match
            commit_hash = FullHash(match["commit"])
            lineno = int(match["lineno"])
            short_hash: BlamedCommit = (
                ""
                if commit_hash in UNCOMMITTED_HASHES
                else self.to_short_hash(commit_hash)
            )
            commits[commit_hash]["short_hash"] = short_hash
            commits[commit_hash]["long_hash"] = commit_hash

            next_line = next(lines_iter)
            while not next_line.startswith("\t"):
                # Iterate through header keys and values.
                k, sep, v = next_line.partition(" ")
                if sep:
                    if k == "filename" and v.startswith('"'):
                        v = self.strict_decode(cast(bytes, codecs.escape_decode(v[1:-1].encode("utf-8"))[0]))
                    commits[commit_hash][k] = v
                next_line = next(lines_iter)

            # If `next_lines` starts with a tab (and breaks out of the above
            # while loop), it is an actual line of code.  The line following
            # that will be a new header or the end of the file.
            blamed_lines.append(BlamedLine(
                # Strip tab character.
                contents=unicodedata.normalize("NFC", next_line[1:]),
                commit_hash=short_hash,
                lineno=lineno,
                origin_path=ShortPath(commits[commit_hash]["filename"]),
                origin_lineno=int(match["origin_lineno"])))

        return blamed_lines, commits

    def group_consecutive_lines(
        self,
        blamed_lines: list[BlamedLine]
    ) -> Iterator[list[BlamedLine]]:
        for _, lines in groupby(blamed_lines, lambda line: line.commit_hash):
            yield list(lines)

    def short_commit_info(
        self,
        commit: _CommitInfo,
        current_commit_hash: ShortHash | None
    ) -> _RenderedCommitInfo:
        if commit["long_hash"] in UNCOMMITTED_HASHES:
            return ["Not committed yet"]

        summary = truncate_commit_info(commit["summary"])
        author_info = commit["author"] + " " + commit["author-mail"]
        if len(author_info) > 40:
            author_info = author_info[:37] + "..."
        time_stamp = fuzzy(commit["author-time"]) if commit["author-time"] else ""

        commit_hash = commit["short_hash"]
        if current_commit_hash and commit["long_hash"].startswith(current_commit_hash):
            commit_hash += "  (CURRENT COMMIT)"
        return [summary, commit_hash, author_info, time_stamp]

    def compact_commit_info(
        self,
        commit: _CommitInfo,
        blame_format: _CompactBlameFormat,
        current_commit_hash: ShortHash | None
    ) -> str:
        if commit["long_hash"] in UNCOMMITTED_HASHES:
            return "Not committed yet"

        if blame_format == "hash":
            commit_hash = commit["short_hash"]
            if current_commit_hash and commit["long_hash"].startswith(current_commit_hash):
                commit_hash += " (CURRENT)"
            return commit_hash
        if blame_format == "message":
            return truncate_commit_info(commit["summary"])
        if blame_format == "date":
            return fuzzy(commit["author-time"]) if commit["author-time"] else ""
        return truncate_commit_info(commit["author"])

    def format_blame_chunk(
        self,
        chunk: list[BlamedLine],
        commit_info: _RenderedCommitInfo,
        left_pad: int,
        line_number_width: int,
        row_offset: Row
    ) -> tuple[list[str], BlameInfoByRow]:
        lines: list[str] = []
        blame_info_by_row: BlameInfoByRow = {}
        current_blame_info = blame_row_info(chunk[0])
        for row, (left, blame_line) in enumerate(
            zip_longest(commit_info, chunk),
            start=row_offset
        ):
            if blame_line is not None:
                current_blame_info = blame_row_info(blame_line)
                right = "{lineno: >{width}} {contents}".format(
                    lineno=blame_line.lineno,
                    width=line_number_width,
                    contents=blame_line.contents
                )
            else:
                right = ""

            blame_info_by_row[row] = current_blame_info
            lines.append("{left: <{left_pad}} | {right}\n".format(
                left=left or "",
                left_pad=left_pad,
                right=right
            ))

        return lines, blame_info_by_row


def source_column_for_left_pad(left_pad: int, line_number_width: int) -> int:
    return left_pad + len(" | ") + line_number_width + len(" ")


def line_number_width_for_blame_chunks(blame_chunks: tuple[list[BlamedLine], ...]) -> int:
    return max(
        4,
        max(len(str(line.lineno)) for chunk in blame_chunks for line in chunk)
    )


def default_compact_blame_left_pad(commits: _CommitsByHash) -> int:
    return max(len(commit["short_hash"]) for commit in commits.values()) + len(" (CURRENT)")


def truncate_commit_info(text: str, max_length: int = 40) -> str:
    if len(text) <= max_length:
        return text
    return text[:max_length - 4] + " ..."


class gs_blame_open_commit(GsTextCommand):
    def run(self, edit) -> None:
        commit_hash = commit_under_cursor(self.view)
        if not commit_hash:
            return

        self.window.run_command("gs_show_commit", {"commit_hash": commit_hash})


class gs_blame_open_previous_commit(GsTextCommand):
    def run(self, edit) -> None:
        open_blame_neighbor(self, "older")


class gs_blame_open_next_commit(GsTextCommand):
    def run(self, edit) -> None:
        open_blame_neighbor(self, "newer")


def open_blame_neighbor(cmd: GsTextCommand, direction: Literal["older", "newer"]) -> None:
    assert cmd.file_path
    shown = shown_revision(cmd)
    if direction == "older":
        if shown:
            neighbor = revision_nav.previous_revision_for_view(cmd, cmd.view, shown)
        else:
            neighbor = cmd.recent_revision(cmd.file_path)
            if neighbor:
                revision_nav.anchor_on_branch(cmd.view, "HEAD", neighbor.commit_hash)
        if not neighbor:
            cmd.window.status_message("Already on the oldest revision.")
            return
        lineno = cmd.reverse_find_matching_lineno_between_files(
            neighbor, shown or (None, cmd.file_path), current_lineno(cmd.view)
        )
    else:
        if not shown:
            cmd.window.status_message("Already showing the workdir state.")
            return
        neighbor, error = revision_nav.get_next_revision(cmd, cmd.view, shown)
        if error:
            cmd.window.status_message(error)
            return
        if not neighbor and (branch := revision_nav.at_other_branch_tip(cmd, cmd.view)):
            cmd.window.status_message(f"No newer commit found on {branch}.")
            return
        lineno = cmd.find_matching_lineno_between_files(
            shown, neighbor or (None, cmd.file_path), current_lineno(cmd.view)
        )

    set_shown_revision(cmd.view, neighbor)
    cmd.view.run_command("gs_blame_refresh", {"scroll_to": (lineno, None)})


def shown_revision(cmd: GsTextCommand) -> FileRevision | None:
    settings = cmd.view.settings()
    if commit := settings.get("git_savvy.commit_hash"):
        assert cmd.file_path
        path = settings.get(BLAME_HISTORICAL_PATH) or cmd.check_path_from_head(cmd.file_path, commit)
        return FileRevision(commit, path)
    return None


def set_shown_revision(view: sublime.View, revision: FileRevision | None) -> None:
    settings = view.settings()
    settings.set("git_savvy.commit_hash", revision.commit_hash if revision else None)
    settings.set(BLAME_HISTORICAL_PATH, revision.filename if revision else None)


def map_blame_lineno(
    cmd: GsTextCommand, base: FileRevision | None, target: FileRevision | None, lineno: int, worktree_path: FullPath
) -> int:
    if base == target:
        return lineno
    if base:
        return cmd.find_matching_lineno_between_files(base, target or (None, worktree_path), lineno)
    assert target
    return cmd.reverse_find_matching_lineno_between_files(target, (None, worktree_path), lineno)


def blame_row_info(line: BlamedLine) -> BlameRowInfo:
    return BlameRowInfo(line.commit_hash, line.lineno, line.origin_path, line.origin_lineno)


def cursor_origin(cmd: GsTextCommand) -> tuple[FileRevision, int] | None:
    row, _ = cmd.view.rowcol(cursor_pos(cmd.view))
    info = navigation_info_for_view(cmd.view).by_row.get(row)
    if not info or not info.commit_hash:
        return None
    if info.origin_path and info.origin_lineno:
        return FileRevision(info.commit_hash, cmd.to_full_path(info.origin_path)), info.origin_lineno

    # Views persisted before origin coordinates were stored.
    assert cmd.file_path
    shown = shown_revision(cmd)
    path = path_at_blame_origin(cmd, shown, info.commit_hash)
    origin = FileRevision(info.commit_hash, path)
    return origin, map_blame_lineno(cmd, shown, origin, info.lineno, cmd.file_path)


def worktree_path_for_origin(cmd: GsTextCommand, shown: FileRevision | None, origin: FileRevision) -> FullPath:
    assert cmd.file_path
    if (shown.filename if shown else cmd.file_path) == origin.filename:
        return cmd.file_path
    if path_at_blame_origin(cmd, shown, origin.commit_hash) == origin.filename:
        return cmd.file_path
    # With copy detection, the blamed line can belong to another file.
    return cmd.guess_worktree_path(origin)


def path_at_blame_origin(cmd: GsTextCommand, shown: FileRevision | None, origin_commit: CommitHash) -> FullPath:
    if shown:
        return cmd.check_path_at_older_commit(shown, origin_commit)
    assert cmd.file_path
    return cmd.check_path_from_head(cmd.file_path, origin_commit)


class gs_blame_focus_commit(GsTextCommand):
    def run(self, edit) -> None:
        focus_cursor_origin(self, before=False)


class gs_blame_open_commit_before_cursor_commit(GsTextCommand):
    def run(self, edit) -> None:
        focus_cursor_origin(self, before=True)


def focus_cursor_origin(cmd: GsTextCommand, *, before: bool) -> None:
    cursor = cursor_origin(cmd)
    if not cursor:
        return
    origin, lineno = cursor
    target = origin
    if before:
        previous = cmd.previous_revision(origin)
        if not previous:
            cmd.window.status_message("Already on the oldest revision.")
            return
        target = previous
        lineno = cmd.reverse_find_matching_lineno_between_files(previous, origin, lineno)

    shown = shown_revision(cmd)
    if shown == target:
        return
    view = cmd.view
    revision_nav.navigation_for(view).enter_at(shown.commit_hash if shown else origin.commit_hash)
    remember_blame_navigation(view, {
        "commit_hash": shown.commit_hash if shown else None,
        "historical_filepath": shown.filename if shown else None,
        "file_path": cmd.file_path,
        "lineno": current_lineno(view),
        "y_offset": y_offset(view, cursor_pos(view)),
    })
    view.settings().set("git_savvy.file_path", worktree_path_for_origin(cmd, shown, origin))
    set_shown_revision(view, target)
    view.run_command("gs_blame_refresh", {"scroll_to": (lineno, None)})


class gs_blame_return_to_newer_commit(GsTextCommand):
    def run(self, edit) -> None:
        previous = pop_blame_navigation(self.view)
        if not previous:
            flash(self.view, "No blame navigation to undo.")
            return

        settings = self.view.settings()
        if file_path := previous.get("file_path"):
            settings.set("git_savvy.file_path", file_path)
        settings.set(BLAME_HISTORICAL_PATH, previous.get("historical_filepath"))
        settings.set("git_savvy.commit_hash", previous.get("commit_hash"))
        self.view.run_command("gs_blame_refresh", {
            "scroll_to": (previous.get("lineno"), previous.get("y_offset"))
        })


class gs_blame_open_file_at_current_commit(GsTextCommand):
    def run(self, edit) -> None:
        assert self.file_path
        settings = self.view.settings()

        shown = shown_revision(self)
        revision = shown or self.revision_at_head(self.file_path)
        lineno = map_blame_lineno(self, shown, revision, current_lineno(self.view), self.file_path)

        self.window.run_command("gs_show_file_at_commit", {
            "commit_hash": revision.commit_hash,
            "filepath": self.file_path,
            "historical_filepath": revision.filename,
            "position": Position(lineno - 1, 0, None),
            "lang": settings.get('git_savvy.original_syntax', None)
        })


class gs_blame_open_file_at_cursor_commit(GsTextCommand):
    def run(self, edit) -> None:
        assert self.file_path
        settings = self.view.settings()

        cursor = cursor_origin(self)
        if not cursor:
            self.view.run_command("gs_blame_open_file_at_current_commit")
            return
        origin, lineno = cursor
        self.window.run_command("gs_show_file_at_commit", {
            "commit_hash": origin.commit_hash,
            "filepath": worktree_path_for_origin(self, shown_revision(self), origin),
            "historical_filepath": origin.filename,
            "position": Position(lineno - 1, 0, None),
            "lang": settings.get('git_savvy.original_syntax', None)
        })


class gs_blame_open_file_on_working_dir(GsTextCommand):
    def run(self, edit) -> None:
        assert self.file_path
        lineno = map_blame_lineno(self, shown_revision(self), None, current_lineno(self.view), self.file_path)

        self.window.open_file(
            "{file}:{line}".format(file=self.file_path, line=lineno),
            sublime.ENCODED_POSITION
        )


def remember_blame_navigation(view: sublime.View, entry: dict) -> None:
    settings = view.settings()
    stack = settings.get("git_savvy.blame_navigation", [])
    stack.append(entry)
    settings.set("git_savvy.blame_navigation", stack)


def pop_blame_navigation(view: sublime.View) -> dict | None:
    settings = view.settings()
    stack: list[dict] = settings.get("git_savvy.blame_navigation", [])
    if not stack:
        return None

    entry = stack.pop()
    settings.set("git_savvy.blame_navigation", stack)
    return entry


class gs_blame_action(GsTextCommand, PanelCommandMixin):
    selected_index = 0
    default_actions: list[list[str]] = [
        ["gs_blame_open_commit", "Show Commit"],
        ["gs_blame_focus_commit", "Focus cursor commit"],
        ["gs_blame_open_commit_before_cursor_commit", "Blame commit prior to cursor commit"],
        ["gs_blame_open_previous_commit", "Blame previous commit"],
        ["gs_blame_open_next_commit", "Blame next commit"],
        ["gs_blame_open_log", "Pick another commit to blame"],
        ["gs_blame_open_file_at_current_commit", "Show file at current commit"],
        ["gs_blame_open_file_at_cursor_commit", "Show file at cursor commit"],
    ]

    def update_actions(self):
        # a deepcopy
        self.actions = [act.copy() for act in self.default_actions]
        selected_commit = commit_under_cursor(self.view)
        if selected_commit:
            for act in self.actions:
                act[1] = act[1].replace("cursor commit", selected_commit[0:7])


class gs_blame_open_graph_context(GsTextCommand):
    def run(self, edit):
        # type: (...) -> None
        commit_hash = commit_under_cursor(self.view)
        self.window.run_command("gs_graph", {
            "all": True,
            "follow": commit_hash or "HEAD",
        })


class gs_blame_toggle_format(GsTextCommand):
    def run(self, edit, forwards: bool = True) -> None:
        current_format = blame_format_for_view(self.view)
        next_format: _BlameFormat = (
            shifted_compact_blame_format(current_format, 1)
            if forwards
            else shifted_compact_blame_format(current_format, -1)
        )
        set_blame_format(self.view, next_format)


def shifted_compact_blame_format(
    current_format: _BlameFormat,
    offset: int
) -> _CompactBlameFormat:
    if current_format == "verbose":
        return last_compact_blame_format()

    index = COMPACT_BLAME_FORMATS.index(current_format)
    return COMPACT_BLAME_FORMATS[(index + offset) % len(COMPACT_BLAME_FORMATS)]


class gs_blame_toggle_verbose_format(GsTextCommand):
    def run(self, edit) -> None:
        current_format = blame_format_for_view(self.view)
        next_format: _BlameFormat = (
            last_compact_blame_format()
            if current_format == "verbose"
            else "verbose"
        )
        set_blame_format(self.view, next_format)


def set_blame_format(view: sublime.View, blame_format: _BlameFormat) -> None:
    remember_blame_format(blame_format)
    view.settings().set(BLAME_FORMAT_SETTING, blame_format)
    flash(view, "blame format: {}".format(blame_format))
    view.run_command("gs_blame_refresh", {
        "scroll_to": (current_lineno(view), y_offset(view, cursor_pos(view)))
    })


class gs_blame_toggle_setting(GsTextCommand):

    """
    Toggle view settings: `ignore_whitespace`, `detect_move_or_copy_within_file`,
    `detect_move_or_copy_within_commit` and `detect_move_or_copy_within_all_commits`.
    """
    def run(self, edit, setting, value=None):
        setting_str = "git_savvy.blame_view.{}".format(setting)
        settings = self.view.settings()
        if setting == "detect_move_or_copy_within":
            detect_move_or_copy_within = settings.get(setting_str)
            if detect_move_or_copy_within == value:
                detect_move_or_copy_within = None
            else:
                detect_move_or_copy_within = value

            settings.set(setting_str, detect_move_or_copy_within)
        else:
            settings.set(setting_str, not settings.get(setting_str))

        self.window.status_message("{} is now {}".format(setting, settings.get(setting_str)))
        self.view.run_command("gs_blame_refresh", {
            "scroll_to": (current_lineno(self.view), None)
        })


class gs_blame_navigate_chunk(GsNavigateBase):

    """
    Move cursor to the next (or previous) different commit
    """

    offset = 0

    def get_available_regions(self):
        navigation_info = navigation_info_for_view(self.view)
        regions = []
        previous_commit = None
        for row, blame_info in sorted(navigation_info.by_row.items()):
            if blame_info.commit_hash == previous_commit:
                continue
            previous_commit = blame_info.commit_hash
            point = self.view.text_point(row, 0)
            regions.append(self.view.line(point))
        return regions


class gs_blame_navigate_head(GsNavigateBase):

    """
    Move cursor to the most recent changes
    """

    offset = 0

    def get_available_regions(self):
        settings = self.view.settings()
        commit_hash = settings.get("git_savvy.commit_hash") or ""
        navigation_info = navigation_info_for_view(self.view)
        regions = []
        previous_commit = None
        for row, blame_info in sorted(navigation_info.by_row.items()):
            if blame_info.commit_hash == previous_commit:
                continue
            previous_commit = blame_info.commit_hash
            if blame_info.commit_hash == commit_hash:
                point = self.view.text_point(row, 0)
                regions.append(self.view.line(point))
        return regions
