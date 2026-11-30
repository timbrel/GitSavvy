"""Navigation for historical views.

Related views share an entry commit, a branch and read-ahead. Each view selects
its own walks: the previous entry in a topological log depends on its tip.
View settings hold the entry, branch, retrace edges and resume points, never a
reader or future. Pending opens own their reads until attached or abandoned.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import re
from threading import Lock
from typing import Callable, Dict, Generic, Iterator, NamedTuple, Optional, Tuple, TypeVar

import sublime

from .exceptions import AbortedGitCall, GitSavvyError
from .file_history import FileRevision
from .git_command import GitContext
from .git_future import AbortableFuture, run_as_abortable_future
from ._history_pages import HistoryCursor, HistoryPages
from .runtime import enqueue_on_ui, ensure_on_ui
from .types import FullPath, ShortHash


BRANCH_ANCHOR = "git_savvy.history.branch_anchor"
_BRANCH = "git_savvy.history.branch_hint"
_COMMITS = "git_savvy.next_commits"
_REVISIONS = "git_savvy.next_revisions"
_FILE = "git_savvy.file_path"
_SCOPE = "git_savvy.history.file_scope"
_WALKS = "git_savvy.history.walks"
_by_view: dict[sublime.ViewId, ViewHistory] = {}
_opening: set[PendingOpen] = set()
_lock = Lock()
T = TypeVar("T")
ForwardWalk = Tuple[Dict[FileRevision, FileRevision], Optional[str]]


def history_for(view: sublime.View) -> ViewHistory:
    if not view.is_valid():
        raise AbortedGitCall("History view closed", show_panel=False)
    key = view.id()
    if history := _by_view.get(key):
        return history

    settings = view.settings()
    investigation = Investigation(
        settings.get("git_savvy.repo_path"), settings.get(BRANCH_ANCHOR) or _shown_commit(view), settings.get(_BRANCH)
    )
    cursor = HistoryCursor(investigation.pages)
    if checkpoint := settings.get(_WALKS):
        cursor.restore(checkpoint)
    restored = ViewHistory(view, investigation, cursor, HistoryTrail.restore(settings))
    history = _by_view.setdefault(key, restored)
    if history is not restored:
        cursor.close()
    if not view.is_valid():
        close_navigation(view)
        raise AbortedGitCall("History view closed", show_panel=False)
    if history is restored and investigation.anchor:
        ensure_on_ui(history.save_entry)
    return history


def inherit_navigation(
    origin: sublime.View | None, to: sublime.View, entry: str | None = None, *, branch: str | None = None
) -> None:
    """Open at entry, inheriting a historical origin unless an explicit branch overrides it."""
    source = _historical_origin(origin, to.settings().get("git_savvy.repo_path"))
    if source and source.view != to and (branch is None or source.branch_name == branch):
        source.derive(to, entry)
    elif entry is not None:
        if branch is not None:
            anchor_on_branch(to, branch, entry)
        else:
            history_for(to).enter_at(entry)


def anchor_on_branch(view: sublime.View, branch: str, entry: str) -> None:
    history = history_for(view)
    if history.branch_name != branch:
        # Choosing a branch starts a new investigation in just this view. Keep
        # a first worktree read when the view has not entered history yet.
        investigation = history.investigation
        if investigation.anchor is not None or investigation.branch is not None:
            reset_navigation(view)
            view.settings().set(BRANCH_ANCHOR, entry)
            history = history_for(view)
        history.investigation.branch = branch
    history.enter_at(entry)
    history.save_entry()


def close_navigation(view: sublime.View) -> None:
    if history := _by_view.pop(view.id(), None):
        history.close()


def reset_navigation(view: sublime.View) -> None:
    close_navigation(view)
    settings = view.settings()
    for key in (BRANCH_ANCHOR, _BRANCH, _COMMITS, _REVISIONS, _SCOPE, _WALKS):
        settings.erase(key)


def shutdown_navigation() -> None:
    for pending in list(_opening):
        pending.close()
    for history in list(_by_view.values()):
        close_navigation(history.view)


class NextRevision(NamedTuple):
    revision: FileRevision | None
    error_message: str | None = None


class ViewHistory:
    def __init__(
        self, view: sublime.View, investigation: Investigation, cursor: HistoryCursor, trail: HistoryTrail
    ) -> None:
        self.view = view
        self.investigation = investigation
        self.cursor = cursor
        self.trail = trail
        self._forward: tuple[FileRevision, AbortableFuture[ForwardWalk]] | None = None

    def previous_commit(self, commit: ShortHash) -> ShortHash | None:
        if older := self.trail.previous_commit(commit):
            return older
        older = self.cursor.previous_commit(GitContext.for_view(self.view), commit)
        if older:
            self.trail.remember_commits(commit, {older: commit})
        ensure_on_ui(self.save)
        return older

    def next_commit(self, commit: ShortHash) -> tuple[ShortHash | None, str | None]:
        if newer := self.trail.next_commit(commit):
            return newer, None
        cmd = GitContext.for_view(self.view)
        commit = cmd.to_short_hash(commit)
        edges, error = self._on_branch(cmd, commit, lambda branch: cmd.next_commits(commit, branch_hint=branch))
        if edges:
            self.trail.remember_commits(commit, edges)
            ensure_on_ui(self.save)
        return edges.get(commit), error

    def recent_revision(self, path: FullPath) -> FileRevision | None:
        rev = self.cursor.recent_revision(GitContext.for_view(self.view), path)
        ensure_on_ui(self.save)
        return rev

    def previous_revision(self, rev: FileRevision, *, worktree_path: FullPath | None = None) -> FileRevision | None:
        path = worktree_path or self.view.settings().get(_FILE) or rev.filename
        if older := self.trail.previous_revision(path, rev):
            return older
        older = self.cursor.previous_revision(GitContext.for_view(self.view), rev)
        if older:
            self.trail.remember_revisions(path, rev, {older: rev})
        ensure_on_ui(self.save)
        return older

    def next_revision(self, rev: FileRevision) -> NextRevision:
        path = self.view.settings().get(_FILE) or rev.filename
        if newer := self.trail.next_revision(path, rev):
            return NextRevision(newer)
        edges, error = self._next_revisions(GitContext.for_view(self.view), rev)
        return self._record_next(path, rev, edges, error)

    def request_next_revision(self, rev: FileRevision, done: Callable[[NextRevision], None] | None = None) -> None:
        """Preload a step, or deliver it on the UI thread if this request still owns it."""
        path = self.view.settings().get(_FILE) or rev.filename
        if newer := self.trail.next_revision(path, rev):
            if done:
                done(NextRevision(newer))
            return
        pending = self._forward
        if not pending or pending[0] != rev:
            self.cancel_forward()
            cmd = GitContext.for_view(self.view)
            pending = self._forward = rev, run_as_abortable_future(self._next_revisions, cmd, rev)
        if done:
            def finish() -> None:
                if self._forward is pending and _by_view.get(self.view.id()) is self:
                    self._forward = None
                    done(self._record_next(path, rev, *pending[1].result()))
            pending[1].add_done_callback(lambda _: enqueue_on_ui(finish))

    def cancel_forward(self) -> None:
        pending, self._forward = self._forward, None
        if pending:
            pending[1].abort()

    @property
    def branch_name(self) -> str | None:
        return self.investigation.branch

    def enter_at(self, commit: str) -> None:
        with _lock:
            if self.investigation.anchor is not None:
                return
            self.investigation.anchor = commit
        ensure_on_ui(self.investigation.save_entry)

    def warm_branch(self) -> None:
        if self.branch_name is None and self.investigation.anchor:
            self.investigation.lookup(GitContext.for_view(self.view))

    def branch_for(self, commit: str) -> str:
        self.enter_at(commit)
        if self.branch_name is not None:
            return self.branch_name
        return self.investigation.resolve_branch(GitContext.for_view(self.view))

    def other_branch_tip(self) -> str | None:
        """Name the branch if stepping into the worktree would leave this history."""
        branch = self.branch_name
        if branch and branch != "HEAD":
            cmd = GitContext.for_view(self.view)
            if cmd.resolve(branch) != cmd.resolve("HEAD"):
                return friendly_branch_hint(branch)
        return None

    def derive(self, view: sublime.View, entry: str | None) -> None:
        _attach(view, self.investigation, self.trail, self.cursor, _shown_commit(self.view), entry)

    def close(self) -> None:
        self.cancel_forward()
        self.cursor.close()
        self.investigation.cancel_if_unused()

    def save(self) -> None:
        if _by_view.get(self.view.id()) is self:
            settings = self.view.settings()
            self.trail.save(settings)
            _store(settings, _WALKS, self.cursor.checkpoint())

    def save_entry(self) -> None:
        if _by_view.get(self.view.id()) is self:
            settings = self.view.settings()
            if self.investigation.anchor is not None:
                settings.set(BRANCH_ANCHOR, self.investigation.anchor)
            else:
                settings.erase(BRANCH_ANCHOR)
            if self.branch_name is not None:
                settings.set(_BRANCH, self.branch_name)
            else:
                settings.erase(_BRANCH)

    def _next_revisions(self, cmd: GitContext, rev: FileRevision) -> ForwardWalk:
        def read(branch: str) -> dict[FileRevision, FileRevision] | None:
            tip = cmd.resolve(branch or "HEAD", on_error="suppress_panel")
            edges = self.cursor.forward_edges(rev, tip)
            return edges if edges is not None else cmd.next_revisions_at_tip(rev, tip)

        return self._on_branch(cmd, rev.commit_hash, read)

    def _record_next(
        self, path: FullPath, rev: FileRevision, edges: dict[FileRevision, FileRevision], error: str | None
    ) -> NextRevision:
        if edges:
            self.trail.remember_revisions(path, rev, edges)
            ensure_on_ui(self.save)
        return NextRevision(edges.get(rev), error)

    def _on_branch(
        self, cmd: GitContext, commit: str, fetch: Callable[[str], dict[T, T] | None]
    ) -> tuple[dict[T, T], str | None]:
        self.enter_at(commit)
        try:
            branch = self.investigation.resolve_branch(cmd)
        except ValueError:
            return {}, "Can't find a newer commit; it looks orphaned."
        try:
            edges = fetch(branch)
        except GitSavvyError as e:
            if branch and branch_hint_is_gone(branch, e):
                return {}, correlated_branch_is_gone_msg(branch)
            raise
        if edges is None:
            return {}, commit_is_not_on_branch_msg(commit, branch)
        return edges, None


class ViewPreparation(Generic[T]):
    """Run preparation on a worker and keep the opening route until the result is attached or discarded."""

    def __init__(
        self, window: sublime.Window, origin: sublime.View | None,
        prepare: Callable[[GitContext, PendingOpen], T]
    ) -> None:
        self.context = GitContext(window, origin)
        self._pending = PendingOpen(self.context)
        try:
            self.future = run_as_abortable_future(prepare, self.context, self._pending)
        except BaseException:
            self._pending.close()
            raise

    @contextmanager
    def result(self) -> Iterator[T]:
        with closing(self._pending):
            if self._pending.closed:
                raise AbortedGitCall("Preparation already closed", show_panel=False)
            yield self.future.result()

    def attach(self, view: sublime.View, *, reused: bool = False) -> bool:
        return self._pending.attach(view, reused=reused)

    def abort(self) -> None:
        self._pending.close()
        self.future.abort()


class PendingOpen:
    """A snapshot of the opening route, independent of subsequent activity in the origin."""

    def __init__(self, cmd: GitContext) -> None:
        self.cmd = cmd
        origin = _historical_origin(cmd.view, cmd.repo_path)
        self.inherited = origin is not None
        self.position = _shown_commit(origin.view) if origin else None
        self.investigation = origin.investigation if origin else Investigation(cmd.repo_path, None, None)
        self.cursor = origin.cursor.fork() if origin else HistoryCursor(self.investigation.pages)
        self.trail = origin.trail.copy() if origin else HistoryTrail()
        _opening.add(self)

    @property
    def closed(self) -> bool:
        return self.cursor.closed

    def recent_revision(self, path: FullPath) -> FileRevision | None:
        return self.cursor.recent_revision(self.cmd, path)

    def previous_revision(self, path: FullPath, rev: FileRevision) -> FileRevision | None:
        if older := self.trail.previous_revision(path, rev):
            return older
        older = self.cursor.previous_revision(self.cmd, rev)
        if older:
            self.trail.remember_revisions(path, rev, {older: rev})
        return older

    def attach(self, view: sublime.View, *, reused: bool = False) -> bool:
        if self.closed:
            raise AbortedGitCall("Opening already closed", show_panel=False)
        if (reused and not self.inherited) or self.cmd.repo_path != view.settings().get("git_savvy.repo_path"):
            return False
        entry = _shown_commit(view)
        if self.investigation.anchor is None:
            self.investigation.anchor = entry
        _attach(view, self.investigation, self.trail, self.cursor, self.position, entry)
        return True

    def close(self) -> None:
        if self in _opening:
            _opening.remove(self)
            self.cursor.close()
            self.investigation.cancel_if_unused()


class Investigation:
    def __init__(self, repo: str | None, anchor: str | None, branch: str | None) -> None:
        self.repo = repo
        self.anchor = anchor
        self.branch = branch
        self.pages = HistoryPages()
        self._lookup: AbortableFuture[str] | None = None

    def resolve_branch(self, cmd: GitContext) -> str:
        if self.branch is None:
            self.branch = self.lookup(cmd).result()
        return self.branch

    def lookup(self, cmd: GitContext) -> AbortableFuture[str]:
        with _lock:
            if self._lookup:
                return self._lookup
            assert self.anchor is not None
            lookup = self._lookup = run_as_abortable_future(cmd.get_branch_hint_for_commit, self.anchor)

        def finish() -> None:
            with _lock:
                if self._lookup is not lookup:
                    return
                self._lookup = None
                if lookup.exception():
                    return
                self.branch = lookup.result()
            self.save_entry()

        lookup.add_done_callback(lambda _: enqueue_on_ui(finish))
        return lookup

    def save_entry(self) -> None:
        for history in list(_by_view.values()):
            if history.investigation is self:
                history.save_entry()

    def cancel_if_unused(self) -> None:
        if self._lookup:
            if any(history.investigation is self for history in list(_by_view.values())):
                return
            if not any(pending.investigation is self for pending in list(_opening)):
                self._lookup.abort()


class HistoryTrail:
    def __init__(self) -> None:
        self._commits: dict[ShortHash, ShortHash] = {}
        self._files: dict[FullPath, dict[FileRevision, FileRevision]] = {}

    @classmethod
    def restore(cls, settings: sublime.Settings) -> HistoryTrail:
        trail = cls()
        trail._commits = settings.get(_COMMITS, {})
        scope: FullPath | None = settings.get(_SCOPE, settings.get(_FILE))
        if scope and (edges := settings.get(_REVISIONS)):
            trail._files[scope] = {FileRevision(*a): FileRevision(*b) for a, b in edges}
        return trail

    def save(self, settings: sublime.Settings) -> None:
        path = settings.get(_FILE)
        with _lock:
            commits = self._commits.copy()
            revisions = [[list(a), list(b)] for a, b in self._files.get(path, {}).items()]
        _store(settings, _COMMITS, commits)
        _store(settings, _REVISIONS, revisions)
        _store(settings, _SCOPE, path if revisions else None)

    def copy(self) -> HistoryTrail:
        child = HistoryTrail()
        with _lock:
            child._commits = self._commits.copy()
            child._files = {path: edges.copy() for path, edges in self._files.items()}
        return child

    def at_entry(self, path: FullPath | None, entry: str | None, position: str | None) -> HistoryTrail:
        """Inherit known steps only on a connected route; file edges also need the same file scope."""
        child = HistoryTrail()
        same = entry is not None and entry == position
        with _lock:
            if same or entry in self._commits or entry in self._commits.values():
                child._commits = self._commits.copy()
            if path and (edges := self._files.get(path)) and (same or any(
                entry in (a.commit_hash, b.commit_hash) for a, b in edges.items()
            )):
                child._files[path] = edges.copy()
        return child

    def next_commit(self, commit: ShortHash) -> ShortHash | None:
        return self._commits.get(commit)

    def previous_commit(self, commit: ShortHash) -> ShortHash | None:
        with _lock:
            return _previous(self._commits, commit)

    def remember_commits(self, start: ShortHash, edges: dict[ShortHash, ShortHash]) -> None:
        with _lock:
            _extend_from(self._commits, start, edges)

    def next_revision(self, path: FullPath, rev: FileRevision) -> FileRevision | None:
        return self._files.get(path, {}).get(rev)

    def previous_revision(self, path: FullPath, rev: FileRevision) -> FileRevision | None:
        with _lock:
            return _previous(self._files.get(path, {}), rev)

    def remember_revisions(self, path: FullPath, start: FileRevision, edges: dict[FileRevision, FileRevision]) -> None:
        with _lock:
            _extend_from(self._files.setdefault(path, {}), start, edges)


def _attach(
    view: sublime.View, investigation: Investigation, trail: HistoryTrail, cursor: HistoryCursor,
    position: str | None, entry: str | None
) -> None:
    child = trail.at_entry(view.settings().get(_FILE), entry or _shown_commit(view), position)
    previous = _by_view.get(view.id())
    history = _by_view[view.id()] = ViewHistory(view, investigation, cursor.fork(), child)
    if previous:
        previous.close()
    history.save_entry()
    history.save()


def _historical_origin(view: sublime.View | None, repo: str | None) -> ViewHistory | None:
    if view and view.is_valid() and repo and view.settings().get("git_savvy.repo_path") == repo:
        if _shown_commit(view) or view.settings().get(BRANCH_ANCHOR) or view.settings().has(_BRANCH):
            history = history_for(view)
            if history.investigation.repo == repo:
                return history
    return None


def _shown_commit(view: sublime.View) -> str | None:
    settings = view.settings()
    diff_target = settings.get("git_savvy.diff_view.target_commit")
    return (settings.get("git_savvy.show_commit_view.commit")
            or settings.get("git_savvy.show_file_at_commit_view.commit")
            or settings.get("git_savvy.inline_diff_view.target_commit")
            or settings.get("git_savvy.commit_hash")
            or (diff_target if diff_target and re.fullmatch(r"[0-9a-f]{4,64}", diff_target) else None))


def _previous(edges: dict[T, T], value: T) -> T | None:
    return next((older for older, newer in edges.items() if newer == value), None)


def _extend_from(trail: dict[T, T], start: T, edges: dict[T, T]) -> None:
    if start not in trail and start not in trail.values():
        trail.clear()
    trail.update(edges)


def _store(settings: sublime.Settings, key: str, value) -> None:
    if value:
        settings.set(key, value)
    else:
        settings.erase(key)


def friendly_branch_hint(branch_hint: str) -> str:
    if not branch_hint:
        return "HEAD"
    for prefix in ("refs/heads/", "refs/remotes/"):
        if branch_hint.startswith(prefix):
            return branch_hint[len(prefix):]
    return branch_hint


def branch_hint_is_gone(branch_hint: str, error: GitSavvyError) -> bool:
    return (
        f"ambiguous argument '{branch_hint}" in error.stderr
        or ("Needed a single revision" in error.stderr and branch_hint in (error.cmd or ()))
    )


def correlated_branch_is_gone_msg(branch_hint: str) -> str:
    return f"The correlated branch {friendly_branch_hint(branch_hint)} is gone."


def commit_is_not_on_branch_msg(commit_hash: str, branch_hint: str) -> str:
    return f"Commit {commit_hash} is no longer on {friendly_branch_hint(branch_hint)}."
