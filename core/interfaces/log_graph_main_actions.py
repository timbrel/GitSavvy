from __future__ import annotations

from functools import partial
import os
from itertools import chain
from typing import Callable, Dict, List, Optional, Sequence

import sublime


from . import util as interface_util
from ..fns import filter_, take, unique
from ..utils import destructive
from GitSavvy.core.base_commands import GsWindowCommand
from ..git_command import GitCommand
from ..git_mixins.branches import Branch
from ..git_mixins.worktrees import WorktreeLocation, WorktreeTarget
from ..runtime import on_new_thread
from ..text_helper import line_from_pt
from ..types import FullHash, FullPath, ShortHash
from ..commands.worktrees import remove_worktree
from ..ui__quick_panel import ActionType, SEPARATOR, show_actions_panel, show_quick_panel
from . import multi_selector
from ..commands import ref_undo
from .log_graph_walk import Char, dot_from_line, follow_dots
from .log_graph_helper import (
    LineInfo,
    ListItems,
    describe_graph_line,
    describe_head,
    format_revision_list,
    headline_cursorline,
)


__all__ = (
    "gs_log_graph_delete_decoration",
    "gs_log_graph_action"
)

FOLLOW_DECORATION_LIMIT = 100


class gs_log_graph_delete_decoration(GsWindowCommand):
    def run(self) -> None:
        view = self.window.active_view()
        if view is None or not is_log_graph_view(view):
            return

        branches = {b.canonical_name: b for b in self.get_branches()}
        info = describe_line_at_cursor(view, branches)
        if not info:
            return

        actions = self.delete_actions(view, info)
        if len(actions) == 1:
            actions[0][1]()
        elif actions:
            show_actions_panel(self.window, actions)
        elif remote_refs := undeletable_refs(info):
            flash_cannot_delete_remote_ref(view, remote_refs)
        else:
            self.window.status_message("No branch or tag on this commit.")

    def delete_actions(
        self, view: sublime.View, info: LineInfo
    ) -> Sequence[ActionType]:
        worktrees = self.current_state().get("worktree_locations", [])
        return (
            branch_delete_actions(self, view, info, worktrees)
            + worktree_delete_actions(self, view, info, worktrees)
        ) + [
            (
                "Delete tag '{}'".format(tag_name),
                partial(self.delete_tag, tag_name, view.id())
            )
            for tag_name in info.get("tags", [])
        ]

    def delete_branch(self, branch_name: str, undo_owner: ref_undo.UndoOwner) -> None:
        self.window.run_command("gs_delete_branch", {
            "branch": branch_name,
            "undo_owner": undo_owner
        })

    def delete_tag(
        self,
        tag_name: str,
        undo_owner: sublime.ViewId
    ) -> None:
        delete_tag_from_graph(self, self.window, tag_name, undo_owner)


