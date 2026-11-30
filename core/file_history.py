"""Records from Git's file log, following the path through renames."""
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

    def remember_commit(self, repo: FullPath) -> ShortHash:
        commit_info_cache[repo, self.short_hash] = CommitHistoryInfo(self.subject, self.date)
        return self.short_hash


class FileRevision(NamedTuple):
    """A file in a commit's tree. The full filename is its name *in that tree*."""
    commit_hash: CommitHash
    filename: FullPath


class CommitHistoryInfo(NamedTuple):
    subject: str
    date: str


commit_info_cache: dict[tuple[FullPath, ShortHash], CommitHistoryInfo] = Cache(maxsize=8192)
HISTORY_PAGE_SIZE = 200


class FileHistoryPage:
    """Accumulate changes in walk order, recording each path as it was at that commit."""

    def __init__(self, repo: FullPath, filename: FullPath, to_full_path: Callable[[str], FullPath]) -> None:
        self.repo = repo
        self.filename = filename
        self.to_full_path = to_full_path
        self.revisions: list[FileRevision] = []

    def append(self, entry: FileHistoryEntry) -> None:
        revision = FileRevision(entry.remember_commit(self.repo), self.filename)
        self.revisions.append(revision)
        if entry.status and entry.status.to_path is not None:
            self.filename = self.to_full_path(entry.status.from_path)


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
