"""Read ahead without waiting for a whole page of file history."""
from __future__ import annotations

from contextlib import closing
from itertools import islice
import re
from subprocess import Popen
from threading import Condition, Thread
from time import monotonic
from typing import Callable, Iterator, TYPE_CHECKING
from weakref import WeakSet

import sublime

from .exceptions import AbortedGitCall, GitSavvyError
from .fns import pairwise
from .file_history import HISTORY_PAGE_SIZE, FileHistoryEntry, FileHistoryPage, FileRevision, same_hash
from .history_stream import stream_history
from .types import CommitHash, FullPath, ShortHash
from .utils import abort_proc


if TYPE_CHECKING:
    from .git_command import GitContext


if "shutdown" in globals():
    globals()["shutdown"]()

_changed = Condition()
_active: set[Reader] = set()
_enabled = True


class HistoryPages:
    """The current walks of views participating in the same navigation."""

    def __init__(self) -> None:
        self._views: dict[sublime.ViewId, HistoryCursor] = {}
        self._cursors: WeakSet[HistoryCursor] = WeakSet()
        self._closed = False

    def cursor(self, view: sublime.View) -> HistoryCursor:
        key = view.id()
        with _changed:
            if self._closed:
                raise AbortedGitCall("History view closed", show_panel=False)
            if key not in self._views:
                self._views[key] = HistoryCursor(self)
            return self._views[key]

    def inherit(self, origin: sublime.View, destination: sublime.View) -> None:
        source, target = origin.id(), destination.id()
        with _changed:
            if source in self._views and target not in self._views:
                cursor = self._views[target] = HistoryCursor(self)
                cursor.follow(self._views[source])

    def release(self, view: sublime.View) -> None:
        key = view.id()
        with _changed:
            if cursor := self._views.pop(key, None):
                cursor.close()

    def close(self) -> None:
        with _changed:
            self._closed = True
            for cursor in self._views.values():
                cursor.close()
            self._views.clear()


