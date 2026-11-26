"""The investigation shared by historical views, not their displayed positions."""
from __future__ import annotations

from copy import copy
import re
from threading import Lock
from typing import Callable, NamedTuple, TYPE_CHECKING, TypeVar

import sublime

from .exceptions import AbortedGitCall, GitSavvyError
from .file_history import FileRevision
from .git_future import AbortableFuture, run_as_abortable_future
from .history_pages import HistoryPages
from .runtime import enqueue_on_ui, ensure_on_ui
from .types import FullPath, ShortHash

if TYPE_CHECKING:
    from .git_command import GitCommand


BRANCH_ANCHOR = "git_savvy.history.branch_anchor"
_BRANCH = "git_savvy.history.branch_hint"
_COMMITS = "git_savvy.next_commits"
_REVISIONS = "git_savvy.next_revisions"
_FILE = "git_savvy.file_path"
_SCOPE = "git_savvy.history.file_scope"
_lock = Lock()
_by_view: dict[sublime.ViewId, HistoryNavigation] = {}
T = TypeVar("T")


def navigation_for(view: sublime.View) -> HistoryNavigation:
    if not view.is_valid():
        raise AbortedGitCall("History view closed", show_panel=False)
    view_id = view.id()
    if nav := _by_view.get(view_id):
        return nav
    # Restoring settings may need the UI thread. Never hold the data lock
    # across a Sublime API call (the UI may itself be navigating).
    restored = HistoryNavigation(view)
    nav = _by_view.setdefault(view_id, restored)
    if not view.is_valid():
        close_navigation(view)
        raise AbortedGitCall("History view closed", show_panel=False)
    if nav is restored and nav.anchor is not None:
        ensure_on_ui(nav._save_anchor)
    return nav


def inherit_navigation(origin: sublime.View | None, to: sublime.View, entry: str | None = None) -> None:
    """Join the origin's investigation, or keep the destination's own entry point."""
    source = _source_navigation(origin)
    if origin and source and source.repo == to.settings().get("git_savvy.repo_path"):
        if origin != to:
            source._adopt(source._members[origin], _shown_commit(origin), to, entry or _shown_commit(to))
            source.pages.inherit(origin, to)
    elif entry is not None:
        navigation_for(to).enter_at(entry)


class PendingNavigation:
    """Retain the origin's investigation and route while its destination is being prepared."""

    def __init__(self, origin: sublime.View | None) -> None:
        self._source = source = _source_navigation(origin)
        self.trail: HistoryTrail | None = None
        self._position: str | None = None
        if source and origin:
            self.trail = source._members[origin].copy_for_open()
            self._position = _shown_commit(origin)
            source._pending += 1

    def attach(self, view: sublime.View) -> bool:
        source = self._source
        if source and self.trail and source.repo == view.settings().get("git_savvy.repo_path"):
            source._adopt(self.trail, self._position, view, _shown_commit(view))
            return True
        return False

    def close(self) -> None:
        if source := self._source:
            self._source = None
            source._pending -= 1
            source._close_if_unused()


def source_trail(view: sublime.View | None) -> HistoryTrail | None:
    nav = _source_navigation(view)
    return nav._members[view] if nav and view else None


def _source_navigation(origin: sublime.View | None) -> HistoryNavigation | None:
    if not origin or not origin.is_valid() or not origin.settings().get("git_savvy.repo_path"):
        return None
    if _entry_commit(origin) or origin.settings().has(_BRANCH):
        nav = navigation_for(origin)
        if nav.repo == origin.settings().get("git_savvy.repo_path"):
            return nav
    return None


def anchor_on_branch(view: sublime.View, branch: str, entry: str) -> None:
    """An explicit branch choice on a reused view must not redirect its siblings."""
    nav = navigation_for(view)
    if nav.branch == branch:
        nav.enter_at(entry)
        return
    if nav._pending or len(nav._members) > 1 or nav.branch is not None or nav.anchor is not None:
        reset_navigation(view)
        view.settings().set(BRANCH_ANCHOR, entry)
        nav = navigation_for(view)
    nav.enter_at(entry)
    nav._set_branch(branch)


def close_navigation(view: sublime.View) -> None:
    if nav := _by_view.pop(view.id(), None):
        del nav._members[view]
        nav.pages.release(view)
        nav._close_if_unused()


def reset_navigation(view: sublime.View) -> None:
    """Forget an external selection when its panel is repurposed, leaving children intact."""
    close_navigation(view)
    settings = view.settings()
    for key in (BRANCH_ANCHOR, _BRANCH, _COMMITS, _REVISIONS, _SCOPE):
        settings.erase(key)


def shutdown_navigation() -> None:
    for nav in set(_by_view.values()):
        for view in list(nav._members):
            close_navigation(view)


