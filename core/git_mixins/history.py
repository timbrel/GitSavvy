from __future__ import annotations
from dataclasses import dataclass
import email.utils
from itertools import groupby
import os
import re
from typing import Callable, Iterator, List, Literal, NamedTuple, Optional, overload, Sequence

from .. import cat_file
from ..exceptions import AbortedGitCall, GitSavvyError
from GitSavvy.core.dates import fuzzy
from GitSavvy.core.fns import pairwise
from GitSavvy.core.git_command import mixin_base
from GitSavvy.core.parse_diff import Hunk, SplittedDiff
from GitSavvy.core.caches import Cache, cached
from GitSavvy.core.types import CommitHash, FullHash, FullPath, ShortHash, ShortPath


class LogEntry(NamedTuple):
    short_hash: ShortHash
    long_hash: FullHash
    ref: str
    summary: str
    raw_body: str
    author: str
    email: str
    datetime: str


class RefLogEntry(NamedTuple):
    short_hash: ShortHash
    long_hash: FullHash
    summary: str
    reflog_name: str
    reflog_selector: str
    author: str
    datetime: str


class CommitInfo(NamedTuple):
    short_hash: ShortHash
    subject: str
    date: str


@dataclass(frozen=True)
class FileStatus:
    mode: str
    from_path: ShortPath
    to_path: ShortPath | None = None


class FileHistoryEntry(NamedTuple):
    short_hash: ShortHash
    date: str
    subject: str
    status: Optional[FileStatus]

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
previous_by_commit: dict[ShortHash, ShortHash | None] = Cache(maxsize=8192)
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


def is_dynamic_ref(ref: Optional[str]) -> bool:
    return (
        not ref
        or ref == "HEAD"
        or ref.startswith(":")
        or ref.startswith("HEAD:")
    )


