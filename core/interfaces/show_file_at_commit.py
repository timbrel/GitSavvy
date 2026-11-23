from __future__ import annotations
from concurrent.futures import Future, wait
from contextlib import contextmanager
from functools import lru_cache
import re
import time

import sublime
from sublime_plugin import TextCommand, ViewEventListener

from ..base_commands import GsTextCommand, GsWindowCommand
from ..exceptions import AbortedGitCall
from ..fns import chain, filter_
from ..git_future import AbortableFuture, run_as_abortable_future
from ..runtime import (
    enqueue_on_ui, enqueue_on_worker, on_worker,
    run_as_text_command, text_command, throttled
)
from ..types import CommitHash, FullHash, FullPath, ShortHash
from ..ui_mixins.quick_panel import show_log_panel
from ..utils import flash, focus_view
from ..view import (
    apply_position, capture_cur_position, create_scratch_view, guess_syntax_for_file,
    replace_view_content, Position)
from GitSavvy.core.git_command import GitCommand, GitContext, GitSavvyError
from GitSavvy.core.git_mixins.history import CommitInfo, FileRevision

from ..commands.log import LogMixin


__all__ = (
    "gs_show_file_at_commit",
    "gs_show_current_file",
    "gs_show_file_at_commit_open_log",
    "gs_show_file_at_commit_open_previous_commit",
    "gs_show_file_at_commit_open_next_commit",
    "gs_show_file_at_commit_open_previous_change",
    "gs_show_file_at_commit_open_next_change",
    "gs_show_file_at_commit_open_blame",
    "gs_show_file_at_commit_open_commit",
    "gs_show_file_at_commit_open_file_on_working_dir",
    "gs_show_file_at_commit_open_graph_context",
    "gs_show_file_at_commit_open_info_popup",
    "RenewReferenceDocument",
)


from typing import Callable, Dict, Iterator, NamedTuple, Optional, Set, Tuple, TypeVar


WAIT_LINK = "git_savvy.revision_command_log"
HISTORICAL_FILEPATH = "git_savvy.show_file_at_commit_view.historical_filepath"
OPEN_BUDGET = 1.8
SHOW_COMMIT_TITLE = "FILE: {}, {}"
views_with_reference_document: Set[sublime.View] = set()


class NextCommit(NamedTuple):
    commit_hash: Optional[ShortHash]
    error_message: Optional[str] = None


class NextRevision(NamedTuple):
    revision: FileRevision | None
    error_message: str | None = None


# Reapply the reference document as Sublime forgets these on reload.
class RenewReferenceDocument(ViewEventListener):
    @classmethod
    def is_applicable(cls, settings):
        return settings.get("git_savvy.show_file_at_commit_view")

    @classmethod
    def applies_to_primary_view_only(cls):
        return False

    def on_activated(self):
        if self.view not in views_with_reference_document:
            refresh_reference_document(self.view)

    def on_close(self):
        views_with_reference_document.discard(self.view)


def compute_identifier_for_view(view: sublime.View) -> Optional[Tuple]:
    settings = view.settings()
    return (
        settings.get('git_savvy.repo_path'),
        settings.get(HISTORICAL_FILEPATH),
        settings.get('git_savvy.show_file_at_commit_view.commit')
    ) if settings.get('git_savvy.show_file_at_commit_view') else None


class gs_show_file_at_commit(GsWindowCommand):

    def run(self, commit_hash: FullHash | ShortHash | None = None, filepath: FullPath | None = None,
            position: Optional[Position] = None, lang: Optional[str] = None,
            historical_filepath: FullPath | None = None) -> None:
        window = self.window
        view = window.active_view()
        fix_position = False
        if not filepath and not historical_filepath:
            if not view:
                raise RuntimeError("can't grab an active view.")

            filepath = view.file_name()
            if not filepath:
                self.window.status_message("Not available for unsaved/unnamed files.")
                return

            if position is None:
                position = capture_cur_position(view)
                fix_position = position is not None

            if lang is None:
                lang = view.settings().get('syntax')

        cmd = GitContext.for_view(view) if view else GitContext(window, None)
        open_views = {compute_identifier_for_view(v) for v in window.views()}
        started = time.monotonic()
        future = run_as_abortable_future(
            prepare_revision, cmd, filepath, historical_filepath, commit_hash, position, fix_position, open_views
        )
        # Block M: no key handling, painting or placeholder during this wait.
        done, _ = wait([future], timeout=OPEN_BUDGET)
        if done:
            finish_open(cmd, future, lang)
            return

        display_path = filepath or historical_filepath
        assert display_path
        waiting = new_revision_buffer(cmd, display_path, commit_hash)
        await_slow_revision(cmd, waiting, future, lang, started)