class gs_log_graph_action(GsWindowCommand):
    selected_index = 0

    def run(self) -> None:
        view = self.window.active_view()
        if not view:
            return

        branches = {b.canonical_name: b for b in self.get_branches()}
        infos = list(filter_(
            describe_graph_line(line, branches)
            for line in unique(
                view.substr(line)
                for s in multi_selector.get_selection(view)
                for line in view.lines(s)
            )
        ))
        if not infos:
            return

        actions = (
            self.actions_for_single_line(view, infos[0], branches)
            if len(infos) == 1
            else self.actions_for_multiple_lines(view, infos)
        )
        if not actions:
            return

        def on_action_selection(index: int) -> None:
            self.selected_index = index
            description, action = actions[index]
            action()

        selected_index = self.selected_index
        if 0 <= selected_index < len(actions) - 1:
            selected_action = actions[selected_index]
            if selected_action == SEPARATOR:
                selected_index += 1

        show_quick_panel(
            self.window,
            [a[0] for a in actions],
            on_action_selection,
            selected_index=selected_index,
        )

    def _get_file_path(self, view: sublime.View) -> FullPath | None:
        settings = view.settings()
        apply_filters = settings.get("git_savvy.log_graph_view.apply_filters")
        paths = (
            settings.get("git_savvy.log_graph_view.paths", [])
            if apply_filters
            else []
        )  # type: List[str]
        if len(paths) == 1:
            return self.to_full_path(paths[0])

        return None

    def actions_for_multiple_lines(
        self, view: sublime.View, infos: List[LineInfo]
    ) -> Sequence[ActionType]:
        file_path = self._get_file_path(view)
        actions: List[ActionType] = []

        if len(infos) == 2:

            base_commit = display_name(infos[1])
            target_commit = display_name(infos[0])

            actions += [
                (
                    "Diff {}{}..{}".format(
                        "file " if file_path else "", base_commit, target_commit
                    ),
                    partial(self.diff_file, file_path, infos[1]["commit"], infos[0]["commit"]) if file_path else
                    partial(self.diff_commit, base_commit, target_commit)
                ),
                (
                    "Diff {}{}...{}".format(
                        "file " if file_path else "", base_commit, target_commit
                    ),
                    partial(self.sym_diff_two_commits, base_commit, target_commit, file_path)
                ),
                (
                    "Compare {}'{}' and '{}'".format(
                        "file between " if file_path else "", base_commit, target_commit
                    ),
                    partial(self.compare_commits, base_commit, target_commit, file_path)
                ),
                (
                    "Show file history from {}..{}".format(base_commit, target_commit)
                    if file_path
                    else "Show graph for {}..{}".format(base_commit, target_commit),
                    partial(self.graph_two_revisions, base_commit, target_commit, file_path)
                ),
                (
                    "Show file history from {}..{}".format(target_commit, base_commit)
                    if file_path
                    else "Show graph for {}..{}".format(target_commit, base_commit),
                    partial(self.graph_two_revisions, target_commit, base_commit, file_path)
                ),
            ]

        if not self.in_bisect():
            target_commit = display_name(infos[0])
            base_commits = [
                display_name(info)
                for info in infos[1:]
            ]
            actions += [
                (
                    f"Bisect (bad: {target_commit}, good: {format_revision_list (base_commits)})",
                    partial(self.start_bisecting, bad=target_commit, good=base_commits)
                )
            ]

        pickable = list(reversed([
            info["commit"]
            for info in infos
            if "HEAD" not in info
        ]))
        if pickable:
            actions += [
                (
                    "Cherry-pick {}".format(format_revision_list(pickable)),
                    partial(self.cherry_pick, *pickable)
                )
            ]

        revertable = list(reversed([info["commit"] for info in infos]))
        actions += [
            (
                "Revert {}".format(format_revision_list(revertable)),
                partial(self.revert_commit, *revertable)
            )
        ]

        return actions

    def sym_diff_two_commits(self, base_commit: str, target_commit: str, file_path: Optional[str] = None) -> None:
        self.window.run_command("gs_diff", {
            "in_cached_mode": False,
            "file_path": file_path,
            "base_commit": "{}...{}".format(base_commit, target_commit),
            "disable_stage": True
        })

    def graph_two_revisions(self, base_commit: str, target_commit: str, file_path: Optional[str] = None) -> None:
        branches = ["{}..{}".format(base_commit, target_commit)]
        self.window.run_command("gs_graph", {
            'all': False,
            'file_path': file_path,
            'branches': branches,
            'follow': base_commit
        })

    def actions_for_single_line(
        self, view: sublime.View, info: LineInfo, branches: Dict[str, Branch]
    ) -> Sequence[ActionType]:
        head_info = describe_head(view, branches)
        commit_hash = info["commit"]
        good_commit_name = (
            info["tags"][0]
            if info.get("tags")
            else commit_hash
        )
        file_path = self._get_file_path(view)
        file_path_is_file = os.path.isfile(file_path) if file_path else False

        on_checked_out_branch = "HEAD" in info and info["HEAD"] in info.get("local_branches", [])
        head_is_on_a_branch = head_info and head_info["HEAD"] != head_info["commit"]
        cursor_is_not_on_head = head_info and head_info["commit"] != info["commit"]
        in_bisect = self.in_bisect()
        worktrees = self.current_state().get("worktree_locations", [])
        checked_out_branches = {wt.branch_name for wt in worktrees}

        def get_list(info: LineInfo, key: ListItems) -> List[str]:
            return info.get(key, [])

        get_lists_from_info: Callable[[ListItems], List[str]] = partial(get_list, info)
        get_lists_from_head: Callable[[ListItems], List[str]] = (
            partial(get_list, head_info)
            if head_info
            else lambda x: []
        )

        actions: List[ActionType] = []
        if in_bisect:
            actions += [
                ("Good", partial(self.bisect_step, "good")),
                ("Bad", partial(self.bisect_step, "bad")),
                ("Skip", partial(self.bisect_step, "skip")),
                ("Stop", partial(self.bisect_step, "stop")),
                SEPARATOR,
            ]
        elif on_checked_out_branch:
            current_branch = info["HEAD"]
            b = branches[current_branch]
            if b.upstream:
                actions += [
                    ("Fetch", partial(self.fetch, current_branch)),
                    ("Pull", self.pull),
                ]
            actions += [
                ("Push", partial(self.push, current_branch)),
                ("Rebase on...", partial(self.rebase_on)),
                ("Merge into...", partial(self.merge_into, current_branch)),
                SEPARATOR,
            ]

        if not in_bisect:
            actions += [
                ("Checkout '{}'".format(branch_name), partial(self.checkout, branch_name))
                for branch_name in info.get("local_branches", [])
                if info.get("HEAD") != branch_name and branch_name not in checked_out_branches
            ]

        detached_count = sum(
            1 for wt in worktrees
            if wt.detached_commit and wt.detached_commit.startswith(commit_hash)
        )
        actions += [
            (
                "Open {} in a new window".format(
                    "detached worktree" if wt.is_detached and detached_count == 1 else name
                ),
                partial(self.open_worktree_in_new_window, wt.path)
            )
            for wt, name in worktree_targets(info, worktrees)
        ]

        if "HEAD" not in info or info["HEAD"] != commit_hash:
            actions += [
                (
                    "Checkout '{}' detached".format(good_commit_name),
                    partial(self.checkout, good_commit_name)
                ),
            ]

        actions += [
            (
                "Checkout '{}' in a new worktree".format(good_commit_name),
                partial(self.create_worktree, commit_hash)
            ),
        ]

        if not in_bisect:
            for branch_name in info.get("local_branches", []):
                if branch_name == info.get("HEAD"):
                    continue

                b = branches[branch_name]
                if b.upstream and b.upstream.status != "gone":
                    if "behind" in b.upstream.status and "ahead" not in b.upstream.status:
                        actions += [
                            (
                                "Move '{}' to '{}'".format(branch_name, b.upstream.canonical_name),
                                partial(
                                    self.move_branch, branch_name, b.upstream.canonical_name,
                                    previous_tip=b.commit_hash
                                )
                            ),
                        ]
                    else:
                        actions += [
                            (
                                "Update '{}' from '{}' (ff-only)".format(branch_name, b.upstream.canonical_name),
                                partial(self.update_from_tracking, b.upstream.remote, b.upstream.branch, b.name)
                            ),
                        ]

                    actions += [
                        (
                            "Push '{}' to '{}'".format(branch_name, b.upstream.canonical_name),
                            partial(self.push, branch_name)
                        ),
                    ]
                else:
                    actions += [
                        (
                            "Push '{}'".format(branch_name),
                            partial(self.push, branch_name)
                        ),
                    ]

        if file_path and file_path_is_file:
            actions += [
                ("Show file at commit", partial(self.show_file_at_commit, commit_hash, file_path)),
                ("Blame file at commit", partial(self.blame_file_atcommit, commit_hash, file_path)),
                (
                    "Checkout file at commit",
                    partial(self.checkout_file_at_commit, commit_hash, file_path)
                )
            ]

        if not in_bisect:
            actions += [
                (
                    "Create branch at '{}'".format(good_commit_name),
                    partial(self.create_branch, commit_hash)
                ),
            ]

        actions += [
            (
                "Create tag at '{}'".format(commit_hash),
                partial(self.create_tag, commit_hash)
            )
        ]

        actions += [
            (
                "Delete tag '{}'".format(tag_name),
                partial(self.delete_tag, tag_name, view.id())
            )
            for tag_name in info.get("tags", [])
        ]

        if not in_bisect:
            if head_info and head_is_on_a_branch and cursor_is_not_on_head:
                good_move_target = next(
                    chain(
                        get_lists_from_info("local_branches"),
                        get_lists_from_info("branches")
                    ),
                    good_commit_name
                )
                actions += [
                    (
                        "Move '{}' to '{}'".format(head_info["HEAD"], good_move_target),
                        partial(self.checkout_b, head_info["HEAD"], good_commit_name)
                    ),
                ]

            if not head_info or cursor_is_not_on_head:
                good_head_name = (
                    "'{}'".format(head_info["HEAD"])  # type: ignore
                    if head_is_on_a_branch
                    else "HEAD"
                )
                good_reset_target = next(
                    chain(
                        get_lists_from_info("local_branches"),
                        get_lists_from_info("branches"),
                    ),
                    good_commit_name
                )
                actions += [
                    (
                        "Reset {} to '{}'".format(good_head_name, good_reset_target),
                        partial(self.reset_to, good_reset_target)
                    )
                ]

            if head_info and not head_is_on_a_branch and cursor_is_not_on_head:
                good_move_target = next(
                    (
                        "'{}'".format(name)
                        for name in chain(
                            get_lists_from_head("local_branches"),
                            get_lists_from_head("branches"),
                            get_lists_from_head("tags"),
                        )
                    ),
                    "HEAD"
                )
                actions += [
                    (
                        "Move '{}' to {}".format(branch_name, good_move_target),
                        partial(self.checkout_b, branch_name)
                    )
                    for branch_name in info.get("local_branches", [])
                ]

            worktree_branches = {wt.branch_name for wt, _ in worktree_targets(info, worktrees)}
            for branch_name in info.get("local_branches", []):
                if branch_name not in worktree_branches:
                    actions.append((
                        f"Delete branch '{branch_name}'",
                        partial(self.delete_branch, branch_name, view.id())
                    ))
                actions.append((
                    f"Rename branch '{branch_name}'",
                    partial(self.rename_branch, branch_name)
                ))
            actions += worktree_delete_actions(self, view, info, worktrees)

            if "HEAD" not in info:
                actions += [
                    ("Cherry-pick commit", partial(self.cherry_pick, commit_hash)),
                ]

            actions += [
                ("Revert commit", partial(self.revert_commit, commit_hash)),
            ]

            if cursor_is_not_on_head:
                good_head_name_for_bisect = next(
                    (
                        "{}".format(name)
                        for name in chain(
                            get_lists_from_head("tags"),
                            get_lists_from_head("local_branches"),
                            get_lists_from_head("branches"),
                        )
                    ),
                    "HEAD"
                )
                good_other_name_for_bisect = next(
                    (
                        "{}".format(name)
                        for name in chain(
                            get_lists_from_info("tags"),
                            get_lists_from_info("local_branches"),
                            get_lists_from_info("branches"),
                        )
                    ),
                    good_commit_name
                )
                head_line, cursor_line = headline_cursorline(view)
                if cursor_line > head_line:
                    actions += [
                        (
                            f"Start bisecting (good: {good_other_name_for_bisect}, bad: {good_head_name_for_bisect})",
                            partial(self.start_bisecting, good=[commit_hash], bad="HEAD")
                        ),
                    ]
                elif cursor_line < head_line:
                    actions += [
                        (
                            f"Start bisecting (good: {good_head_name_for_bisect}, bad: {good_other_name_for_bisect})",
                            partial(self.start_bisecting, bad=commit_hash, good=["HEAD"])
                        ),
                    ]

        if not head_info or cursor_is_not_on_head:
            good_head_name = (
                "'{}'".format(head_info["HEAD"])  # type: ignore[index]
                if head_is_on_a_branch
                else "HEAD"
            )
            good_target_name = next(
                chain(
                    get_lists_from_info("local_branches"),
                    get_lists_from_info("branches"),
                ),
                good_commit_name
            )
            actions += [
                (
                    "Compare '{}' with {}".format(good_target_name, good_head_name),
                    partial(
                        self.compare_commits,
                        head_info["HEAD"] if head_is_on_a_branch else "HEAD",  # type: ignore[index]
                        good_target_name,
                        file_path=file_path,
                    )
                )
            ]
        else:
            interesting_candidates = branches.keys() & {"main", "master", "dev"}
            target_hints = sorted(interesting_candidates, key=lambda branch: -branches[branch].committerdate)
            actions += [
                (
                    "Compare {}against ...".format("file " if file_path else ""),
                    partial(
                        self.compare_against,
                        info["HEAD"] if on_checked_out_branch else commit_hash,
                        file_path=file_path,
                        target_hints=target_hints
                    )
                ),
            ]

        if file_path and file_path_is_file:
            actions += [
                (
                    "Diff file against workdir",
                    partial(self.diff_file, file_path, commit_hash)
                ),
            ]
        elif "HEAD" in info:
            actions += [
                ("Diff against workdir", self.diff),
            ]
        else:
            actions += [
                (
                    "Diff '{}' against workdir".format(good_commit_name),
                    partial(self.diff_commit, commit_hash)
                ),
                (
                    "Diff '{}' against HEAD".format(good_commit_name),
                    partial(self.diff_commit, commit_hash, target_commit="HEAD")
                ),
            ]

        if decorated := next_decorated_commit_down(view, branches):
            next_decoration, next_hash = decorated
            good_diff_name = "HEAD" if "HEAD" in info else display_name(info)
            file_prefix = "file " if file_path else ""
            actions += [
                (
                    "Diff {}{}..{}".format(file_prefix, next_decoration, good_diff_name),
                    partial(self.diff_file, file_path, next_hash, commit_hash) if file_path else
                    partial(self.diff_commit, next_decoration, target_commit=commit_hash)
                )
            ]
            if "HEAD" in info:
                actions += [
                    (
                        "Diff {}{} against workdir".format(file_prefix, next_decoration),
                        partial(self.diff_file, file_path, next_hash) if file_path else
                        partial(self.diff_commit, next_decoration)
                    )
                ]

        if in_bisect:
            if "HEAD" not in info:
                actions += [
                    SEPARATOR,
                    (
                        f"Mark {good_commit_name} as good",
                        partial(self.bisect_step, "good", commit_hash)
                    ),
                    (
                        f"Mark {good_commit_name} as bad",
                        partial(self.bisect_step, "bad", commit_hash)
                    ),
                    (
                        f"Mark {good_commit_name} as to skip",
                        partial(self.bisect_step, "skip", commit_hash)
                    ),
                ]

        return actions

    def start_bisecting(self, bad: str, good: list[str]) -> None:
        self.window.run_command("gs_bisect_start", {"bad": bad, "good": good})

    def bisect_step(self, action: str, commit_hash: str | None = None) -> None:
        if action == "good":
            self.window.run_command("gs_bisect_good", {"commit": commit_hash})
        elif action == "bad":
            self.window.run_command("gs_bisect_bad", {"commit": commit_hash})
        elif action == "skip":
            self.window.run_command("gs_bisect_skip", {"commit": commit_hash})
        elif action == "stop":
            self.window.run_command("gs_bisect_reset", {"commit": "HEAD"})

    def pull(self) -> None:  # type: ignore[override]
        self.window.run_command("gs_pull")

    def push(self, current_branch):  # type: ignore[override]
        self.window.run_command("gs_push", {"local_branch_name": current_branch})

    def fetch(self, current_branch):  # type: ignore[override]
        remote = self.get_remote_for_branch(current_branch)
        self.window.run_command("gs_fetch", {"remote": remote} if remote else None)

    def rebase_on(self) -> None:
        self.window.run_command("gs_rebase_on_branch")

    def merge_into(self, source: str) -> None:
        self.window.run_command("gs_merge_current_branch_into", {"source": source})

    def update_from_tracking(self, remote: str, remote_name: str, local_name: str) -> None:
        self.window.run_command("gs_fetch", {
            "remote": remote,
            "refspec": "{}:{}".format(remote_name, local_name)
        })

    def checkout(self, commit_hash):
        self.window.run_command("gs_checkout_branch", {"branch": commit_hash})

    def checkout_b(self, branch_name, start_point=None):
        self.window.run_command("gs_checkout_new_branch", {
            "branch_name": branch_name,
            "start_point": start_point,
            "force": True,
        })

    def move_branch(
        self, branch_name: str, target: str, previous_tip: FullHash | None = None
    ) -> None:
        self.window.run_command("gs_move_branch", {
            "branch": branch_name,
            "target": target,
            "previous_tip": previous_tip
        })

    def rename_branch(self, branch_name: str) -> None:
        self.window.run_command("gs_rename_branch", {"branch": branch_name})

    def delete_branch(self, branch_name: str, undo_owner: sublime.ViewId) -> None:
        self.window.run_command("gs_delete_branch", {
            "branch": branch_name,
            "undo_owner": undo_owner
        })

    def show_commit(self, commit_hash):
        self.window.run_command("gs_show_commit", {"commit_hash": commit_hash})

    def create_worktree(self, commit_hash: str) -> None:
        self.window.run_command("gs_checkout_in_worktree", {"start_point": commit_hash})

    def create_branch(self, commit_hash):
        self.window.run_command("gs_create_branch", {"start_point": commit_hash})

    def create_tag(self, commit_hash):
        self.window.run_command("gs_create_tag", {"target_commit": commit_hash})

    def delete_tag(
        self,
        tag_name: str,
        undo_owner: sublime.ViewId
    ) -> None:
        delete_tag_from_graph(self, self.window, tag_name, undo_owner)

    def reset_to(self, commitish):
        self.window.run_command("gs_reset", {"commit_hash": commitish})

    def cherry_pick(self, *commit_hash):
        try:
            self.git("cherry-pick", *commit_hash)
        finally:
            interface_util.refresh_gitsavvy_interfaces(self.window, refresh_sidebar=True)

    def revert_commit(self, *commit_hash):
        self.window.run_command("gs_revert_commit", {"commit_hash": commit_hash})

    def compare_commits(self, base_commit, target_commit, file_path=None):
        self.window.run_command("gs_compare_commit", {
            "base_commit": base_commit,
            "target_commit": target_commit,
            "file_path": file_path
        })

    def compare_against(self, base_commit, file_path=None, target_hints=None):
        nearest_tag = self.git("describe", "--abbrev=0").strip()
        if nearest_tag:
            if target_hints is None:
                target_hints = []
            target_hints += [nearest_tag]
        self.window.run_command("gs_compare_against", {
            "base_commit": base_commit,
            "file_path": file_path,
            "target_hints": target_hints
        })

    def copy_sha(self, commit_hash):
        sublime.set_clipboard(self.resolve(commit_hash))

    def diff(self):
        self.window.run_command("gs_diff", {"in_cached_mode": False})

    def diff_file(self, file_path: FullPath, base: ShortHash, target: ShortHash | None = None) -> None:
        base_path = self.check_path_from_head(file_path, base)
        target_path = self.check_path_from_head(file_path, target) if target else file_path
        if base_path != target_path:
            self.window.status_message("Not implemented across rename boundaries.")
            return
        self.diff_commit(base, target, file_path=base_path)

    def diff_commit(self, base_commit: str, target_commit: str | None = None, *, file_path: FullPath | None = None):

        self.window.run_command("gs_diff", {
            "in_cached_mode": False,
            "file_path": file_path,
            "base_commit": base_commit,
            "target_commit": target_commit,
            "disable_stage": True
        })

    def show_file_at_commit(self, commit_hash, file_path):
        self.window.run_command("gs_show_file_at_commit", {
            "commit_hash": commit_hash,
            "filepath": file_path
        })

    def blame_file_atcommit(self, commit_hash, file_path):
        self.window.run_command("gs_blame", {
            "commit_hash": commit_hash,
            "file_path": file_path
        })

    def checkout_file_at_commit(self, commit_hash: ShortHash, file_path: FullPath):
        file_path = (
            self.check_path_from_head(file_path, commit_hash)
            if self.project_settings.get("log_follow_rename") else
            file_path
        )
        self.checkout_ref(commit_hash, fpath=file_path)
        interface_util.refresh_gitsavvy_interfaces(self.window)


