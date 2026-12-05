from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import re

from GitSavvy.core.exceptions import GitSavvyError
from GitSavvy.core.git_command import GitCommand
from GitSavvy.core.git_mixins.remotes import ConfigEntry
from GitSavvy.core.utils import eat_but_log_errors


# Only remotes created by Review PR belong to this lifecycle.
REVIEW_MARKER = "gitsavvyreview"


def prepare_review_remote(
    cmd: GitCommand, remote: str, url: str, branch: str, *, new_remote: bool
) -> None:
    if new_remote:
        cmd.git("remote", "add", "--no-tags", "-t", branch, "--", remote, url)
        cmd.git("config", f"remote.{remote}.push", "+refs/heads/*:refs/heads/*")
        cmd.git("config", f"remote.{remote}.followRemoteHEAD", "never")
        cmd.git("config", f"remote.{remote}.{REVIEW_MARKER}", "true")
        # Review PR looked up the remotes before adding this one.
        cmd.get_remote_info()
    else:
        config = cmd.read_config_entries()
        if ConfigEntry(f"remote.{remote}.{REVIEW_MARKER}", "true") not in config:
            return
        if ConfigEntry(f"remote.{remote}.fetch", review_refspec(remote, branch)) not in config:
            cmd.git("remote", "set-branches", "--add", "--", remote, branch)


@contextmanager
def deleting_local_branches(cmd: GitCommand, branches: Sequence[str]) -> Iterator[None]:
    remote_info = cmd.current_state().get("remote_info")
    if remote_info is not None and not any(
        ConfigEntry(REVIEW_MARKER, "true") in remote.config for remote in remote_info.remotes
    ):
        yield
        return

    # `git branch -d` removes branch.<name>.remote and .merge with the branch.
    candidates = review_targets(read_review_settings(cmd), branches)
    try:
        yield
    finally:
        # A multi-branch delete may succeed for only some of the branches.
        if candidates:
            with eat_but_log_errors(GitSavvyError):
                prune_unused_reviews(cmd, candidates)


def prune_unused_reviews(cmd: GitCommand, candidates: dict[str, set[str]]) -> None:
    settings = read_review_settings(cmd)
    remaining = review_targets(settings)
    for remote, refs in candidates.items():
        if settings.get(f"remote.{remote}.{REVIEW_MARKER}") != ["true"]:
            continue
        if remote not in remaining:
            cmd.git("remote", "remove", "--", remote)
            continue

        for ref in refs - remaining[remote]:
            if ref.startswith("refs/heads/"):
                branch = ref[len("refs/heads/"):]
                spec = review_refspec(remote, branch)
                fetch = f"remote.{remote}.fetch"
                if spec in settings.get(fetch, []):
                    if cmd.git_version >= (2, 30, 0):
                        cmd.git("config", "--fixed-value", "--unset-all", fetch, spec)
                    else:
                        cmd.git("config", "--unset-all", fetch, f"^{re.escape(spec)}$")
                    cmd.git("update-ref", "--no-deref", "-d", f"refs/remotes/{remote}/{branch}")


def review_targets(
    settings: dict[str, list[str]], branches: Sequence[str] | None = None
) -> dict[str, set[str]]:
    """Map managed remotes in use to the upstream refs we need from them."""
    targets: dict[str, set[str]] = {}
    for key, values in settings.items():
        refs: list[str] = []
        if key.startswith("branch."):
            branch, option = key[len("branch."):].rsplit(".", 1)
            if branches is not None and branch not in branches:
                continue
            if option == "remote":
                refs = settings.get(f"branch.{branch}.merge", [])
            elif option != "pushremote":
                continue
        elif branches is not None or key not in (
            "remote.pushdefault", "gitsavvy.pushdefault", "gitsavvy.ghremote"
        ):
            continue

        for remote in values:
            if settings.get(f"remote.{remote}.{REVIEW_MARKER}") == ["true"]:
                targets.setdefault(remote, set()).update(refs)
    return targets


def read_review_settings(cmd: GitCommand) -> dict[str, list[str]]:
    pattern = (r"^(branch\..*\.(remote|merge|pushremote)|"
               rf"remote\..*\.(fetch|{REVIEW_MARKER})|remote\.pushdefault|"
               r"gitsavvy\.(pushdefault|ghremote))$")
    try:
        out = cmd.git_throwing_silently("config", "--null", "--get-regexp", pattern)
    except GitSavvyError:
        # No matches (or unreadable config): leave remotes alone.
        return {}
    settings: dict[str, list[str]] = defaultdict(list)
    for entry in out.split("\0"):
        if entry:
            key, _, value = entry.partition("\n")
            settings[key].append(value)
    return settings


def review_refspec(remote: str, branch: str) -> str:
    return f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"