class Revision(NamedTuple):
    file_path: FullPath
    target: FileRevision
    position: Position | None
    text: str | None  # None when this revision is already open
    previous: FileRevision | None


def prepare_revision(
    cmd: GitContext, filepath: FullPath | None, historical_filepath: FullPath | None,
    commit_hash: FullHash | ShortHash | None, position: Position | None, fix_position: bool, open_views: set
) -> Revision | None:
    if historical_filepath:
        if not commit_hash:
            raise ValueError("historical_filepath requires a commit_hash")
        target = FileRevision(cmd.to_short_hash(commit_hash), historical_filepath)
        filepath = filepath or cmd.guess_worktree_path(target)
    else:
        assert filepath
        if commit_hash:
            short_hash = cmd.to_short_hash(commit_hash)
            target = revision_for_worktree_path(cmd, short_hash, filepath)
        else:
            recent = cmd.recent_revision(cmd.revision_at_head(filepath))
            if not recent:
                return None
            target = recent
            if fix_position:
                assert position
                row, col, offset = position
                line = cmd.reverse_find_matching_lineno_between_files(target, (None, filepath), row + 1)
                position = Position(line - 1, col, offset)

    if (cmd.repo_path, target.filename, target.commit_hash) in open_views:
        return Revision(filepath, target, position, None, None)

    text = cmd.get_revision_content(target)
    # This walk can be expensive. Keep it inside the cancellable open, not
    # racing the user's first navigation in a reference-document worker.
    previous = cmd.previous_revision(target)
    return Revision(filepath, target, position, text, previous)


def await_slow_revision(
    cmd: GitContext, waiting: sublime.View, future: AbortableFuture[Revision | None],
    syntax: str | None, started: float
) -> None:
    def tick() -> None:
        if waiting.window() != cmd.window:
            future.abort()
            return
        if future.done():
            waiting.erase_regions(WAIT_LINK)
            shown = None
            try:
                shown = finish_open(cmd, future, syntax, buffer=waiting)
            finally:
                if shown != waiting:
                    waiting.close()
            return

        draw_waiting_view(waiting, cmd.window, time.monotonic() - started)
        sublime.set_timeout(tick, 250)

    tick()


def finish_open(
    cmd: GitContext, future: Future[Revision | None], syntax: str | None, *, buffer: sublime.View | None = None
) -> sublime.View | None:
    try:
        revision = future.result()
    except AbortedGitCall:
        cmd.window.status_message("Loading the revision was aborted.")
        return None

    return show_revision(cmd, revision, syntax, buffer=buffer)


def show_revision(
    cmd: GitContext, revision: Revision | None, syntax: str | None, *, buffer: sublime.View | None = None
) -> sublime.View | None:
    if revision is None:
        cmd.window.status_message("No older revision of this file found.")
        return None

    file_path, target, position, text, previous = revision
    if existing := find_revision_view(cmd, target):
        if buffer is None or cmd.window.active_view() == buffer:
            focus_view(existing)
        if position:
            run_as_text_command(apply_position, existing, *position)
        return existing

    if text is not None:
        view = buffer or new_revision_buffer(cmd, file_path, target.commit_hash)
        configure_revision_view(cmd, view, file_path, target, syntax)
        if previous:
            remember_revision_edges(view, {previous: target})
        display_revision(cmd, view, target, text, position)
        enqueue_on_worker(set_reference_to_previous, cmd, view, target, previous)
        return view

    return None