class HistoryCursor:
    """Select a walk per participant: intersecting topological logs can disagree."""

    def __init__(self, pages: HistoryPages) -> None:
        self.pages = pages
        pages._cursors.add(self)
        self.file: FileReader | None = None
        self.commits: CommitReader | None = None
        self.closed = False

    def iter_revisions(self, cmd: GitContext, start: FullPath | FileRevision) -> Iterator[FileRevision]:
        self._check_open()
        # Only the query knows its tip; the first *matching file change* isn't
        # necessarily HEAD or even an ancestor of all the remaining entries.
        tip = start if isinstance(start, FileRevision) else FileRevision(cmd.resolve("HEAD"), start)
        with _changed:
            self._check_open()
            reader = self._file_page(cmd, tip, 0, tip)
            revision = reader.recent(self, start)
        while revision is not None:
            yield revision
            with _changed:
                self._check_open()
                if reader.cancelled:
                    # Another query selected a different walk while we were at yield.
                    reader = self._file_page(cmd, tip, reader.replay, reader.page_start)
                reader, revision = self._previous_file_entry(cmd, reader, revision)

    def recent_revision(self, cmd: GitContext, start: FullPath | FileRevision) -> FileRevision | None:
        if isinstance(start, FileRevision):
            with _changed:
                return self._select_file(cmd, start).recent(self, start)
        return next(self.iter_revisions(cmd, start), None)

    def previous_revision(self, cmd: GitContext, rev: FileRevision) -> FileRevision | None:
        with _changed:
            reader = self._select_file(cmd, rev)
            return self._previous_file_entry(cmd, reader, rev)[1]

    def _previous_file_entry(
        self, cmd: GitContext, reader: FileReader, rev: FileRevision
    ) -> tuple[FileReader, FileRevision | None]:
        rev = reader.key(rev)
        reader.wait(self, lambda: rev in reader.previous)
        if rev not in reader.previous:
            # Restart from the pinned tip, not the lookahead commit: merges can
            # have pending siblings. Git --skip would skip processing renames.
            offset = reader.replay + len(reader.page.revisions) - 1
            reader = self._file_page(cmd, reader.tip, offset, rev)
            reader.wait(self, lambda: rev in reader.previous)
        return reader, reader.previous[rev]

    def _select_file(self, cmd: GitContext, start: FileRevision) -> FileReader:
        self._check_open()
        if self.file and self.file.cmd.repo_path == cmd.repo_path and self.file.usable and self.file.covers(start):
            return self.file
        return self._file_page(cmd, start, 0, start)

    def _file_page(self, cmd: GitContext, tip: FileRevision, offset: int, first: FileRevision) -> FileReader:
        for sibling in self.pages._cursors:
            page = sibling.file
            if (page and page.usable and page.cmd.repo_path == cmd.repo_path and page.replay == offset
                    and page.tip.filename == tip.filename and same_hash(page.tip.commit_hash, tip.commit_hash)):
                self._set_file(page)
                return page
        page = FileReader(cmd, tip, offset, first)
        _launch(page)
        self._set_file(page)
        return page

    def previous_commit(self, cmd: GitContext, start: str) -> ShortHash | None:
        with _changed:
            self._check_open()
            selected = self.commits
            commit = ShortHash(start)
            if (selected and selected.usable and selected.cmd.repo_path == cmd.repo_path
                    and (commit == selected.last or commit in selected.previous)):
                reader = selected
            else:
                # Only immutable Git IDs, never a symbolic ref, identify an existing walk.
                reader = self._commit_page(cmd, start, 0, None)
                reader.wait(self, lambda: reader.first is not None)
                if reader.first is None:
                    return None
                commit = reader.first
            reader.wait(self, lambda: commit in reader.previous)
            if commit not in reader.previous:
                reader = self._commit_page(cmd, reader.tip, reader.skip + len(reader.previous), commit)
                reader.wait(self, lambda: commit in reader.previous)
            return reader.previous[commit]

    def _commit_page(
        self, cmd: GitContext, tip: str, skip: int, expected: ShortHash | None
    ) -> CommitReader:
        for sibling in self.pages._cursors:
            page = sibling.commits
            if (page and page.usable and page.cmd.repo_path == cmd.repo_path
                    and page.tip == tip and page.skip == skip
                    and (page.first is not None or re.fullmatch(r"[0-9a-f]+", tip))):
                self._set_commits(page)
                return page
        page = CommitReader(cmd, tip, skip, expected)
        _launch(page)
        self._set_commits(page)
        return page

    def forward_edges(self, rev: FileRevision, tip: CommitHash) -> dict[FileRevision, FileRevision] | None:
        """Use only records already emitted from the requested branch tip."""
        with _changed:
            reader = self.file
            if not reader or reader.replay or not same_hash(reader.tip.commit_hash, tip):
                return None
            edges = {}
            for newer, older in pairwise(reader.page.revisions):
                if older.filename == rev.filename and same_hash(older.commit_hash, rev.commit_hash):
                    edges[rev] = newer
                    return edges
                edges[older] = newer
            return None

    def fork(self) -> HistoryCursor:
        with _changed:
            cursor = HistoryCursor(self.pages)
            cursor.follow(self)
            return cursor

    def follow(self, source: HistoryCursor) -> None:
        with _changed:
            self._check_open()
            self._set_file(source.file)
            self._set_commits(source.commits)

    def close(self) -> None:
        with _changed:
            self.closed = True
            self._set_file(None)
            self._set_commits(None)
            self.pages._cursors.discard(self)
            _changed.notify_all()

    def _set_file(self, reader: FileReader | None) -> None:
        previous, self.file = self.file, reader
        if reader:
            reader.owners.add(self)
        if previous and previous is not reader:
            previous.release(self)

    def _set_commits(self, reader: CommitReader | None) -> None:
        previous, self.commits = self.commits, reader
        if reader:
            reader.owners.add(self)
        if previous and previous is not reader:
            previous.release(self)

    def _check_open(self) -> None:
        if self.closed or not _enabled:
            raise AbortedGitCall("History cancelled", show_panel=False)


def start() -> None:
    global _enabled
    with _changed:
        _enabled = True


def shutdown() -> None:
    global _enabled
    with _changed:
        _enabled = False
        readers = list(_active)
        for reader in readers:
            reader.cancel()
    deadline = monotonic() + 5
    for reader in readers:
        reader.thread.join(max(0, deadline - monotonic()))
    if any(r.thread.is_alive() for r in readers):
        raise RuntimeError("Timed out stopping file history readers")


def _launch(reader: Reader) -> None:
    if not _enabled:
        raise AbortedGitCall("History is shutting down", show_panel=False)
    _active.add(reader)
    try:
        reader.thread.start()
    except RuntimeError:
        _active.remove(reader)
        raise


