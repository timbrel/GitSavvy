from __future__ import annotations

from tempfile import TemporaryDirectory
from unittest import TestCase

from GitSavvy.core.git_command import GitCommand
from GitSavvy.core.review_remotes import prepare_review_remote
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

    def fetched(self) -> list[str]:
        return self.git("for-each-ref", "--format=%(refname:short)", "refs/remotes").splitlines()