def find_revision_view(cmd: GitContext, target: FileRevision) -> sublime.View | None:
    identifier = (cmd.repo_path, target.filename, target.commit_hash)
    return next((v for v in cmd.window.views() if compute_identifier_for_view(v) == identifier), None)


def new_revision_buffer(
    cmd: GitContext, file_path: FullPath, commit: str | None
) -> sublime.View:
    return create_scratch_view(cmd.window, "loading_revision", {
        "title": SHOW_COMMIT_TITLE.format(cmd.to_short_path(file_path), commit or "HEAD"),
        "git_savvy.repo_path": cmd.repo_path,
        "auto_indent": False,
        "detect_indentation": False,
        "translate_tabs_to_spaces": False,
    })


def configure_revision_view(
    cmd: GitContext, view: sublime.View, file_path: FullPath, target: FileRevision, syntax: str | None
) -> None:
    view.set_name(SHOW_COMMIT_TITLE.format(cmd.to_short_path(file_path), target.commit_hash))
    view.set_syntax_file(syntax or guess_syntax_for_file(cmd.window, file_path))
    settings = view.settings()
    settings.set("git_savvy.file_path", file_path)
    settings.set(HISTORICAL_FILEPATH, target.filename)
    settings.set("git_savvy.show_file_at_commit_view.commit", target.commit_hash)
    settings.set("git_savvy.show_file_at_commit_view", True)
    settings.erase("git_savvy.loading_revision_view")
    pass_next_commits_info_along(cmd.view, to=view)


def draw_waiting_view(view: sublime.View, window: sublime.Window, elapsed: float) -> None:
    sleep = ("z", "zz", "zzz", "zz")[int(elapsed * 2) % 4]
    render(view, rf"""==== Loading is taking unusually long ==== ({elapsed:.1f}s)

                 __
                / _)  {sleep}
       _.----._/ /
      /         /
   __/ (  | (  |
  /__.-'|_|--|_|
""", None)
    view.add_regions(
        WAIT_LINK, [sublime.Region(view.text_point(3, 0))],
        annotations=['<a href="log">Open Git Command Log</a>'],
        on_navigate=lambda _: window.run_command("gs_show_command_log"),
        flags=sublime.RegionFlags.NO_UNDO
    )


def current_revision(view: sublime.View) -> FileRevision:
    settings = view.settings()
    commit = settings.get("git_savvy.show_file_at_commit_view.commit")
    filename = settings.get(HISTORICAL_FILEPATH)
    if not filename:  # Views restored from before historical_filepath was recorded.
        cmd = GitContext.for_view(view)
        filename = revision_for_worktree_path(cmd, commit, settings.get("git_savvy.file_path")).filename
        settings.set(HISTORICAL_FILEPATH, filename)
    return FileRevision(commit, filename)


def refresh_view(view: sublime.View, target: FileRevision, position: Position | None = None) -> None:
    cmd = GitContext.for_view(view)
    text = cmd.get_revision_content(target)
    display_revision(cmd, view, target, text, position)
    enqueue_on_worker(update_reference_document, cmd, view, target)


def display_revision(
    cmd: GitContext, view: sublime.View, target: FileRevision, text: str, position: Position | None
) -> None:
    settings = view.settings()
    settings.set(HISTORICAL_FILEPATH, target.filename)
    settings.set("git_savvy.show_file_at_commit_view.commit", target.commit_hash)
    render(view, text, position)
    view.reset_reference_document()
    enqueue_on_worker(
        update_commit_details, cmd, view, ShortHash(target.commit_hash), settings.get("git_savvy.file_path")
    )


def refresh_reference_document(view: sublime.View) -> None:
    cmd = GitContext.for_view(view)
    view.reset_reference_document()
    enqueue_on_worker(update_reference_document, cmd, view, current_revision(view))


def update_commit_details(
    cmd: GitCommand, view: sublime.View, commit_hash: ShortHash, file_path: FullPath
) -> None:
    commit_details = cmd.commit_subject_and_date(commit_hash)
    update_title(cmd, view, commit_details, file_path)
    update_status_bar(view, commit_details)