def branch_delete_actions(
    cmd: gs_log_graph_action | gs_log_graph_delete_decoration,
    view: sublime.View,
    info: LineInfo,
    worktrees: list[WorktreeLocation]
) -> list[ActionType]:
    targets = worktree_targets(info, worktrees)
    worktree_branches = {wt.branch_name for wt, _ in targets}
    return [
        (
            f"Delete branch '{branch_name}'",
            partial(cmd.delete_branch, branch_name, view.id())
        )
        for branch_name in info.get("local_branches", [])
        if branch_name not in worktree_branches
    ]


def worktree_delete_actions(
    cmd: gs_log_graph_action | gs_log_graph_delete_decoration,
    view: sublime.View,
    info: LineInfo,
    worktrees: list[WorktreeLocation]
) -> list[ActionType]:
    return [
        (
            f"Delete worktree at {name}",
            partial(
                delete_worktree_from_graph, cmd, view,
                WorktreeTarget(
                    wt.path, wt.branch_name or wt.detached_commit or info["commit"], wt.is_detached
                )
            )
        )
        for wt, name in worktree_targets(info, worktrees)
    ]


def worktree_targets(
    info: LineInfo, worktrees: list[WorktreeLocation]
) -> list[tuple[WorktreeLocation, str]]:
    detached = [
        wt for wt in worktrees
        if wt.detached_commit and wt.detached_commit.startswith(info["commit"])
    ]
    prefix = os.path.commonprefix([wt.path for wt in detached]) if len(detached) > 1 else ""
    return [
        (
            wt,
            wt.branch_name or (
                wt.path[len(prefix):].lstrip("/\\") or os.path.basename(wt.path)
                if len(detached) > 1 else info["commit"]
            )
        )
        for wt in worktrees
        if not wt.is_current and (
            wt.branch_name in info.get("local_branches", [])
            or wt in detached
        )
    ]