def _entry_commit(view: sublime.View) -> str | None:
    settings = view.settings()
    return settings.get(BRANCH_ANCHOR) or _shown_commit(view)


def _shown_commit(view: sublime.View) -> str | None:
    settings = view.settings()
    diff_target = settings.get("git_savvy.diff_view.target_commit")
    return (settings.get("git_savvy.show_commit_view.commit")
            or settings.get("git_savvy.show_file_at_commit_view.commit")
            or settings.get("git_savvy.inline_diff_view.target_commit")
            or settings.get("git_savvy.commit_hash")
            or (diff_target if diff_target and re.fullmatch(r"[0-9a-f]{4,64}", diff_target) else None))


class HistoryNavigation:
    def __init__(self, view: sublime.View) -> None:
        self.pages: HistoryPages = HistoryPages()
        self._pending = 0
        self._members = {view: HistoryTrail(view)}
        settings = view.settings()
        self.repo: str | None = settings.get("git_savvy.repo_path")
        self.anchor = _entry_commit(view)
        self.branch: str | None = settings.get(_BRANCH)
        self._lookup: AbortableFuture[str] | None = None

    def _adopt(self, trail: HistoryTrail, position: str | None, to: sublime.View, entry: str | None) -> None:
        if _by_view.get(to.id()) is not self:
            close_navigation(to)
        child = self._members[to] = trail.derive(to, entry, position)
        _by_view[to.id()] = self
        self._save_anchor()
        self._save_branch()
        child.save()

    def _close_if_unused(self) -> None:
        if not self._members and not self._pending:
            if self._lookup:
                self._lookup.abort()
            self.pages.close()

    def enter_at(self, commit: str) -> None:
        with _lock:
            if self.anchor is not None:
                return
            self.anchor = commit
        ensure_on_ui(self._save_anchor)

    def _save_anchor(self) -> None:
        for view in self._members:
            if view.settings().get(BRANCH_ANCHOR) != self.anchor:
                view.settings().set(BRANCH_ANCHOR, self.anchor)

    def warm_branch(self, choose: Callable[[str], str]) -> None:
        with _lock:
            if self.branch is not None or self._lookup or self.anchor is None:
                return
            lookup = self._lookup = run_as_abortable_future(choose, self.anchor)

        def finish() -> None:
            with _lock:
                if self._lookup is not lookup:
                    return
                self._lookup = None
            if not lookup.exception() and self.branch is None:
                self._set_branch(lookup.result())

        lookup.add_done_callback(lambda _: enqueue_on_ui(finish))

    def branch_for(self, commit: str, choose: Callable[[str], str]) -> str:
        self.enter_at(commit)
        with _lock:
            if self.branch is not None:
                return self.branch
            lookup = self._lookup
            assert self.anchor
            anchor = self.anchor
        branch = lookup.result() if lookup else choose(anchor)
        self._set_branch(branch)
        return branch

    def _set_branch(self, branch: str) -> None:
        self.branch = branch
        ensure_on_ui(self._save_branch)

    def _save_branch(self) -> None:
        for view in self._members:
            if self.branch is None:
                view.settings().erase(_BRANCH)
            else:
                view.settings().set(_BRANCH, self.branch)


def trail_for(view: sublime.View) -> HistoryTrail:
    if trail := navigation_for(view)._members.get(view):
        return trail
    raise AbortedGitCall("History view closed", show_panel=False)