def update_title(
    cmd: GitCommand, view: sublime.View, commit_details: CommitInfo, file_path: str
) -> None:
    details = ", ".join(filter_((commit_details.subject, commit_details.date)))
    message = "{}{}".format(
        commit_details.short_hash,
        f" {details}" if details else ""
    )
    title = SHOW_COMMIT_TITLE.format(
        cmd.to_short_path(file_path),
        message
    )
    view.set_name(title)


def update_status_bar(
    view: sublime.View, commit_details: CommitInfo
) -> None:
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
            or commit_details.short_hash != settings.get(
                "git_savvy.show_file_at_commit_view.commit"
            )
        ):
            return

        flash(view, message)
        if n < 4:
            sublime.set_timeout_async(lambda: sink(n + 1), 3000)

    sink()


def update_reference_document(cmd: GitCommand, view: sublime.View, target: FileRevision) -> None:
    previous = get_previous_revision(cmd, view, target)
    set_reference_to_previous(cmd, view, target, previous)


def set_reference_to_previous(
    cmd: GitCommand, view: sublime.View, target: FileRevision, previous: FileRevision | None
) -> None:
    text = cmd.get_revision_content(previous) if previous else ""
    if view.is_valid() and target == current_revision(view):
        view.set_reference_document(text)
        views_with_reference_document.add(view)


@text_command
def render(view: sublime.View, text: str, position: Optional[Position]) -> None:
    replace_view_content(view, text)
    if position:
        apply_position(view, *position)


class gs_show_file_at_commit_open_previous_commit(GsTextCommand):
    def run(self, edit) -> None:
        view = self.view

        current = current_revision(view)
        previous = get_previous_revision(self, view, current)
        if not previous:
            flash(view, "No older commit found.")
            return

        position = map_position(self, current, previous, capture_cur_position(view))
        with keep_info_popup_state(view):
            refresh_view(view, previous, position)


class gs_show_file_at_commit_open_next_commit(GsTextCommand):
    def run(self, edit) -> None:
        view = self.view
        current = current_revision(view)
        result = get_next_revision(self, view, current)
        if result.error_message:
            flash(view, result.error_message)
            return

        target = result.revision
        if not target:
            branch_hint = recall_branch_hint_for(view)
            if branch_hint is not None:
                flash(view, f"No newer commit found on {friendly_branch_hint(branch_hint)}.")
            else:
                flash(view, "No newer commit found.")
            return

        position = map_position(self, current, target, capture_cur_position(view))

        with keep_info_popup_state(view):
            refresh_view(view, target, position)


class gs_show_file_at_commit_open_next_change(GsTextCommand):
    def run(self, edit) -> None:
        view = self.view
        current = current_revision(view)
        line_range = visible_line_range(view)
        if line_range is None:
            flash(view, "No visible lines to inspect.")
            return

        commit = self.recent_commit_for_line_range(
            ShortHash(current.commit_hash),
            current.filename,
            line_range,
            skip_current=True
        )
        if not commit:
            flash(view, "No older change found in the visible lines.")
            return

        current_position = capture_cur_position(view)
        remember_line_change_navigation(view, {
            "from_commit": commit,
            "to_revision": list(current),
            "line_range": list(line_range),
            "position": list(current_position) if current_position else None,
        })

        target = FileRevision(commit, self.check_path_at_older_commit(current, commit))
        position = map_position(self, current, target, current_position)

        with keep_info_popup_state(view):
            refresh_view(view, target, position)


class gs_show_file_at_commit_open_previous_change(GsTextCommand):
    def run(self, edit) -> None:
        view = self.view
        settings = view.settings()
        commit_hash: str = settings.get("git_savvy.show_file_at_commit_view.commit")
        previous = pop_line_change_navigation(view, commit_hash)
        if not previous:
            flash(view, "No line-change navigation to undo.")
            return

        position = position_from_setting(previous.get("position"))

        with keep_info_popup_state(view):
            refresh_view(view, FileRevision(*previous["to_revision"]), position)


