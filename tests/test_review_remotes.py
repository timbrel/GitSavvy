from __future__ import annotations

from tempfile import TemporaryDirectory
from unittest import TestCase

from GitSavvy.core import review_remotes
from GitSavvy.core.git_command import GitCommand, GitSavvyError
from GitSavvy.core.review_remotes import deleting_local_branches, prepare_review_remote
from GitSavvy.tests.mockito import unstub, when


class TestReviewRemotes(TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(unstub)
        self.cmd = GitCommand()
        when(self.cmd).get_repo_path().thenReturn(directory.name)
        self.git = self.cmd.git
        self.git("init", "--initial-branch=main")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "--allow-empty", "-m", "initial")
        self.git("branch", "feature/one")
        self.git("branch", "two")

    def test_fetch_only_adds_reviewed_branches(self) -> None:
        prepare_review_remote(self.cmd, "fork", ".", "feature/one", new_remote=True)
        self.git("fetch", "fork")
        self.assertEqual(self.fetched(), ["fork/feature/one"])

        for _ in range(2):
            prepare_review_remote(self.cmd, "fork", ".", "two", new_remote=False)
        self.git("fetch", "fork")
        self.assertEqual(self.fetched(), ["fork/feature/one", "fork/two"])
        self.assertEqual(self.git("config", "--get-all", "remote.fork.fetch").splitlines(), [
            "+refs/heads/feature/one:refs/remotes/fork/feature/one",
            "+refs/heads/two:refs/remotes/fork/two"
        ])

    def test_existing_remote_is_not_adopted(self) -> None:
        self.git("remote", "add", "--no-tags", "fork", ".")
        before = self.git("config", "--local", "--list")
        prepare_review_remote(self.cmd, "fork", ".", "two", new_remote=False)
        self.assertEqual(self.git("config", "--local", "--list"), before)

    def test_dashboard_delete_without_review_remotes_skips_the_config_read(self) -> None:
        self.git("remote", "add", "origin", ".")
        self.cmd.get_remotes()  # Branch dashboard refresh.
        when(review_remotes).read_review_settings(...).thenRaise(
            AssertionError("unexpected config read")
        )
        self.delete("two")
        self.assertEqual(self.git("branch", "--list", "two"), "")

    def test_release_review_only_after_its_last_local_branch_is_deleted(self) -> None:
        self.cmd.get_remotes()  # Before Review PR creates the contributor remote.
        self.review("feature/one", new_remote=True)
        self.review("two", new_remote=False)
        self.git("branch", "--track", "another", "fork/feature/one")
        self.git("branch", "-m", "review/two", "renamed")

        self.delete("review/feature/one")
        self.assertEqual(self.fetched(), ["fork/feature/one", "fork/two"])
        self.delete("another")
        self.git("fetch", "fork")
        self.assertEqual(self.fetched(), ["fork/two"])
        self.delete("renamed")
        self.assertEqual(self.git("remote"), "")
        self.assertEqual(self.fetched(), [])

    def test_partial_deletion_keeps_the_review_that_failed(self) -> None:
        self.review("feature/one", new_remote=True)
        self.review("two", new_remote=False)
        self.git("checkout", "review/two")
        with self.assertRaises(GitSavvyError):
            self.delete("review/feature/one", "review/two")
        self.assertEqual(self.fetched(), ["fork/two"])

    def test_keep_remote_used_for_pushing(self) -> None:
        self.review("two", new_remote=True)
        self.git("config", "branch.feature/one.pushRemote", "fork")
        self.delete("review/two")
        self.assertEqual(self.git("remote").strip(), "fork")
        self.assertEqual(self.fetched(), [])
        self.delete("feature/one")
        self.assertEqual(self.git("remote"), "")

    def test_delete_leaves_an_unmanaged_remote_alone(self) -> None:
        self.git("remote", "add", "--no-tags", "-t", "two", "fork", ".")
        self.review("two", new_remote=False)
        self.delete("review/two")
        self.assertEqual(self.fetched(), ["fork/two"])

    def review(self, branch: str, *, new_remote: bool) -> None:
        prepare_review_remote(self.cmd, "fork", ".", branch, new_remote=new_remote)
        self.git("fetch", "fork", branch)
        self.git("branch", "--track", "review/" + branch, "fork/" + branch)

    def delete(self, *branches: str) -> None:
        with deleting_local_branches(self.cmd, branches):
            self.cmd.git_throwing_silently("branch", "-d", *branches)

    def fetched(self) -> list[str]:
        return self.git("for-each-ref", "--format=%(refname:short)", "refs/remotes").splitlines()