class HistoryTrail:
    """Retrace one view's walk. Two walks can meet at a merge and then diverge."""

    def __init__(self, view: sublime.View) -> None:
        self.view = view
        settings = view.settings()
        self.repo: str | None = settings.get("git_savvy.repo_path")
        self._commits: dict[ShortHash, ShortHash] = settings.get(_COMMITS, {})
        scope: FullPath | None = settings.get(_SCOPE, settings.get(_FILE))
        self._files: dict[FullPath, dict[FileRevision, FileRevision]] = {}
        if scope and (edges := settings.get(_REVISIONS)):
            self._files[scope] = {FileRevision(*older): FileRevision(*newer) for older, newer in edges}

    def copy_for_open(self) -> HistoryTrail:
        with _lock:
            trail = copy(self)
            trail._commits = self._commits.copy()
            trail._files = {path: edges.copy() for path, edges in self._files.items()}
            return trail

    def derive(self, view: sublime.View, entry: str | None, position: str | None) -> HistoryTrail:
        child = HistoryTrail(view)
        same_position = entry is not None and entry == position
        scope = view.settings().get(_FILE)
        with _lock:
            child._commits = self._commits.copy() if (
                same_position or entry in self._commits or entry in self._commits.values()
            ) else {}
            child._files.clear()
            edges = self._files.get(scope, {})
            if edges and (same_position or any(
                entry in (a.commit_hash, b.commit_hash) for a, b in edges.items()
            )):
                child._files[scope] = edges.copy()
        return child

    def next_commit(self, commit: ShortHash) -> ShortHash | None:
        return self._commits.get(commit)

    def previous_commit(self, commit: ShortHash) -> ShortHash | None:
        with _lock:
            return _previous(self._commits, commit)

    def remember_commits(self, start: ShortHash, edges: dict[ShortHash, ShortHash]) -> None:
        with _lock:
            _extend_from(self._commits, start, edges)
        ensure_on_ui(self.save)

    def next_revision(self, path: FullPath, rev: FileRevision) -> FileRevision | None:
        return self._files.get(path, {}).get(rev)

    def previous_revision(self, path: FullPath, rev: FileRevision) -> FileRevision | None:
        with _lock:
            return _previous(self._files.get(path, {}), rev)

    def remember_revisions(self, path: FullPath, start: FileRevision, edges: dict[FileRevision, FileRevision]) -> None:
        with _lock:
            _extend_from(self._files.setdefault(path, {}), start, edges)
        ensure_on_ui(self.save)

    def save(self) -> None:
        view = self.view
        nav = _by_view.get(view.id())
        if nav is None or nav._members.get(view) is not self:
            return  # A deferred write from before close or re-anchoring.
        settings = view.settings()
        if self._commits:
            settings.set(_COMMITS, self._commits.copy())
        else:
            settings.erase(_COMMITS)
        path = settings.get(_FILE)
        if edges := self._files.get(path, {}).copy():
            settings.set(_SCOPE, path)
            settings.set(_REVISIONS, [[list(a), list(b)] for a, b in edges.items()])
        else:
            settings.erase(_SCOPE)
            settings.erase(_REVISIONS)


def _extend_from(trail: dict[T, T], start: T, edges: dict[T, T]) -> None:
    # A log/line jump within the same view can also start an unrelated route.
    if start not in trail and start not in trail.values():
        trail.clear()
    trail.update(edges)


def _previous(edges: dict[T, T], rev: T) -> T | None:
    return next((older for older, newer in edges.items() if newer == rev), None)


class NextRevision(NamedTuple):
    revision: FileRevision | None
    error_message: str | None = None


def previous_revision_for_view(
    cmd: GitCommand, view: sublime.View, rev: FileRevision, *, worktree_path: FullPath | None = None
) -> FileRevision | None:
    trail = trail_for(view)
    path = worktree_path or view.settings().get(_FILE)
    if previous := trail.previous_revision(path, rev):
        return previous
    previous = cmd.previous_revision(rev)
    if previous:
        trail.remember_revisions(path, rev, {previous: rev})
    return previous


def get_next_revision(cmd: GitCommand, view: sublime.View, rev: FileRevision) -> NextRevision:
    trail = trail_for(view)
    path = view.settings().get(_FILE)
    if following := trail.next_revision(path, rev):
        return NextRevision(following)
    edges, error = fetch_next_on_branch(
        cmd, navigation_for(view), rev.commit_hash, lambda branch: cmd.next_revisions(rev, branch)
    )
    if edges:
        trail.remember_revisions(path, rev, edges)
    return NextRevision(edges.get(rev), error)


def get_next_commit(
    cmd: GitCommand,
    view: sublime.View,
    commit_hash: ShortHash
) -> tuple[ShortHash | None, str | None]:
    trail = trail_for(view)
    if next_commit := trail.next_commit(commit_hash):
        return next_commit, None
    commit_hash = cmd.to_short_hash(commit_hash)
    edges, error = fetch_next_on_branch(
        cmd, navigation_for(view), commit_hash, lambda branch: cmd.next_commits(commit_hash, branch_hint=branch)
    )
    if edges:
        trail.remember_commits(commit_hash, edges)
    return edges.get(commit_hash), error


def get_previous_commit(cmd: GitCommand, view: sublime.View, commit_hash: ShortHash) -> ShortHash | None:
    trail = trail_for(view)
    if older := trail.previous_commit(commit_hash):
        return older
    if older := cmd.previous_commit(commit_hash):
        trail.remember_commits(commit_hash, {older: commit_hash})
    return older


def fetch_next_on_branch(
    cmd: GitCommand, nav: HistoryNavigation, commit_hash: str, fetch: Callable[[str], dict[T, T] | None]
) -> tuple[dict[T, T], str | None]:
    try:
        branch_hint = nav.branch_for(commit_hash, cmd.get_branch_hint_for_commit)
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


def at_other_branch_tip(cmd: GitCommand, view: sublime.View) -> str | None:
    """If next would leave the selected history, name the tip where we stopped."""
    hint = navigation_for(view).branch
    if hint and hint != "HEAD" and cmd.resolve(hint) != cmd.resolve("HEAD"):
        return friendly_branch_hint(hint)
    return None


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