def visible_line_range(view: sublime.View) -> Optional[Tuple[int, int]]:
    if view.size() == 0:
        return None

    visible_region = view.visible_region()
    start_row, _ = view.rowcol(visible_region.a)
    end_row, _ = view.rowcol(visible_region.b)
    return start_row + 1, end_row + 1


@contextmanager
def keep_info_popup_state(view: sublime.View) -> Iterator[None]:
    popup_was_visible = view.settings().get(
        "git_savvy.show_file_at_commit.info_popup_visible"
    )
    try:
        yield
    finally:
        if popup_was_visible:
            view.run_command("gs_show_file_at_commit_open_info_popup")


def get_previous_revision(cmd: GitCommand, view: sublime.View, rev: FileRevision) -> FileRevision | None:
    for older, newer in revision_edges(view).items():
        if newer == rev:
            return older
    previous = cmd.previous_revision(rev)
    if previous:
        remember_revision_edges(view, {previous: rev})
    return previous


def get_next_revision(cmd: GitCommand, view: sublime.View, rev: FileRevision) -> NextRevision:
    if following := revision_edges(view).get(rev):
        return NextRevision(following)
    edges, error = fetch_next_on_branch(cmd, view, rev.commit_hash, lambda branch: cmd.next_revisions(rev, branch))
    if edges:
        remember_revision_edges(view, edges)
    return NextRevision(edges.get(rev), error)


def revision_edges(view: sublime.View) -> dict[FileRevision, FileRevision]:
    # Sublime settings only store JSON values, not tuple keys.
    edges: list = view.settings().get("git_savvy.next_revisions", [])
    return {FileRevision(*older): FileRevision(*newer) for older, newer in edges}


def remember_revision_edges(view: sublime.View, edges: dict[FileRevision, FileRevision]) -> None:
    store = revision_edges(view)
    store.update(edges)
    view.settings().set("git_savvy.next_revisions", [[list(a), list(b)] for a, b in store.items()])


def get_next_commit(
    cmd: GitCommand,
    view: sublime.View,
    commit_hash: ShortHash,
    file_path: str | None = None
) -> NextCommit:
    commit_hash = cmd.to_short_hash(commit_hash)
    if next_commit := recall_next_commit_for(view, commit_hash):
        return NextCommit(next_commit)

    try:
        branch_hint = get_branch_hint_for_view(cmd, view, commit_hash)
    except ValueError:
        return NextCommit(None, "Can't find a newer commit; it looks orphaned.")

    try:
        next_commits = cmd.next_commits(
            commit_hash,
            file_path,
            branch_hint=branch_hint
        )
    except GitSavvyError as e:
        if branch_hint and branch_hint_is_gone(branch_hint, e):
            return NextCommit(None, correlated_branch_is_gone_msg(branch_hint))
        raise
    if next_commits is None:
        return NextCommit(None, commit_is_not_on_branch_msg(commit_hash, branch_hint))
    remember_next_commit_for(view, next_commits)
    return NextCommit(next_commits.get(commit_hash))


def get_previous_commit(
    cmd: GitCommand,
    view: sublime.View,
    commit_hash: ShortHash,
    file_path: str | None = None
) -> Optional[ShortHash]:
    commit_hash = cmd.to_short_hash(commit_hash)
    if previous := recall_previous_commit_for(view, commit_hash):
        return previous

    if previous := cmd.previous_commit(commit_hash, file_path, follow=bool(file_path)):
        remember_next_commit_for(view, {previous: commit_hash})
    return previous


def revision_for_worktree_path(cmd: GitCommand, commit_hash: CommitHash, file_path: FullPath) -> FileRevision:
    filename = cmd.check_path_at_older_commit(cmd.revision_at_head(file_path), commit_hash)
    return FileRevision(commit_hash, filename)


T = TypeVar("T")


def fetch_next_on_branch(
    cmd: GitCommand, view: sublime.View, commit_hash: str, fetch: Callable[[str], dict[T, T] | None]
) -> tuple[dict[T, T], str | None]:
    try:
        branch_hint = get_branch_hint_for_view(cmd, view, commit_hash)
    except ValueError:
        return {}, "Can't find a newer commit; it looks orphaned."

    try:
        edges = fetch(branch_hint)
    except GitSavvyError as e:
        if branch_hint and branch_hint_is_gone(branch_hint, e):
            return {}, correlated_branch_is_gone_msg(branch_hint)
        raise
    if edges is None:
        return {}, commit_is_not_on_branch_msg(commit_hash, branch_hint)
    return edges, None


