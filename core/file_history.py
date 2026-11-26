"""File revisions and the immutable backward links learned from Git's log."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, NamedTuple

from .caches import Cache
from .types import CommitHash, FullPath, ShortHash, ShortPath


@dataclass(frozen=True)
class FileStatus:
    mode: str
    from_path: ShortPath
    to_path: ShortPath | None = None


class FileHistoryEntry(NamedTuple):
    short_hash: ShortHash
    date: str
    subject: str
    status: FileStatus | None

    def remember_commit(self) -> ShortHash:
        commit_info_cache[self.short_hash] = CommitHistoryInfo(self.subject, self.date)
        return self.short_hash


class FileRevision(NamedTuple):
    """A file in a commit's tree. The full filename is its name *in that tree*."""
    commit_hash: CommitHash
    filename: FullPath


class FileHistory(NamedTuple):
    recent: FileRevision | None    # last change at or before the snapshot
    previous: FileRevision | None  # last change strictly before it


class CommitHistoryInfo(NamedTuple):
    subject: str
    date: str


# Backward links have no branch ambiguity. Forward links belong to the
# view that selected the tip, not to the file revision.
file_history: dict[FileRevision, FileHistory] = Cache(maxsize=8192)
commit_info_cache: dict[str, CommitHistoryInfo] = Cache(maxsize=8192)
HISTORY_PAGE_SIZE = 200


class FileHistoryPage:
    """Publish immutable links as records arrive; the last record is still lookahead."""

    def __init__(self, filename: FullPath, to_full_path: Callable[[str], FullPath]) -> None:
        self.filename = filename
        self.to_full_path = to_full_path
        self.revisions: list[FileRevision] = []

    def append(self, entry: FileHistoryEntry, *, cache_previous: bool = True) -> None:
        revision = FileRevision(entry.remember_commit(), self.filename)
        if cache_previous and self.revisions:
            newer = self.revisions[-1]
            file_history[newer] = FileHistory(newer, revision)
        self.revisions.append(revision)
        if entry.status and entry.status.to_path is not None:
            self.filename = self.to_full_path(entry.status.from_path)

    def mark_root(self) -> None:
        if self.revisions:
            root = self.revisions[-1]
            file_history[root] = FileHistory(root, None)


def same_hash(a: str, b: str) -> bool:
    """Compare Git object IDs that may use different abbreviation lengths."""
    return a.startswith(b) or b.startswith(a)


def date_from_committer_date(committer_date: str) -> str:
    date, _, _ = committer_date.partition(" ")
    try:
        year, month, day = date.split("-")
        return "-".join((str(int(year)), str(int(month)), str(int(day))))
    except ValueError:
        return date