@destructive(description="delete a worktree")
@on_new_thread
def delete_worktree_from_graph(
    cmd: gs_log_graph_action | gs_log_graph_delete_decoration,
    view: sublime.View,
    target: WorktreeTarget,
    force: bool = False
) -> None:
    remove_worktree(cmd, view, target, force)


def delete_tag_from_graph(
    cmd: GitCommand,
    window: sublime.Window,
    tag_name: str,
    undo_owner: sublime.ViewId
) -> None:
    with ref_undo.record_tag_recreate_action(
        cmd,
        tag_name,
        undo_owner=undo_owner
    ):
        cmd.git("tag", "-d", tag_name)
    window.status_message("Deleted tag '{}'.".format(tag_name))
    interface_util.refresh_gitsavvy_interfaces(window)


def is_log_graph_view(view: sublime.View) -> bool:
    return bool(view.settings().get("git_savvy.log_graph_view"))


def describe_line_at_cursor(
    view: sublime.View, branches: Dict[str, Branch]
) -> Optional[LineInfo]:
    try:
        line = line_from_pt(view, view.sel()[0].b)
    except IndexError:
        return None

    return describe_graph_line(line.text, branches)


def undeletable_refs(info: LineInfo) -> List[str]:
    local_branches = set(info.get("local_branches", []))
    return list(unique(
        ref for ref in info.get("branches", [])
        if ref not in local_branches
    ))