def get_branch_hint_for_view(cmd: GitCommand, view: sublime.View, commit_hash: str) -> str:
    if (branch_hint := recall_branch_hint_for(view)) is not None:
        return branch_hint

    branch_hint = cmd.get_branch_hint_for_commit(commit_hash)
    remember_branch_hint_for(view, branch_hint)
    return branch_hint


def remember_line_change_navigation(view: sublime.View, entry: Dict) -> None:
    settings = view.settings()
    stack = settings.get("git_savvy.line_change_navigation", [])
    stack.append(entry)
    settings.set("git_savvy.line_change_navigation", stack)


def pop_line_change_navigation(
    view: sublime.View,
    commit_hash: str
) -> Optional[Dict]:
    settings = view.settings()
    stack: list[dict] = settings.get("git_savvy.line_change_navigation", [])
    while stack:
        entry = stack.pop()
        if entry.get("from_commit") == commit_hash and "to_revision" in entry:
            settings.set("git_savvy.line_change_navigation", stack)
            return entry

    settings.set("git_savvy.line_change_navigation", stack)
    return None


def position_from_setting(value) -> Optional[Position]:
    if value is None:
        return None

    row, col, offset = value
    return Position(row, col, offset)


def remember_next_commit_for(view: sublime.View, mapping: dict[ShortHash, ShortHash]) -> None:
    settings = view.settings()
    store = settings.get("git_savvy.next_commits", {})
    store.update(mapping)
    settings.set("git_savvy.next_commits", store)


def recall_next_commit_for(
    view: sublime.View, commit_hash: ShortHash
) -> Optional[ShortHash]:
    settings = view.settings()
    store: dict[ShortHash, ShortHash] = settings.get("git_savvy.next_commits", {})
    return store.get(commit_hash)


def recall_previous_commit_for(
    view: sublime.View, commit_hash: ShortHash
) -> Optional[ShortHash]:
    settings = view.settings()
    store: dict[ShortHash, ShortHash] = settings.get("git_savvy.next_commits", {})
    try:
        return next(previous for previous, next_commit in store.items() if next_commit == commit_hash)
    except StopIteration:
        return None


def remember_branch_hint_for(view: sublime.View, branch_hint: str) -> None:
    view.settings().set("git_savvy.history.branch_hint", branch_hint)


def recall_branch_hint_for(view: sublime.View) -> Optional[str]:
    return view.settings().get("git_savvy.history.branch_hint")


def at_other_branch_tip(cmd: GitCommand, view: sublime.View) -> str | None:
    """If next would leave the selected history, name the tip where we stopped."""
    hint = recall_branch_hint_for(view)
    if hint and hint != "HEAD" and cmd.resolve(hint) != cmd.resolve("HEAD"):
        return friendly_branch_hint(hint)
    return None


def friendly_branch_hint(branch_hint: str) -> str:
    if not branch_hint:
        return "HEAD"
    return drop_prefix(branch_hint, ("refs/heads/", "refs/remotes/"))


def drop_prefix(s: str, prefixes: str | tuple[str, ...]) -> str:
    if isinstance(prefixes, str):
        prefixes = (prefixes,)
    try:
        prefix = next(prefix for prefix in prefixes if s.startswith(prefix))
    except StopIteration:
        return s
    return s[len(prefix):]


def branch_hint_is_gone(branch_hint: str, error: GitSavvyError) -> bool:
    return (
        f"ambiguous argument '{branch_hint}" in error.stderr
        or ("Needed a single revision" in error.stderr and branch_hint in (error.cmd or ()))
    )


def correlated_branch_is_gone_msg(branch_hint: str) -> str:
    return f"The correlated branch {friendly_branch_hint(branch_hint)} is gone."


def commit_is_not_on_branch_msg(commit_hash: str, branch_hint: str) -> str:
    return f"Commit {commit_hash} is no longer on {friendly_branch_hint(branch_hint)}."