class Reader:
    def __init__(self, cmd: GitContext, start: str, filename: FullPath | None) -> None:
        self.cmd = cmd
        self.start = start
        self.filename = filename
        self.skip = 0
        self.replay = 0
        self.thread = Thread(target=self.drain, name="HistoryReader", daemon=True)
        self.proc: Popen | None = None
        self.finished = False
        self.cancelled = False
        self.error: Exception | None = None

        self.owners: set[HistoryCursor] = set()
        self.waiters = 0

    @property
    def usable(self) -> bool:
        return not self.cancelled and self.error is None

    def wait(self, cursor: HistoryCursor, ready: Callable[[], bool]) -> None:
        self.waiters += 1
        try:
            _changed.wait_for(lambda: ready() or self.finished or self.cancelled or cursor.closed)
            cursor._check_open()
            self.check()
        finally:
            self.waiters -= 1
            self.cancel_if_unused()

    def release(self, cursor: HistoryCursor) -> None:
        self.owners.discard(cursor)
        self.cancel_if_unused()

    def cancel_if_unused(self) -> None:
        if not self.owners and not self.waiters and not self.finished:
            self.cancel()

    def drain(self) -> None:
        limit = HISTORY_PAGE_SIZE + 1
        count = 0
        try:
            options = {"skip": self.skip} if self.skip else {}
            stream = stream_history(self.cmd, self.start, self.filename, self.replay + limit, self.track, **options)
            with closing(stream) as entries:
                for entry in islice(entries, self.replay, None):
                    with _changed:
                        if self.cancelled:
                            return
                        self.append(entry)
                        count += 1
                        _changed.notify_all()
            with _changed:
                if not self.cancelled and count < limit:
                    self.mark_root()
        except Exception as error:
            self.error = error
        finally:
            with _changed:
                self.finished = True
                _active.remove(self)
                _changed.notify_all()

    def append(self, entry: FileHistoryEntry) -> None:
        raise NotImplementedError

    def mark_root(self) -> None:
        raise NotImplementedError

    def track(self, proc: Popen) -> None:
        with _changed:
            self.proc = proc
            if self.cancelled:
                abort_proc(proc)

    def cancel(self) -> None:
        if not self.cancelled:
            self.cancelled = True
            if self.proc is not None and self.proc.poll() is None:
                abort_proc(self.proc)
            _changed.notify_all()

    def check(self) -> None:
        if self.cancelled:
            raise AbortedGitCall("File history cancelled", show_panel=False)
        if self.error is not None:
            # Only surface a panel when navigation actually needed this read.
            if isinstance(self.error, GitSavvyError) and not isinstance(self.error, AbortedGitCall):
                sublime.set_timeout(self.error.show_error_panel)
            raise self.error


class FileReader(Reader):
    def __init__(self, cmd: GitContext, tip: FileRevision, offset: int, first: FileRevision) -> None:
        super().__init__(cmd, tip.commit_hash, tip.filename)
        self.tip = tip
        self.replay = offset
        self.page_start = first
        self.page = FileHistoryPage(cmd.repo_path, first.filename, cmd.to_full_path)
        self.previous: dict[FileRevision, FileRevision | None] = {}

    def covers(self, rev: FileRevision) -> bool:
        return self.key(rev) == self.page_start or rev in self.previous or (
            bool(self.page.revisions) and self.page.revisions[-1] == rev
        )

    def key(self, rev: FileRevision) -> FileRevision:
        if rev.filename == self.page_start.filename and same_hash(rev.commit_hash, self.page_start.commit_hash):
            return self.page_start
        return rev

    def recent(self, cursor: HistoryCursor, start: FullPath | FileRevision) -> FileRevision | None:
        if isinstance(start, FileRevision) and self.page_start != self.key(start):
            return start
        self.wait(cursor, lambda: bool(self.page.revisions))
        return self.page.revisions[0] if self.page.revisions else None

    def append(self, entry: FileHistoryEntry) -> None:
        self.page.append(entry)
        revisions = self.page.revisions
        if len(revisions) >= 2:
            self.previous[revisions[-2]] = revisions[-1]
        page_start = self.page_start
        if self.replay and len(revisions) == 1 and not same_hash(page_start.commit_hash, revisions[0].commit_hash):
            raise ValueError("Unexpected first revision on history page")
        if page_start not in self.previous:
            if not same_hash(page_start.commit_hash, revisions[0].commit_hash):
                self.previous[page_start] = revisions[0]
            elif revisions[0] in self.previous:
                self.previous[page_start] = self.previous[revisions[0]]

    def mark_root(self) -> None:
        revisions = self.page.revisions
        if revisions:
            self.previous[revisions[-1]] = None
        if self.replay and not revisions:
            raise ValueError("Missing lookahead revision on history page")
        if self.page_start not in self.previous:
            self.previous[self.page_start] = None


class CommitReader(Reader):
    """Topological neighbors belong to the walk from this tip, not to a branch in isolation."""

    def __init__(self, cmd: GitContext, tip: str, skip: int = 0, expected: ShortHash | None = None) -> None:
        super().__init__(cmd, tip, None)
        self.tip = tip
        self.skip = skip
        self.expected = expected
        self.first: ShortHash | None = None
        self.last: ShortHash | None = None
        self.previous: dict[ShortHash, ShortHash | None] = {}

    def append(self, entry: FileHistoryEntry) -> None:
        commit = entry.remember_commit(self.cmd.repo_path)
        if self.last is None:
            if self.expected is not None:
                if not same_hash(commit, self.expected):
                    raise ValueError("Unexpected first commit on history page")
                commit = self.expected
            else:
                self.tip = commit  # Pin continuations even when the starting ref was symbolic.
            self.first = commit
        else:
            self.previous[self.last] = commit
        self.last = commit

    def mark_root(self) -> None:
        if self.last is not None:
            self.previous[self.last] = None
        elif self.expected is not None:
            raise ValueError("Missing lookahead commit on history page")
