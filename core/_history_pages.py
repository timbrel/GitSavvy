"""Read ahead without waiting for a whole page of file history."""
from __future__ import annotations

from contextlib import closing
from itertools import islice
import re
from subprocess import Popen
from threading import Condition, Thread
from time import monotonic
from typing import Callable, TypedDict, TYPE_CHECKING
from weakref import WeakSet

import sublime

from .exceptions import AbortedGitCall, GitSavvyError
from .fns import pairwise
from .file_history import HISTORY_PAGE_SIZE, FileHistoryEntry, FileHistoryPage, FileRevision, same_hash
from ._history_stream import stream_history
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
    """The scope in which cursors may share an immutable walk."""

    def __init__(self) -> None:
        self.files: WeakSet[FileReader] = WeakSet()
        self.commits: WeakSet[CommitReader] = WeakSet()


class FilePosition(TypedDict):
    repo: FullPath
    tip: CommitHash
    filename: FullPath
    replay: int
    first: CommitHash
    first_filename: FullPath


class CommitPosition(TypedDict):
    repo: FullPath
    tip: str
    skip: int
    first: ShortHash


class HistoryCheckpoint(TypedDict, total=False):
    file: FilePosition
    commits: CommitPosition


class HistoryCursor:
    """Select a walk per participant: intersecting topological logs can disagree."""

    def __init__(self, pages: HistoryPages) -> None:
        self.pages = pages
        self.file: FileReader | None = None
        self.commits: CommitReader | None = None
        self._file_resume: FilePosition | None = None
        self._commit_resume: CommitPosition | None = None
        self.closed = False

    def recent_revision(self, cmd: GitContext, start: FullPath | FileRevision) -> FileRevision | None:
        self._check_open()
        if isinstance(start, FileRevision):
            with _changed:
                return self._select_file(cmd, start).recent(self, start)

        # Pin HEAD, not the first file change: at a merge the walk can
        # still have siblings pending after emitting that change.
        tip = FileRevision(cmd.resolve("HEAD"), start)
        with _changed:
            self._check_open()
            return self._file_page(cmd, tip, 0, tip).recent(self, start)

    def previous_revision(self, cmd: GitContext, rev: FileRevision) -> FileRevision | None:
        with _changed:
            reader = self._select_file(cmd, rev)
            rev = reader.key(rev)
            reader.wait(self, lambda: rev in reader.previous)
            if rev not in reader.previous:
                # Replay from the pinned tip; git --skip would skip processing renames.
                offset = reader.replay + len(reader.page.revisions) - 1
                reader = self._file_page(cmd, reader.tip, offset, rev)
                reader.wait(self, lambda: rev in reader.previous)
            return reader.previous[rev]

    def _select_file(self, cmd: GitContext, start: FileRevision) -> FileReader:
        self._check_open()
        if (position := self._file_resume) and position["repo"] == cmd.repo_path:
            tip = FileRevision(position["tip"], position["filename"])
            first = FileRevision(position["first"], position["first_filename"])
            page = self._file_page(cmd, tip, position["replay"], first)
            page.wait(self, lambda: page.covers(start))
        if self.file and self.file.cmd.repo_path == cmd.repo_path and self.file.usable and self.file.covers(start):
            return self.file
        return self._file_page(cmd, start, 0, start)

    def _file_page(self, cmd: GitContext, tip: FileRevision, offset: int, first: FileRevision) -> FileReader:
        for page in self.pages.files:
            if (page.usable and page.cmd.repo_path == cmd.repo_path and page.replay == offset
                    and page.tip.filename == tip.filename and same_hash(page.tip.commit_hash, tip.commit_hash)):
                self._set_file(page)
                return page
        page = FileReader(cmd, tip, offset, first)
        _launch(page)
        self.pages.files.add(page)
        self._set_file(page)
        return page

    def previous_commit(self, cmd: GitContext, start: str) -> ShortHash | None:
        with _changed:
            self._check_open()
            commit = ShortHash(start)
            if ((position := self._commit_resume) and position["repo"] == cmd.repo_path
                    and re.fullmatch(r"[0-9a-f]+", start)):
                page = self._commit_page(cmd, position["tip"], position["skip"], position["first"])
                page.wait(self, lambda: page.key(commit) is not None)
            selected = self.commits
            if (selected and selected.usable and selected.cmd.repo_path == cmd.repo_path
                    and (selected_commit := selected.key(commit)) is not None):
                reader = selected
                commit = selected_commit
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
        for page in self.pages.commits:
            if (page.usable and page.cmd.repo_path == cmd.repo_path
                    and page.tip == tip and page.skip == skip
                    and (page.first is not None or re.fullmatch(r"[0-9a-f]+", tip))):
                self._set_commits(page)
                return page
        page = CommitReader(cmd, tip, skip, expected)
        _launch(page)
        self.pages.commits.add(page)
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

    def checkpoint(self) -> HistoryCheckpoint:
        """Describe the selected pages, not their read-ahead buffers or visited edges."""
        with _changed:
            checkpoint: HistoryCheckpoint = {}
            if (file := self.file) and file.usable:
                checkpoint["file"] = FilePosition(
                    repo=file.cmd.repo_path, tip=file.tip.commit_hash, filename=file.tip.filename,
                    replay=file.replay, first=file.page_start.commit_hash, first_filename=file.page_start.filename,
                )
            elif self._file_resume:
                checkpoint["file"] = self._file_resume.copy()
            if (commits := self.commits) and commits.usable and commits.first:
                checkpoint["commits"] = CommitPosition(
                    repo=commits.cmd.repo_path, tip=commits.tip, skip=commits.skip, first=commits.first,
                )
            elif self._commit_resume:
                checkpoint["commits"] = self._commit_resume.copy()
            return checkpoint

    def restore(self, checkpoint: HistoryCheckpoint) -> None:
        """Restore only coordinates; open a reader when that kind of history is queried."""
        with _changed:
            self._check_open()
            self._set_file(None)
            self._set_commits(None)
            if file := checkpoint.get("file"):
                self._file_resume = file.copy()
            if commits := checkpoint.get("commits"):
                self._commit_resume = commits.copy()

    def fork(self) -> HistoryCursor:
        with _changed:
            cursor = HistoryCursor(self.pages)
            self._check_open()
            cursor._set_file(self.file)
            cursor._set_commits(self.commits)
            cursor._file_resume = self._file_resume
            cursor._commit_resume = self._commit_resume
            return cursor

    def close(self) -> None:
        with _changed:
            self.closed = True
            self._set_file(None)
            self._set_commits(None)
            _changed.notify_all()

    def _set_file(self, reader: FileReader | None) -> None:
        self._file_resume = None
        previous, self.file = self.file, reader
        if reader:
            reader.owners.add(self)
        if previous and previous is not reader:
            previous.release(self)

    def _set_commits(self, reader: CommitReader | None) -> None:
        self._commit_resume = None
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
        key = self.key(rev)
        return key == self.page_start or key in self.previous or (
            bool(self.page.revisions) and self.page.revisions[-1] == key
        )

    def key(self, rev: FileRevision) -> FileRevision:
        if rev.filename == self.page_start.filename and same_hash(rev.commit_hash, self.page_start.commit_hash):
            return self.page_start
        if rev in self.previous:
            return rev
        return next((entry for entry in self.page.revisions
                     if entry.filename == rev.filename and same_hash(entry.commit_hash, rev.commit_hash)), rev)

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

    def key(self, commit: ShortHash) -> ShortHash | None:
        if commit == self.last or commit in self.previous:
            return commit
        if re.fullmatch(r"[0-9a-f]{4,64}", commit):
            if self.last and same_hash(self.last, commit):
                return self.last
            return next((oid for oid in self.previous if same_hash(oid, commit)), None)
        return None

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