def pass_next_commits_info_along(view: Optional[sublime.View], to: sublime.View) -> None:
    if not view:
        return
    from_settings, to_settings = view.settings(), to.settings()
    if from_settings.get("git_savvy.file_path") != to_settings.get("git_savvy.file_path"):
        return
    for key in ("git_savvy.next_commits", "git_savvy.next_revisions"):
        if store := from_settings.get(key):
            to_settings.set(key, store)
    branch_hint = from_settings.get("git_savvy.history.branch_hint")
    if branch_hint is not None:
        to_settings.set("git_savvy.history.branch_hint", branch_hint)


class gs_show_current_file(LogMixin, GsTextCommand):
    """
    Show a panel of commits of current file on current branch and
    then open the file at the selected commit.
    """

    def run(self, edit: sublime.Edit) -> None:  # type: ignore[override]
        if not self.file_path:
            if not self.view.is_read_only() and not self.view.file_name():
                flash(self.view, "Not for unsaved/unnamed files.")
            else:
                flash(self.view, "The view does not refer any file name.")
            return
        super().run(file_path=self.file_path)

    def do_action(self, commit_hash, **kwargs):
        view = self.view
        position = capture_cur_position(view)
        assert self.file_path
        historical_filepath = None
        if position is not None:
            target = revision_for_worktree_path(self, commit_hash, self.file_path)
            historical_filepath = target.filename
            row, col, offset = position
            line = self.reverse_find_matching_lineno_between_files(
                target,
                (None, self.file_path),
                row + 1
            )
            position = Position(line - 1, col, offset)

        self.window.run_command("gs_show_file_at_commit", {
            "commit_hash": commit_hash,
            "filepath": self.file_path,
            "historical_filepath": historical_filepath,
            "position": position,
            "lang": view.settings().get('syntax')
        })


class gs_show_file_at_commit_open_log(GsTextCommand):
    """
    Show a panel of commits of this historical file and live-preview
    highlighted commits in the current show-file-at-commit view.
    """
    selected_index: int = 0

    @on_worker
    def run(self, edit: sublime.Edit) -> None:
        self.initial_revision = current_revision(self.view)
        shown_commit = self.initial_revision.commit_hash
        self.initial_position = capture_cur_position(self.view)

        try:
            branch_hint = get_branch_hint_for_view(self, self.view, shown_commit)
        except ValueError:
            branch_hint = shown_commit

        leading = []
        try:
            tip = self.resolve(branch_hint or "HEAD", short=True, on_error="suppress_panel")
            self.log_tip = FileRevision(tip, self.check_path_at_newer_commit(self.initial_revision, tip))
            entries = self.log_generator(
                file_path=self.log_tip.filename,
                branch=tip,
                follow=True,
                topo_order=True,
                show_panel_on_error=False
            )
            for idx, entry in enumerate(entries):
                leading.append(entry)
                if entry.long_hash.startswith(shown_commit):
                    self.selected_index = idx
                    break
            else:
                msg = (
                    commit_is_not_on_branch_msg(shown_commit, branch_hint)
                    if leading else
                    f"No commits found on {friendly_branch_hint(branch_hint)} for this file."
                )
                flash(self.view, msg)
                return
        except GitSavvyError as e:
            if branch_hint and branch_hint_is_gone(branch_hint, e):
                flash(self.view, correlated_branch_is_gone_msg(branch_hint))
            else:
                e.show_error_panel()
                raise

        enqueue_on_ui(
            show_log_panel,
            chain(leading, entries),
            self.on_done,
            selected_index=self.selected_index,
            on_highlight=self.on_highlight
        )

    def on_done(self, commit):
        if commit:
            return  # nothing further to do as we already updated `on_highlight`

        # Revert
        view = self.view
        position = self.initial_position
        refresh_view(view, self.initial_revision, position)

    @lru_cache(1)
    def on_highlight(self, commit):
        if commit:
            sublime.set_timeout_async(throttled(self._on_highlight, commit), 10)

    def _on_highlight(self, commit):
        view = self.view
        commit = self.to_short_hash(commit)
        current = current_revision(view)
        if commit == current.commit_hash:
            return
        target = (
            self.initial_revision if commit == self.initial_revision.commit_hash else
            FileRevision(commit, self.check_path_at_older_commit(self.log_tip, commit))
        )
        position = map_position(self, current, target, capture_cur_position(view))
        enqueue_on_worker(refresh_view, view, target, position)