class HistoryMixin(mixin_base):

    def log(self, author=None, branch=None, file_path=None, start_end=None, cherry=None,
            limit=6000, skip=None, reverse=False, all_branches=False, msg_regexp=None,
            diff_regexp=None, first_parent=False, merges=False, no_merges=False, topo_order=False,
            follow=False, show_panel_on_error=True) -> List[LogEntry]:
        if follow and not file_path:
            raise RuntimeError("follow=True requires file_path")

        log_output = self.git(
            "log",
            "--max-count={}".format(limit) if limit else None,
            "--skip={}".format(skip) if skip else None,
            "--reverse" if reverse else None,
            r"--format=%h%n%H%n%D%n%s%n%an%n%ae%n%at%x00%B%x00%x00%n",  # `r"` to disable Sublime string highlighting
            "--author={}".format(author) if author else None,
            "--grep={}".format(msg_regexp) if msg_regexp else None,
            "--cherry" if cherry else None,
            "--G" if diff_regexp else None,
            diff_regexp if diff_regexp else None,
            "--first-parent" if first_parent else None,
            "--no-merges" if no_merges else None,
            "--merges" if merges else None,
            "--topo-order" if topo_order else None,
            "--follow" if follow else None,
            "--all" if all_branches else None,
            "{}..{}".format(*start_end) if start_end else None,
            branch if branch else None,
            "--" if file_path else None,
            file_path if file_path else None,
            show_panel_on_error=show_panel_on_error
        ).strip("\x00")

        entries = []
        for entry in log_output.split("\x00\x00\n"):
            entry = entry.strip()
            if not entry:
                continue
            entry, raw_body = entry.split("\x00")

            short_hash, long_hash, ref, summary, author, email, datetime = entry.split("\n")
            entries.append(LogEntry(short_hash, long_hash, ref, summary, raw_body, author, email, datetime))

        return entries

    def log_generator(self, limit=6000, **kwargs) -> Iterator[LogEntry]:
        # Generator for show_log_panel
        skip = 0
        while True:
            logs = self.log(limit=limit, skip=skip, **kwargs)
            yield from logs
            if len(logs) < limit:
                break
            skip += limit

    def reflog(self, limit=6000, skip=None, all_branches=False):
        log_output = self.git(
            "reflog",
            "-{}".format(limit),
            "--skip={}".format(skip) if skip else None,
            '--format=%h%n%H%n%s%n%gs%n%gd%n%an%n%at%x00%x00%n',
            "--all" if all_branches else None,
        ).strip("\x00")

        entries = []
        for entry in log_output.split("\x00\x00\n"):
            entry = entry.strip()
            if not entry:
                continue
            short_hash, long_hash, summary, reflog_name, reflog_selector, author, datetime = \
                entry.split("\n")
            entries.append(RefLogEntry(
                short_hash, long_hash, summary, reflog_name, reflog_selector, author, datetime))

        return entries

    def resolve_reflog_refs(self, refs: Sequence[str]) -> dict[str, FullHash]:
        """Resolve numeric reflog selectors, retaining direct reads for files repos."""
        selectors = [
            (match[1], int(match[2]), ref)
            for ref in refs
            if (match := re.fullmatch(r"(.+)@\{(\d+)\}", ref))
        ]
        if selectors and cat_file.is_enabled_for(self):
            return self.resolve_commit_refs([ref for _, _, ref in selectors])

        resolved: dict[str, FullHash] = {}
        for name, entries in groupby(sorted(selectors), key=lambda entry: entry[0]):
            # HEAD belongs to this checkout; local branches are shared by all worktrees.
            if name == "HEAD":
                path = os.path.join(self.git_dir, "logs", "HEAD")
            else:
                branch = name[len("refs/heads/"):] if name.startswith("refs/heads/") else name
                path = os.path.join(self.git_common_dir, "logs", "refs", "heads", branch)

            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    lines = f.read().splitlines()
            except OSError:
                continue

            for _, index, ref in entries:
                if index < len(lines):
                    fields = lines[-1 - index].split(maxsplit=2)
                    resolved[ref] = FullHash(fields[1])

        return resolved

    def reflog_generator(self, limit=6000, skip=None):
        skip = 0
        while True:
            logs = self.reflog(limit=limit, skip=skip)
            if not logs:
                break
            for entry in logs:
                yield (["{} {}".format(entry.reflog_selector, entry.reflog_name),
                        "{} {}".format(entry.short_hash, entry.summary),
                        "{}, {}".format(entry.author, fuzzy(entry.datetime))],
                       entry.long_hash)
            skip = skip + limit

    def log1(self, commit_hash):
        """
        Return a single LogEntry of a commit.
        """
        return self.log(start_end=("{0}~1".format(commit_hash), commit_hash), limit=1)[0]

    def log_merge(self, merge_hash):
        """
        Return all LogEntry of a merge.
        """
        ret = self.log(
            start_end=("{0}~1".format(merge_hash), merge_hash), topo_order=True, reverse=True)
        return ret[0:(len(ret) - 1)]

    def commits_of_merge(self, merge_hash):
        """
        Return commits of a merge.
        """
        return self.git(
            "rev-list", "--topo-order", "{0}~1..{0}".format(merge_hash)).strip().split("\n")[1:]

    def commit_parents(self, commit_hash):
        """
        Return parents of a commit.
        """
        return self.git("rev-list", "-1", "--parents", commit_hash).strip().split(" ")[1:]

    def commit_is_merge(self, commit_hash):
        sha = self.git("rev-list", "--merges", "-1", "{0}~1..{0}".format(commit_hash)).strip()
        return sha != ""

    def commit_is_ancestor_of_head(self, commit_hash: str) -> bool:
        return self._commit_is_ancestor(commit_hash, "HEAD")

    def _commit_is_ancestor(self, commit_hash: str, tip: str) -> bool:
        try:
            self.git_throwing_silently("merge-base", "--is-ancestor", commit_hash, tip)
        except AbortedGitCall:
            raise
        except GitSavvyError:
            return False
        else:
            return True

    @overload
    def resolve(
        self,
        commitish: str,
        *,
        short: Literal[True],
        on_error: Literal["show_panel", "suppress_panel"] = "show_panel"
    ) -> ShortHash: ...

    @overload
    def resolve(
        self,
        commitish: str,
        *,
        short: Literal[True],
        on_error: Literal["ignore"]
    ) -> ShortHash | None: ...

    @overload
    def resolve(
        self,
        commitish: str,
        *,
        short: Literal[False] = False,
        on_error: Literal["show_panel", "suppress_panel"] = "show_panel"
    ) -> FullHash: ...

    @overload
    def resolve(
        self,
        commitish: str,
        *,
        short: Literal[False] = False,
        on_error: Literal["ignore"]
    ) -> FullHash | None: ...

    def resolve(self, commitish, *, short=False, on_error="show_panel"):
        """Resolve a revision to an object ID; index expressions are unsupported."""
        if (
            commitish and not short
            and "@{" not in commitish  # cat-file is known to die on out-of-range reflogs
            and cat_file.is_enabled_for(self, commitish)
        ):
            try:
                line, = cat_file.read_object_metadata(self, [commitish], show_panel_on_error=False, for_resolve=True)
            except AbortedGitCall:
                raise
            except GitSavvyError:
                pass
            else:
                oid, _, kind = line.partition(" ")
                if kind in ("commit", "tree", "blob", "tag"):
                    return FullHash(oid)

        resolved = self.git(
            "rev-parse",
            "--verify",
            "--short" if short else None,
            commitish,
            throw_on_error=on_error != "ignore",
            show_panel_on_error=on_error == "show_panel"
        ).strip()
        if on_error == "ignore":
            return resolved or None
        return resolved

    def resolve_commit_refs(self, refs: Sequence[str]) -> dict[str, FullHash]:
        """Resolve commit refs, omitting missing/non-commit refs."""
        refs = list(dict.fromkeys(refs))
        if not refs:
            return {}

        batch_refs = [ref for ref in refs if "@{" not in ref]
        lines = cat_file.read_object_metadata(self, batch_refs) if batch_refs else []
        resolved = {}

        for ref, line in zip(batch_refs, lines):
            oid, _, object_type = line.partition(" ")
            if object_type == "commit":
                resolved[ref] = FullHash(oid)

        for ref in refs:
            if "@{" in ref:
                oid = self.git(
                    "rev-parse", "--verify", "--quiet", ref + "^{commit}",
                    throw_on_error=False, show_panel_on_error=False
                ).strip()
                if oid:
                    resolved[ref] = FullHash(oid)
        return resolved

    def resolve_commitish(self, ref: str) -> ShortHash:
        return self.resolve(ref, short=True)

    @overload
    def resolve_tag(
        self,
        tag_name: str,
        *,
        lenient: Literal[False] = False
    ) -> tuple[CommitHash, CommitHash]: ...

    @overload
    def resolve_tag(
        self,
        tag_name: str,
        *,
        lenient: Literal[True]
    ) -> tuple[CommitHash, CommitHash] | None: ...

    def resolve_tag(self, tag_name: str, *, lenient: bool = False):
        ref = tag_name if tag_name.startswith("refs/tags/") else f"refs/tags/{tag_name}"
        output = self.git(
            "show-ref",
            "--dereference",
            ref,
            throw_on_error=not lenient,
            show_panel_on_error=not lenient
        ).strip()
        if not output:
            return None

        tag_ref_hash = None
        dereferenced_target_hash = None
        for line in output.splitlines():
            commit_hash, ref_name = line.split(" ", 1)
            if ref_name == ref:
                tag_ref_hash = FullHash(commit_hash)
            elif ref_name == f"{ref}^{{}}":
                dereferenced_target_hash = FullHash(commit_hash)

        if not tag_ref_hash:
            return None

        return (tag_ref_hash, dereferenced_target_hash or tag_ref_hash)

    def to_short_hash(self, commit_hash: FullHash | ShortHash) -> ShortHash:
        short_hash_length = self.get_short_hash_length()
        return ShortHash(commit_hash[:short_hash_length])

    def get_short_hash_length(self) -> int:
        short_hash_length = self.current_state().get("short_hash_length")
        if not short_hash_length:
            short_hash_length = self.update_short_hash_length(len(self.resolve("HEAD", short=True)))

        return short_hash_length

    def update_short_hash_length(self, observed_length: int) -> int:
        """Remember the longest observed abbreviation; never shrink our cached length."""
        cached_length = self.current_state().get("short_hash_length", 0)
        short_hash_length = max(cached_length, observed_length)
        if short_hash_length != cached_length:
            self.update_store({"short_hash_length": short_hash_length})
        return short_hash_length

    def guess_worktree_path(self, rev: FileRevision) -> FullPath:
        """Best effort for opening/identifying a worktree file, not a blob lookup."""
        if os.path.exists(rev.filename) or not self.commit_is_ancestor_of_head(rev.commit_hash):
            return rev.filename
        return self.check_path_at_newer_commit(rev, self.resolve("HEAD"))

    @cached(not_if={})
    def check_path_at_older_commit(self, rev: FileRevision, older_commit: CommitHash) -> FullPath:
        """Follow the name at rev backwards to an ancestor tree."""
        if rev.commit_hash == older_commit:
            return rev.filename
        known: FileRevision | None = rev
        while known:
            if same_hash(known.commit_hash, older_commit):
                return known.filename
            entry = file_history.get(known)
            known = entry.previous if entry else None

        return self._follow_path_back(rev.filename, rev.commit_hash, older_commit)

    def check_path_from_head(self, filename: FullPath, older_commit: CommitHash) -> FullPath:
        """Start the rename walk at HEAD without resolving a moving cache key."""
        if older_commit == "HEAD":
            return filename
        return self._follow_path_back(filename, "HEAD", older_commit)

    def _follow_path_back(self, filename: FullPath, start: str, older_commit: CommitHash) -> FullPath:
        output = self.git(
            "log", "--format=", "--follow", "--name-status", "-z",
            f"{older_commit}..{start}", "--", filename
        )
        for status in parse_name_status_z(output):
            if status.to_path is not None:
                filename = self.to_full_path(status.from_path)
        return filename

    @cached(not_if={})
    def check_path_at_newer_commit(self, rev: FileRevision, newer_commit: CommitHash) -> FullPath:
        """Follow renames toward this descendant, irrespective of names on disk."""
        if rev.commit_hash == newer_commit:
            return rev.filename
        commit, filename = rev
        while not same_hash(commit, newer_commit):
            # With a single pathspec, a rename away is visible as a deletion.
            # Inspect the first such commit unfiltered to learn the destination.
            deletions = self.git(
                "log", "--ancestry-path", "--topo-order", "--reverse", "--no-renames",
                "--diff-filter=D", "--format=%H", f"{commit}..{newer_commit}", "--", filename
            ).splitlines()
            if not deletions:
                break
            commit = FullHash(deletions[0])
            source = self.to_short_path(filename)
            output = self.git("show", "--find-renames", "--name-status", "--format=", "-z", commit)
            target = next((
                s.to_path for s in parse_name_status_z(output)
                if s.mode.startswith("R") and s.from_path == source
            ), None)
            if not target:
                break
            filename = self.to_full_path(target)
        return filename

    @cached(not_if={"base_commit": is_dynamic_ref, "target_commit": is_dynamic_ref})
    def list_touched_filenames(
        self,
        base_commit: Optional[str],
        target_commit: Optional[str],
        cached: Optional[bool] = None
    ) -> list[ShortPath]:
        return self.git(
            "diff",
            "--name-only",
            "--cached" if cached else None,
            base_commit,
            target_commit
        ).strip().splitlines()

    @cached(not_if={"commit": is_dynamic_ref})
    def file_paths_at_commit(self, commit: str, paths: tuple[str, ...]) -> set[str]:
        """Return the requested repository-relative paths present at commit."""
        output = self.git("ls-tree", "-r", "-z", "--name-only", commit, "--", *paths)
        return {path for path in output.split("\0") if path}

    def get_revision_content(self, rev: FileRevision) -> str:
        return self.get_file_content_at_commit(rev.filename, rev.commit_hash)

    @cached(not_if={"commit_hash": is_dynamic_ref})
    def get_file_content_at_commit(self, filename: str, commit_hash: Optional[str]) -> str:
        filename = self.to_short_path(filename)
        return self.git("show", "{}:{}".format(commit_hash or "", filename))

    def find_matching_lineno_in_file_history(
        self,
        base_commit: CommitHash | None,
        target_commit: CommitHash | None,
        line: int,
        file_path: FullPath
    ) -> int:
        """
        Return the target line while following renames for a HEAD-anchored file.

        `file_path` is the current/HEAD filename for the logical file history.
        `line` is in that file at `base_commit`, or in the working tree if
        `base_commit` is None.  The result is the corresponding line at
        `target_commit`, or in the working tree if `target_commit` is None.
        """
        if not (base_commit or target_commit):
            return line
        target: tuple[Optional[str], str]
        if base_commit:
            base = FileRevision(base_commit, self.check_path_from_head(file_path, base_commit))
            if target_commit:
                target = FileRevision(target_commit, self.check_path_from_head(file_path, target_commit))
            else:
                target = (None, file_path)
            return self.find_matching_lineno_between_files(base, target, line)

        if target_commit:
            target = FileRevision(target_commit, self.check_path_from_head(file_path, target_commit))
            return self.reverse_find_matching_lineno_between_files(
                target,
                (None, file_path),
                line
            )

        return line

    def find_matching_lineno(self, base_commit="HEAD", target_commit="HEAD", line=1, file_path=None):
        # type: (Optional[str], Optional[str], int, str) -> int
        """
        Return the matching line of the target_commit given the line number of the base_commit.
        """
        if not file_path:
            file_path = self.file_path

        diff = self.no_context_diff(base_commit, target_commit, file_path)
        return self.adjust_line_according_to_diff(diff, line)

    def find_matching_lineno_between_files(
        self,
        base: tuple[str, str],
        target: tuple[Optional[str], str],
        line: int
    ) -> int:
        """
        Return the matching line in target file for a line in base file.

        The target commit may be None to compare against the working tree.
        """
        diff = self.no_context_diff_between_files(base, target)
        return self.adjust_line_according_to_diff(diff, line)

    def reverse_find_matching_lineno(self, base_commit="HEAD", target_commit="HEAD", line=1, file_path=None):
        # type: (Optional[str], Optional[str], int, str) -> int
        """
        Return the matching line of the base_commit given the line number of the target_commit.
        """
        if not file_path:
            file_path = self.file_path

        diff = self.no_context_diff(base_commit, target_commit, file_path)
        return self.reverse_adjust_line_according_to_diff(diff, line)

    def reverse_find_matching_lineno_between_files(
        self,
        base: tuple[str, str],
        target: tuple[Optional[str], str],
        line: int
    ) -> int:
        """
        Return the matching line in base file for a line in target file.

        The target commit may be None to compare against the working tree.
        """
        diff = self.no_context_diff_between_files(base, target)
        return self.reverse_adjust_line_according_to_diff(diff, line)

    @cached(not_if={"base_commit": is_dynamic_ref, "target_commit": is_dynamic_ref})
    def no_context_diff(self, base_commit, target_commit, file_path=None):
        # type: (Optional[str], Optional[str], Optional[str]) -> str
        cmd = [
            "diff",
            "--no-color",
            "-U0",
            base_commit or "-R",
            target_commit,
        ]
        if file_path:
            cmd += ["--", file_path]

        return self.git(*cmd)

    @cached(
        not_if={
            "base": lambda ref: is_dynamic_ref(ref[0]),
            "target": lambda ref: is_dynamic_ref(ref[0])
        }
    )
    def no_context_diff_between_files(
        self,
        base: tuple[str, str],
        target: tuple[Optional[str], str]
    ) -> str:
        base_commit, base_file_path = base
        target_commit, target_file_path = target
        base_file_path = self.to_short_path(base_file_path)
        target_file_path = self.to_short_path(target_file_path)
        base_spec = "{}:{}".format(base_commit, base_file_path)
        if target_commit:
            target_spec = "{}:{}".format(target_commit, target_file_path)
            return self.git("diff", "--no-color", "-U0", base_spec, target_spec)
        return self.git("diff", "--no-color", "-U0", base_spec, "--", target_file_path)

    def adjust_line_according_to_diff(self, diff: str, line: int) -> int:
        hunks = SplittedDiff.from_string(diff).hunks
        if not hunks:
            return line

        return self.adjust_line_according_to_hunks(hunks, line)

    def reverse_adjust_line_according_to_diff(self, diff: str, line: int) -> int:
        hunks = SplittedDiff.from_string(diff).hunks
        if not hunks:
            return line

        return self.reverse_adjust_line_according_to_hunks(hunks, line)

    def adjust_line_according_to_hunks(self, hunks: Sequence[Hunk], line: int) -> int:
        for hunk in reversed(hunks):
            metadata = hunk.metadata()
            from_start = (
                metadata.from_start
                if metadata.from_length
                else metadata.from_start + 1
            )
            to_start = (
                metadata.to_start
                if metadata.to_length
                else metadata.to_start + 1
            )
            from_end = from_start + metadata.from_length
            to_end = to_start + metadata.to_length

            if from_end <= line:
                return to_end + line - from_end
            elif from_start <= line:
                return to_start

        # fails to find matching
        return line

    def reverse_adjust_line_according_to_hunks(self, hunks: Sequence[Hunk], line: int) -> int:
        for hunk in reversed(hunks):
            metadata = hunk.metadata()
            from_start = metadata.from_start
            to_start = metadata.to_start
            if metadata.to_length == 0:
                to_start += 1
            elif metadata.from_length == 0:
                from_start += 1
            from_end = from_start + metadata.from_length
            to_end = to_start + metadata.to_length

            if to_end <= line:
                return from_end + line - to_end
            elif to_start <= line:
                return from_start

        # fails to find matching
        return line

    @cached(not_if={"commit_hash": is_dynamic_ref})
    def read_commit(
        self,
        commit_hash,
        file_path=None,
        show_diffstat=True,
        show_patch=True,
        ignore_whitespace=False
    ):
        # type: (str, Optional[str], bool, bool, bool) -> str
        stdout = self.git(
            "show",
            "--no-color",
            "--format=fuller",
            "--stat" if show_diffstat else None,
            "--ignore-all-space" if ignore_whitespace else None,
            "--patch" if show_patch else None,
            commit_hash,
            "--" if file_path else None,
            file_path if file_path else None,
            decode=False
        )
        try:
            rv = self.strict_decode(stdout)
        except UnicodeDecodeError:
            rv = "-- Partially decoded output; � denotes decoding errors --\n"
            rv += stdout.decode("utf-8", "replace")
        return rv

    def commit_subject_and_date(self, commit_hash: ShortHash) -> CommitInfo:
        try:
            info = commit_info_cache[commit_hash]
        except KeyError:
            entry = next(self._history_entries(commit_hash, None, None, limit=1), None)
            if entry is None:
                raise ValueError(f"no history reachable from {commit_hash!r}")
            info = commit_info_cache[entry.remember_commit()]
        return CommitInfo(commit_hash, info.subject, info.date)

    def commit_subject_and_date_from_patch(self, patch: str) -> CommitInfo:
        commit_hash: FullHash | None = None
        date = subject = ""
        for line in patch.splitlines():
            if line.startswith("commit "):
                # The commit line can include decorations we must split off!
                commit_hash = FullHash(line[7:].split(" ", 1)[0])
            # CommitDate: Tue Dec 20 18:21:40 2022 +0100
            elif line.startswith("CommitDate: ") and (parsed_date := email.utils.parsedate(line[12:])):
                date = "-".join(map(str, parsed_date[:3]))
            elif line.startswith("    "):
                subject = line.lstrip()
                break

        if commit_hash is None:
            raise ValueError("Patch does not contain a commit hash")
        return CommitInfo(self.to_short_hash(commit_hash), subject, date)

    def previous_commit(self, current_commit: str) -> ShortHash | None:
        """Previous entry in the unfiltered, topologically ordered commit log."""
        try:
            return previous_by_commit[ShortHash(current_commit)]
        except KeyError:
            history = self._walk_commits(current_commit)
            return previous_by_commit[history[0]] if history else None

    def recent_commit(self, current_commit: str) -> ShortHash:
        """Without a file filter the most recent commit is the starting ref itself."""
        return self.resolve(current_commit, short=True)

    def revision_at_head(self, filename: FullPath) -> FileRevision:
        return FileRevision(self.resolve("HEAD"), filename)

    def recent_revision_at_head(self, filename: FullPath, *, limit: int | None = None) -> FileRevision | None:
        """Walk from today's HEAD; cache the returned revisions, never HEAD."""
        history = self._walk_revisions("HEAD", filename, limit=limit)
        return history[0] if history else None

    def recent_revision(self, rev: FileRevision) -> FileRevision | None:
        """Most recent change to this file *at or before* rev (inclusive)."""
        return self._file_history_at(rev).recent

    def previous_revision(self, rev: FileRevision, *, limit: int | None = None) -> FileRevision | None:
        """Most recent change *before* rev. Limit cold reads to 2 for a single step."""
        return self._file_history_at(rev, limit=limit).previous

    def _file_history_at(self, rev: FileRevision, *, limit: int | None = None) -> FileHistory:
        try:
            return file_history[rev]
        except KeyError:
            history = self._walk_revisions(rev.commit_hash, rev.filename, limit=limit)
            if not history:
                info = FileHistory(None, None)
            else:
                recent = history[0]
                info = (
                    file_history[recent] if same_hash(rev.commit_hash, recent.commit_hash)
                    else FileHistory(recent, recent)
                )
            file_history[rev] = info
            return info

    def recent_commit_for_line_range(
        self,
        current_commit: ShortHash,
        file_path: FullPath,
        line_range: tuple[int, int],
        skip_current: bool = False
    ) -> ShortHash | None:
        commits = self._log_commits_for_line_range(
            current_commit,
            file_path,
            line_range
        )
        return next(
            (commit for commit in commits if not skip_current or commit != current_commit),
            None
        )

    def next_commit(self, current_commit: ShortHash, branch_hint: str | None = None) -> ShortHash | None:
        links = self.next_commits(current_commit, branch_hint)
        return links.get(current_commit) if links else None

    def next_commits(
        self, current_commit: ShortHash, branch_hint: str | None = None
    ) -> dict[ShortHash, ShortHash] | None:
        tip = self.get_branch_hint_for_commit(current_commit) if branch_hint is None else branch_hint
        history = self._walk_commits(tip or "HEAD", stop_at=current_commit)
        if not history or history[-1] != current_commit:
            return None
        return {older: newer for newer, older in pairwise(history)}

    def next_revision(self, rev: FileRevision, branch_hint: str | None = None) -> FileRevision | None:
        links = self.next_revisions(rev, branch_hint)
        return links.get(rev) if links else None

    def next_revisions(
        self, rev: FileRevision, branch_hint: str | None = None
    ) -> dict[FileRevision, FileRevision] | None:
        """Newer changes on the selected branch, not necessarily on HEAD."""
        branch = self.get_branch_hint_for_commit(rev.commit_hash) if branch_hint is None else branch_hint
        tip = self.resolve(branch or "HEAD", on_error="suppress_panel")
        if same_hash(rev.commit_hash, tip):
            return {}
        tip_path = self.check_path_at_newer_commit(rev, tip)
        history = self._walk_revisions(tip, tip_path, stop_at=rev.commit_hash)
        if history and same_hash(history[-1].commit_hash, rev.commit_hash):
            if history[-1].filename != rev.filename:
                return None
            history[-1] = rev  # preserve the caller's hash abbreviation
        elif self._commit_is_ancestor(rev.commit_hash, tip):
            # A snapshot need not itself have changed the file. It is a
            # navigation starting point, not a previous change to cache.
            history.append(rev)
        else:
            return None
        return {older: newer for newer, older in pairwise(history)}

    def get_branch_hint_for_commit(self, commit_hash: str) -> str:
        """Prefer the checked-out branch if it contains the commit, else the
        most recently committed local or remote branch that contains it.
        """
        try:
            return next(iter(
                self.git_throwing_silently(
                    "for-each-ref",
                    "--format=%(refname)",
                    "--contains",
                    commit_hash,
                    "--sort=-committerdate",
                    "--sort=-HEAD",
                    "refs/heads", "refs/remotes"
                ).strip().splitlines()
            ))
        except AbortedGitCall:
            raise
        except (GitSavvyError, StopIteration):
            if self.commit_is_ancestor_of_head(commit_hash):
                return ""
            else:
                raise ValueError(f"{commit_hash} seems orphaned")

    @cached(not_if={"current_commit": is_dynamic_ref})
    def _log_commits_for_line_range(
        self,
        current_commit: str,
        file_path: FullPath,
        line_range: tuple[int, int]
    ) -> list[ShortHash]:
        relative_path = self.to_short_path(file_path)
        start_line, end_line = line_range
        output = self.git(
            "log",
            "--format=%x1e%h",
            "-2",
            f"-L{start_line},{end_line}:{relative_path}",
            current_commit
        )
        return [
            line.strip()
            for record in output.split("\x1e")
            if record and (line := record.splitlines()[0])
        ]

    def _walk_commits(self, start: str, stop_at: str | None = None) -> list[ShortHash]:
        history = [
            e.remember_commit() for e in self._history_entries(start, None, stop_at, limit=HISTORY_PAGE_SIZE + 1)
        ]
        for newer, older in pairwise(history):
            previous_by_commit[newer] = older
        if history and stop_at is None and len(history) <= HISTORY_PAGE_SIZE:
            previous_by_commit[history[-1]] = None
        return history

    def _walk_revisions(
        self, start: str, filename: FullPath, *, limit: int | None = None, stop_at: str | None = None
    ) -> list[FileRevision]:
        if limit is None:
            limit = HISTORY_PAGE_SIZE + 1
        if limit < 2:
            raise ValueError("a revision walk needs room for its predecessor")
        page = FileHistoryPage(filename, self.to_full_path)
        for entry in self._history_entries(start, filename, stop_at, limit=limit):
            # Excluding stop_at's parents can hide intervening file changes.
            # Those neighbors belong to this range, not the shared history.
            page.append(entry, cache_previous=stop_at is None)
        if stop_at is None and len(page.revisions) < limit:
            page.mark_root()
        return page.revisions

    def _history_entries(
        self, start: str, filename: FullPath | None, stop_at: str | None, *, limit: int
    ) -> Iterator[FileHistoryEntry]:
        output = self.git(
            "log", "--topo-order", "--format=%x1e%h%x1f%ci%x1f%s", "-z",
            None if stop_at else f"-{limit}",
            start, f"^{stop_at}^@" if stop_at else None,
            *(("--follow", "--name-status", "--", filename) if filename else ())
        )
        return parse_file_history_log(output)


