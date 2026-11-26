from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile

from unittesting import DeferrableTestCase
from GitSavvy.tests.mockito import unstub, when, verify
from GitSavvy.tests.parameterized import parameterized as p

from GitSavvy.core.file_history import commit_info_cache, CommitHistoryInfo, FileRevision, FileHistoryEntry, FileStatus
from GitSavvy.core.git_mixins.history import HistoryMixin, parse_file_history_log, parse_name_status_z


RS = "\x1e"
US = "\x1f"
NUL = "\0"


examples = [
    ("from commit to working dir", "abc", None, ["abc", None]),
    ("from commit to commit", "abc", "def", ["abc", "def"]),
    ("from commit to commit", "abc", "HEAD", ["abc", "HEAD"]),
    ("from working dir to commit", None, "def", ["-R", "def"]),
    ("from working dir to HEAD", None, "HEAD", ["-R", "HEAD"]),
]


class TestResolveReflogRefs(DeferrableTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(unstub)
        self.repo_path = directory.name
        self.git_dir = os.path.join(self.repo_path, ".git")
        self.command = HistoryMixin()
        when(self.command).get_repo_path().thenReturn(self.repo_path)
        when(self.command).git(...).thenRaise(AssertionError("Unexpected Git query"))

    def test_returns_full_hashes_keyed_by_original_selectors(self) -> None:
        self.write_reflog("HEAD", ["a" * 40, "b" * 40])
        self.write_reflog("refs/heads/topic/nested", ["c" * 40, "d" * 40])
        self.assertEqual(self.command.resolve_reflog_refs([
            "HEAD@{1}", "topic/nested@{0}", "refs/heads/topic/nested@{1}",
            "HEAD@{0}", "HEAD@{1}", "missing@{0}", "HEAD@{2}",
        ]), {
            "HEAD@{0}": "b" * 40,
            "HEAD@{1}": "a" * 40,
            "topic/nested@{0}": "d" * 40,
            "refs/heads/topic/nested@{1}": "c" * 40,
        })
        verify(self.command, times=0).git(...)

    def test_empty_and_missing_reflogs_are_omitted(self) -> None:
        self.write_reflog("HEAD", [])
        self.assertEqual(self.command.resolve_reflog_refs(["HEAD@{0}", "missing@{0}"]), {})

    def test_unreadable_reflog_does_not_hide_valid_selectors(self) -> None:
        os.makedirs(os.path.join(self.git_dir, "logs", "HEAD"))
        self.write_reflog("refs/heads/main", ["a" * 40])
        self.assertEqual(self.command.resolve_reflog_refs(["HEAD@{0}", "main@{0}"]), {
            "main@{0}": "a" * 40,
        })

    def test_reflog_changes_are_not_cached(self) -> None:
        self.write_reflog("HEAD", ["a" * 40])
        self.assertEqual(self.command.resolve_reflog_refs(["HEAD@{0}"]), {"HEAD@{0}": "a" * 40})
        self.write_reflog("HEAD", ["a" * 40, "b" * 40])
        self.assertEqual(self.command.resolve_reflog_refs(["HEAD@{0}"]), {"HEAD@{0}": "b" * 40})

    @p.expand([
        ([],),
        (["main", "HEAD", "HEAD@{-1}", "HEAD@{yesterday}", "main@{0}suffix"],),
    ])
    def test_no_numeric_selectors_needs_no_repository_lookup(self, refs) -> None:
        self.assertEqual(self.command.resolve_reflog_refs(refs), {})
        verify(self.command, times=0).get_repo_path()
        verify(self.command, times=0).git(...)

    def write_reflog(self, ref: str, hashes: list[str]) -> None:
        path = os.path.join(self.git_dir, "logs", ref)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            for commit in hashes:
                f.write(f"{'0' * 40} {commit} Tester <test@example.com> 1700000000 +0000\tcommit: test\n")


class TestDescribeGraphLine(DeferrableTestCase):
    def tearDown(self):
        unstub()

    @p.expand(examples)
    def test_no_context_diff_logic(self, _, base, target, cmd):
        test = HistoryMixin()
        when(test, strict=False).git("diff", ...).thenReturn("irrelevant")
        test.no_context_diff(base, target)
        common = ["diff", "--no-color", "-U0"]
        verify(test).git(*(common + cmd))

    def test_no_context_diff_add_file_if_given(self):
        test = HistoryMixin()
        when(test, strict=False).git("diff", ...).thenReturn("irrelevant")
        test.no_context_diff("a", "b", "foofile.py")
        common = ["diff", "--no-color", "-U0"]
        cmd = ["a", "b", "--", "foofile.py"]
        verify(test).git(*(common + cmd))

    def test_log_follow_requires_file_path(self):
        test = HistoryMixin()

        with self.assertRaises(RuntimeError):
            test.log(follow=True)

    def test_page_boundary_does_not_turn_into_a_root(self):
        from GitSavvy.core.git_mixins import history
        test = HistoryMixin()
        self.addCleanup(setattr, history, "HISTORY_PAGE_SIZE", history.HISTORY_PAGE_SIZE)
        history.HISTORY_PAGE_SIZE = 1
        filename = "/repo/paged"
        tip = FileRevision("abccc", filename)
        parent = FileRevision("abccb", filename)
        root = FileRevision("abcca", filename)
        when(test).git("log", ...).thenReturn(
            f"{RS}{tip.commit_hash}{US}date{US}tip{NUL}"
            f"{RS}{parent.commit_hash}{US}date{US}parent{NUL}"
        ).thenReturn(
            f"{RS}{parent.commit_hash}{US}date{US}parent{NUL}"
            f"{RS}{root.commit_hash}{US}date{US}root{NUL}"
        )
        self.assertEqual(test.previous_revision(tip), parent)
        self.assertEqual(test.previous_revision(parent), root)
        verify(test, times=2).git("log", ...)

    def test_next_commits_returns_right_to_left_chain_dict(self):
        test = HistoryMixin()
        when(test).to_short_hash("c3").thenReturn("c3")
        when(test).git("log", ...).thenReturn(
            f"{RS}c5{US}2026-05-07 10:00:00 +0200{US}tip{NUL}"
            f"{RS}c4{US}2026-04-03 10:00:00 +0200{US}middle{NUL}"
            f"{RS}c3{US}2026-01-02 10:00:00 +0200{US}target{NUL}"
        )

        result = test.next_commits("c3", branch_hint="branch_tip")

        self.assertEqual(result, {"c4": "c5", "c3": "c4"})

    def test_next_commits_returns_empty_dict_when_current_is_tip(self):
        test = HistoryMixin()
        when(test).to_short_hash("c3").thenReturn("c3")
        when(test).git("log", ...).thenReturn(
            f"{RS}c3{US}2026-05-07 10:00:00 +0200{US}tip{NUL}"
        )

        result = test.next_commits("c3", branch_hint="c3")

        self.assertEqual(result, {})

    def test_next_commits_returns_none_when_current_not_on_branch(self):
        test = HistoryMixin()
        when(test).to_short_hash("c3").thenReturn("c3")
        when(test).git("log", ...).thenReturn(
            f"{RS}c5{US}2026-05-07 10:00:00 +0200{US}tip{NUL}"
            f"{RS}c4{US}2026-04-03 10:00:00 +0200{US}middle{NUL}"
            # c3 is missing from the fetched chain
        )

        result = test.next_commits("c3", branch_hint="branch_tip")

        self.assertIsNone(result)

    def test_previous_commit_is_not_a_file_walk(self):
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn(
            f"{RS}ddd1{US}date{US}tip{NUL}{RS}ddd0{US}date{US}root{NUL}"
        )
        self.assertEqual(test.previous_commit("HEAD"), "ddd0")
        self.assertEqual(test.previous_commit("ddd1"), "ddd0")
        self.assertIsNone(test.previous_commit("ddd0"))
        verify(test).git("log", "--topo-order", "--format=%x1e%h%x1f%ci%x1f%s",
                         "-z", "-201", "HEAD", None)

    def test_commit_subject_and_date_uses_cache_without_fetching(self):
        from GitSavvy.core.git_mixins.history import CommitInfo
        test = HistoryMixin()
        commit_info_cache.clear()
        commit_info_cache["c3"] = CommitHistoryInfo("cached subject", "2026-5-7")

        result = test.commit_subject_and_date("c3")

        self.assertEqual(result, CommitInfo("c3", "cached subject", "2026-5-7"))

    def test_commit_subject_and_date_fetches_on_cache_miss(self):
        from GitSavvy.core.git_mixins.history import CommitInfo
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn(
            f"{RS}c3{US}2026-05-07 10:00:00 +0200{US}fetched{NUL}"
        )
        commit_info_cache.clear()

        result = test.commit_subject_and_date("c3")

        verify(test).git("log", "--topo-order", "--format=%x1e%h%x1f%ci%x1f%s", "-z", "-1", "c3", None)
        self.assertEqual(result, CommitInfo("c3", "fetched", "2026-5-7"))
        self.assertIn("c3", commit_info_cache)

    def test_commit_subject_and_date_resolves_ref_via_first_fetched_hash(self):
        from GitSavvy.core.git_mixins.history import CommitInfo
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn(
            f"{RS}c3{US}2026-05-07 10:00:00 +0200{US}tip{NUL}"
            f"{RS}c2{US}2026-04-03 10:00:00 +0200{US}older{NUL}"
        )
        commit_info_cache.clear()

        # "HEAD" never appears as a cache key; we read from
        # `commit_info_cache[hashes[0]]` (i.e. c3) instead.
        result = test.commit_subject_and_date("HEAD")

        self.assertEqual(result, CommitInfo("HEAD", "tip", "2026-5-7"))

    def test_empty_path_check_does_not_walk_git(self):
        test = HistoryMixin()
        rev = FileRevision("abc123", "/repo/file")
        self.assertEqual(test.check_path_at_older_commit(rev, rev.commit_hash), rev.filename)
        self.assertEqual(test.check_path_at_newer_commit(rev, rev.commit_hash), rev.filename)

    def test_find_matching_lineno_between_files_at_commits(self):
        test = HistoryMixin()
        when(test).to_short_path("old.py").thenReturn("old.py")
        when(test).to_short_path("new.py").thenReturn("new.py")
        when(test).git(
            "diff", "--no-color", "-U0", "abc123:old.py", "def456:new.py"
        ).thenReturn("@@ -1,0 +2 @@\n+new\n")

        self.assertEqual(
            test.find_matching_lineno_between_files(
                ("abc123", "old.py"),
                ("def456", "new.py"),
                2
            ),
            3
        )

    def test_find_matching_lineno_between_files_in_worktree(self):
        test = HistoryMixin()
        when(test).to_short_path("old.py").thenReturn("old.py")
        when(test).to_short_path("new.py").thenReturn("new.py")
        when(test).git(
            "diff", "--no-color", "-U0", "abc123:old.py", "--", "new.py"
        ).thenReturn("@@ -1,0 +2 @@\n+new\n")

        self.assertEqual(
            test.find_matching_lineno_between_files(
                ("abc123", "old.py"),
                (None, "new.py"),
                2
            ),
            3
        )

    def test_find_matching_lineno_in_file_history_from_worktree(self):
        test = HistoryMixin()
        when(test).check_path_from_head("new.py", "abc123").thenReturn("old.py")
        when(test).reverse_find_matching_lineno_between_files(
            ("abc123", "old.py"),
            (None, "new.py"),
            3
        ).thenReturn(2)

        self.assertEqual(
            test.find_matching_lineno_in_file_history(None, "abc123", 3, "new.py"),
            2
        )

    def test_find_matching_lineno_in_file_history_between_commits(self):
        test = HistoryMixin()
        when(test).check_path_from_head("new.py", "abc123").thenReturn("old.py")
        when(test).check_path_from_head("new.py", "def456").thenReturn("new.py")
        when(test).find_matching_lineno_between_files(
            ("abc123", "old.py"),
            ("def456", "new.py"),
            2
        ).thenReturn(3)

        self.assertEqual(
            test.find_matching_lineno_in_file_history("abc123", "def456", 2, "new.py"),
            3
        )

    def test_reverse_adjust_line_according_to_diff(self):
        test = HistoryMixin()
        diff = "@@ -1,0 +2 @@\n+new\n"

        self.assertEqual(test.reverse_adjust_line_according_to_diff(diff, 3), 2)

    def test_reverse_mapping_uses_the_same_insertion_boundary_as_the_reversed_patch(self):
        test = HistoryMixin()
        patch = "@@ -0,0 +1,2 @@\n+one\n+two\n"
        self.assertEqual(
            [test.reverse_adjust_line_according_to_diff(patch, line) for line in (1, 2, 3, 4)],
            [1, 1, 1, 2]
        )

    def test_reverse_find_matching_lineno_between_files_at_commits(self):
        test = HistoryMixin()
        when(test).to_short_path("old.py").thenReturn("old.py")
        when(test).to_short_path("new.py").thenReturn("new.py")
        when(test).git(
            "diff", "--no-color", "-U0", "abc123:old.py", "def456:new.py"
        ).thenReturn("@@ -1,0 +2 @@\n+new\n")

        self.assertEqual(
            test.reverse_find_matching_lineno_between_files(
                ("abc123", "old.py"),
                ("def456", "new.py"),
                3
            ),
            2
        )

    def test_parse_file_history_log(self):
        self.assertEqual(
            list(parse_file_history_log(
                f"{RS}c2{US}2026-04-03 10:00:00 +0200{US}rename{NUL}"
                f"\nR100{NUL}old.py{NUL}new.py{NUL}"
            )),
            [FileHistoryEntry(
                "c2",
                "2026-4-3",
                "rename",
                FileStatus("R100", "old.py", "new.py")
            )]
        )

    def test_parse_name_status_z_regular_statuses(self):
        self.assertEqual(
            list(parse_name_status_z("M\0modified.py\0D\0deleted.py\0")),
            [FileStatus("M", "modified.py", None), FileStatus("D", "deleted.py", None)]
        )

    def test_parse_name_status_z_renames(self):
        self.assertEqual(
            list(parse_name_status_z("R100\0old.py\0new.py\0")),
            [FileStatus("R100", "old.py", "new.py")]
        )

    def test_parse_name_status_z_copies(self):
        self.assertEqual(
            list(parse_name_status_z("C100\0source.py\0copy.py\0")),
            [FileStatus("C100", "source.py", "copy.py")]
        )

    def test_parse_name_status_z_ignores_empty_records(self):
        self.assertEqual(list(parse_name_status_z("")), [])


class TestRevisionWalk(DeferrableTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        repo = Path(directory.name)
        calls = []

        def git(*args, **kwargs):
            calls.append(args)
            return subprocess.check_output(
                ["git", "-C", str(repo), *filter(None, args)]
            ).decode().rstrip("\n")

        cmd = HistoryMixin()
        self.addCleanup(unstub)
        when(cmd).git(...).thenAnswer(git)
        when(cmd).get_repo_path().thenReturn(str(repo))
        git("init", "-q", "-b", "main")
        git("config", "user.name", "Tester")
        git("config", "user.email", "tester@example.com")
        self.repo, self.git, self.cmd, self.calls = repo, git, cmd, calls

    def test_forward_range_does_not_change_the_previous_revision_at_a_merge(self):
        git, cmd = self.git, self.cmd
        path = self.repo / "file"
        path.write_text("one\ntwo\nthree\n")
        git("add", "file")
        git("commit", "-qm", "base")
        git("branch", "side")
        path.write_text("ONE\ntwo\nthree\n")
        git("commit", "-qam", "left")
        left = git("rev-parse", "--short", "HEAD")
        git("checkout", "-q", "side")
        path.write_text("one\ntwo\nTHREE\n")
        git("commit", "-qam", "right")
        right = git("rev-parse", "--short", "HEAD")
        git("commit", "--allow-empty", "-qm", "snapshot")
        stop = git("rev-parse", "--short", "HEAD")
        git("checkout", "-q", "main")
        git("merge", "-qm", "merge sides", "side")
        path.write_text("ONE\nTWO\nTHREE\n")
        git("commit", "-qam", "tip")
        tip = FileRevision(git("rev-parse", "--short", "HEAD"), str(path))

        # The excluded parent of the snapshot is the right-hand edit. Git
        # therefore returns tip, left in this range, but tip, right from HEAD.
        self.assertEqual(cmd._walk_revisions(tip.commit_hash, tip.filename, stop_at=stop),
                         [tip, FileRevision(left, str(path))])
        self.assertEqual(cmd.previous_revision(tip), FileRevision(right, str(path)))

    def test_branch_renames_and_cache_reuse(self):
        # HEAD keeps the original name. Rename twice on another branch,
        # with an unrelated commit at its tip.
        repo, git, cmd, calls = self.repo, self.git, self.cmd, self.calls
        (repo / "old").write_text("contents")
        git("add", ".")
        git("commit", "-qm", "created")
        old = FileRevision(git("rev-parse", "--short", "HEAD"), str(repo / "old"))
        git("checkout", "-qb", "feature")
        git("mv", "old", "middle")
        git("commit", "-qm", "first rename")
        middle = FileRevision(git("rev-parse", "--short", "HEAD"), str(repo / "middle"))
        git("commit", "--allow-empty", "-qm", "did not touch middle")
        unchanged = FileRevision(git("rev-parse", "--short", "HEAD"), middle.filename)
        git("mv", "middle", "new")
        git("commit", "-qm", "second rename")
        new = FileRevision(git("rev-parse", "--short", "HEAD"), str(repo / "new"))
        git("commit", "--allow-empty", "-qm", "unrelated")
        tip = FileRevision(git("rev-parse", "--short", "HEAD"), new.filename)
        git("checkout", "-q", "main")

        # Forward navigation targets the feature tip, not the worktree.
        self.assertEqual(cmd.get_branch_hint_for_commit(old.commit_hash), "refs/heads/main")
        self.assertEqual(cmd.get_branch_hint_for_commit(middle.commit_hash), "refs/heads/feature")
        self.assertEqual(cmd.guess_worktree_path(old), old.filename)
        self.assertEqual(cmd.check_path_at_newer_commit(old, tip.commit_hash), new.filename)
        self.assertEqual(cmd.check_path_at_older_commit(tip, old.commit_hash), old.filename)
        self.assertEqual(cmd.next_revisions(old, "feature"), {old: middle, middle: new})

        calls.clear()
        self.assertEqual(cmd.commit_subject_and_date(middle.commit_hash).subject, "first rename")
        self.assertEqual(calls, [])
        self.assertEqual(cmd.previous_revision(new), middle)
        self.assertEqual(cmd.previous_revision(middle), old)
        self.assertEqual(len(calls), 1)  # One unrestricted page warmed both edges.

        # HEAD moves without us pinning it for a cache key. A two-record
        # walk establishes a backward link, but not that its lookahead is a root.
        git("checkout", "-q", "feature")
        calls.clear()
        self.assertEqual(cmd.recent_revision_at_head(new.filename, limit=2), new)
        self.assertEqual(cmd.previous_revision(new, limit=2), middle)
        self.assertEqual(cmd.commit_subject_and_date(new.commit_hash).subject, "second rename")
        self.assertEqual(len(calls), 1)
        self.assertIn("-2", calls[0])
        self.assertIn("HEAD", calls[0])
        git("checkout", "-q", "main")
        self.assertIsNone(cmd.recent_revision_at_head(new.filename, limit=2))

        # At an untouched snapshot, 'recent' and 'previous' coincide.
        self.assertEqual(cmd.recent_revision(tip), new)
        self.assertEqual(cmd.previous_revision(tip), new)
        self.assertEqual(cmd.recent_revision(new), new)
        self.assertIsNone(cmd.previous_revision(old))
        self.assertEqual(cmd.next_revision(unchanged, "feature"), new)
        self.assertEqual(cmd.next_revisions(tip, "feature"), {})

        # A hex-looking branch is still a moving ref. Never cache its spelling.
        git("branch", "deadbeef", middle.commit_hash)
        self.assertEqual(cmd.next_revisions(old, "deadbeef"), {old: middle})
        git("branch", "-f", "deadbeef", tip.commit_hash)
        self.assertEqual(cmd.next_revisions(old, "deadbeef"), {old: middle, middle: new})
