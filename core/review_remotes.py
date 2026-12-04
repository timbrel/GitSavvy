from __future__ import annotations

from GitSavvy.core.git_command import GitCommand
from GitSavvy.core.git_mixins.remotes import ConfigEntry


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
    else:
        config = cmd.read_config_entries()
        if ConfigEntry(f"remote.{remote}.{REVIEW_MARKER}", "true") not in config:
            return
        if ConfigEntry(f"remote.{remote}.fetch", review_refspec(remote, branch)) not in config:
            cmd.git("remote", "set-branches", "--add", "--", remote, branch)


def review_refspec(remote: str, branch: str) -> str:
    return f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"