def same_hash(a: str, b: str) -> bool:
    """Compare Git object IDs that may use different abbreviation lengths."""
    return a.startswith(b) or b.startswith(a)


def parse_file_history_log(output: str) -> Iterator[FileHistoryEntry]:
    for record in output.split("\x1e"):
        if not record:
            continue

        header, _, name_status = record.partition("\0")
        try:
            short_hash, committer_date, subject = header.split("\x1f", 2)
        except ValueError:
            continue

        yield FileHistoryEntry(
            ShortHash(short_hash),
            date_from_committer_date(committer_date),
            subject,
            next(parse_name_status_z(name_status), None)
        )


def parse_name_status_z(output: str) -> Iterator[FileStatus]:
    fields = output.rstrip("\0").split("\0")
    idx = 0
    while idx < len(fields):
        mode = fields[idx].strip()
        idx += 1
        if not mode:
            continue

        if mode.startswith(("R", "C")):
            yield FileStatus(mode, ShortPath(fields[idx]), ShortPath(fields[idx + 1]))
            idx += 2
        else:
            yield FileStatus(mode, ShortPath(fields[idx]))
            idx += 1


def date_from_committer_date(committer_date: str) -> str:
    date, _, _ = committer_date.partition(" ")
    try:
        year, month, day = date.split("-")
        return "-".join((str(int(year)), str(int(month)), str(int(day))))
    except ValueError:
        return date