def flash_cannot_delete_remote_ref(view: sublime.View, refs: List[str]) -> None:
    window = view.window()
    if not window:
        return

    if len(refs) == 1:
        window.status_message("Cannot delete remote ref '{}'".format(refs[0]))
    else:
        window.status_message("Cannot delete remote refs {}".format(
            " and ".join("'{}'".format(ref) for ref in refs)
        ))


def display_name(info: LineInfo) -> str:
    if info.get("local_branches"):
        return info["local_branches"][0]
    branches = info.get("branches", [])
    if len(branches) == 1:
        return branches[0]
    elif len(branches) == 0 and info.get("tags"):
        return info["tags"][0]
    else:
        return info["commit"]


def next_decorated_commit_down(view: sublime.View, branches: Dict[str, Branch]) -> tuple[str, ShortHash] | None:
    try:
        line = line_from_pt(view, view.sel()[0].b)
    except IndexError:
        return None

    dot = dot_from_line(view, line)
    return next_diff_target_down(view, dot, branches) if dot else None


def next_diff_target_down(
    view: sublime.View,
    dot: Char,
    branches: Dict[str, Branch],
    limit: int = FOLLOW_DECORATION_LIMIT
) -> tuple[str, ShortHash] | None:
    for dot in take(limit, follow_dots(dot, forward=True)):
        line = line_from_pt(view, dot.pt)
        if info := describe_graph_line(line.text, branches):
            if target := diff_target_from_line_info(info):
                return target, info["commit"]
    return None


def diff_target_from_line_info(info: LineInfo) -> str | None:
    return next(
        chain(
            info.get("tags", []),
            info.get("local_branches", []),
            info.get("branches", []),
        ),
        None,
    )