def map_position(
    cmd: GitCommand, base: FileRevision, target: FileRevision, position: Position | None
) -> Position | None:
    if position is None:
        return None

    row, col, offset = position
    line = cmd.find_matching_lineno_between_files(base, target, row + 1)
    return Position(line - 1, col, offset)


class gs_show_file_at_commit_open_blame(GsTextCommand):
    def run(self, edit) -> None:
        settings = self.view.settings()
        position = capture_cur_position(self.view)
        self.view.run_command("gs_blame", {
            "repo_path": settings.get("git_savvy.repo_path"),
            "file_path": settings.get("git_savvy.file_path"),
            "historical_filepath": settings.get(HISTORICAL_FILEPATH),
            "commit_hash": settings.get("git_savvy.show_file_at_commit_view.commit"),
            "position": list(position) if position else None,
        })


class gs_show_file_at_commit_open_commit(TextCommand):
    def run(self, edit) -> None:
        window = self.view.window()
        if not window:
            return

        settings = self.view.settings()
        commit_hash = settings.get("git_savvy.show_file_at_commit_view.commit")
        assert commit_hash

        window.run_command("gs_show_commit", {"commit_hash": commit_hash})


class gs_show_file_at_commit_open_file_on_working_dir(GsTextCommand):
    def run(self, edit) -> None:
        window = self.view.window()
        if not window:
            return

        settings = self.view.settings()
        current = current_revision(self.view)
        file_path = settings.get("git_savvy.file_path")
        assert file_path

        row, col = self.view.rowcol(self.view.sel()[0].begin())
        line = self.find_matching_lineno_between_files(
            current,
            (None, file_path),
            row + 1
        )
        window.open_file(
            "{file}:{line}:{col}".format(file=file_path, line=line, col=col + 1),
            sublime.ENCODED_POSITION
        )


class gs_show_file_at_commit_open_graph_context(GsTextCommand):
    def run(self, edit) -> None:
        window = self.view.window()
        if not window:
            return

        settings = self.view.settings()
        commit_hash = settings.get("git_savvy.show_file_at_commit_view.commit")
        assert commit_hash

        window.run_command("gs_graph", {
            "all": True,
            "follow": self.to_short_hash(commit_hash),
        })


class gs_show_file_at_commit_open_info_popup(GsTextCommand):
    def run(self, edit):
        # type: (...) -> None
        settings = self.view.settings()
        commit_hash = settings.get("git_savvy.show_file_at_commit_view.commit")
        show_patch = self.app_settings.get("show_full_commit_info")
        show_diffstat = self.app_settings.get("show_diffstat")
        text = self.read_commit(commit_hash, None, show_diffstat, show_patch)

        prelude = re.split(r"^diff", text, 1, re.M)[0].rstrip()
        content = format_as_html(prelude)
        width, _ = self.view.viewport_extent()
        visible_region = self.view.visible_region()

        self.view.show_popup(
            content,
            max_width=width,
            max_height=450,
            location=visible_region.begin(),
            on_hide=lambda: settings.set("git_savvy.show_file_at_commit.info_popup_visible", False)
        )
        settings.set("git_savvy.show_file_at_commit.info_popup_visible", True)


def format_as_html(
    content: str,
    *,
    syntax: str = "show_commit",
    panel_name: str = "gs_format_helper",
) -> str:
    panel = sublime.active_window().create_output_panel(panel_name, unlisted=True)
    if not syntax.endswith(".sublime-syntax"):
        syntax = f"Packages/GitSavvy/syntax/{syntax}.sublime-syntax"
    panel.set_syntax_file(syntax)
    replace_view_content(panel, content)
    return panel.export_to_html(minihtml=True)
