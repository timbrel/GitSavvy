from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile

from unittesting import DeferrableTestCase
from GitSavvy.tests.mockito import unstub, when, verify
from GitSavvy.tests.parameterized import parameterized as p

from GitSavvy.core.git_mixins.history import (
    commit_info_cache,
    CommitHistoryInfo,
    file_history_cache,
    FileHistoryEntry,
    FileHistoryInfo,
    FileRevision,
    FileStatus,
    HistoryMixin,
    parse_file_history_log,
    parse_name_status_z
)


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

    def test_log_commits_linewise_follow_requires_file_path(self):
        test = HistoryMixin()

        with self.assertRaises(RuntimeError):
            test._log_commits_linewise("HEAD", None, follow=True)

    def test_file_history_log_warms_commit_file_caches(self):
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn(
            f"{RS}c5{US}2026-05-07 10:00:00 +0200{US}newest{NUL}"
            f"\nM{NUL}tests/instancemethods_test.py{NUL}"
            f"{RS}c4{US}2026-04-03 10:00:00 +0200{US}rename to tests{NUL}"
            f"\nR100{NUL}mockito/tests/instancemethods_test.py{NUL}tests/instancemethods_test.py{NUL}"
            f"{RS}c3{US}2026-03-02 10:00:00 +0200{US}middle{NUL}"
            f"\nM{NUL}mockito/tests/instancemethods_test.py{NUL}"
            f"{RS}c2{US}2026-02-01 10:00:00 +0200{US}rename to mockito/tests{NUL}"
            f"\nR099{NUL}mockito_test/instancemethods_test.py{NUL}mockito/tests/instancemethods_test.py{NUL}"
            f"{RS}c1{US}2026-01-02 10:00:00 +0200{US}oldest{NUL}"
            f"\nM{NUL}mockito_test/instancemethods_test.py{NUL}"
        )
        when(test).get_repo_path().thenReturn("/repo")
        p = lambda p: os.path.normpath(os.path.join("/repo", p))

        file_cache = {}
        commit_cache = {}
        test._fetch_info_for_commit_file_path_pairs(
            p("tests/instancemethods_test.py"),
            file_cache=file_cache,
            commit_cache=commit_cache
        )

        self.assertEqual(file_cache, {
            ("c5", p("tests/instancemethods_test.py")):
                FileHistoryInfo(p("tests/instancemethods_test.py"), "c4"),
            ("c4", p("tests/instancemethods_test.py")):
                FileHistoryInfo(p("tests/instancemethods_test.py"), "c3"),
            ("c3", p("tests/instancemethods_test.py")):
                FileHistoryInfo(p("mockito/tests/instancemethods_test.py"), "c2"),
            ("c2", p("tests/instancemethods_test.py")):
                FileHistoryInfo(p("mockito/tests/instancemethods_test.py"), "c1"),
            ("c1", p("tests/instancemethods_test.py")):
                FileHistoryInfo(p("mockito_test/instancemethods_test.py"), None)
        })
        self.assertEqual(commit_cache, {
            "c5": CommitHistoryInfo("newest", "2026-5-7"),
            "c4": CommitHistoryInfo("rename to tests", "2026-4-3"),
            "c3": CommitHistoryInfo("middle", "2026-3-2"),
            "c2": CommitHistoryInfo("rename to mockito/tests", "2026-2-1"),
            "c1": CommitHistoryInfo("oldest", "2026-1-2")
        })
        verify(test).git(...)

    def test_fetch_info_without_file_path_warms_commit_only_cache(self):
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn(
            f"{RS}c3{US}2026-05-07 10:00:00 +0200{US}newest{NUL}"
            f"{RS}c2{US}2026-04-03 10:00:00 +0200{US}middle{NUL}"
            f"{RS}c1{US}2026-01-02 10:00:00 +0200{US}oldest{NUL}"
        )

        file_cache = {}
        commit_cache = {}
        test._fetch_info_for_commit_file_path_pairs(
            file_cache=file_cache,
            commit_cache=commit_cache
        )

        self.assertEqual(file_cache, {
            ("c3", None): FileHistoryInfo(None, "c2"),
            ("c2", None): FileHistoryInfo(None, "c1"),
            ("c1", None): FileHistoryInfo(None, None)
        })
        self.assertEqual(commit_cache, {
            "c3": CommitHistoryInfo("newest", "2026-5-7"),
            "c2": CommitHistoryInfo("middle", "2026-4-3"),
            "c1": CommitHistoryInfo("oldest", "2026-1-2")
        })
        verify(test).git(...)

    def test_fetch_info_does_not_mark_truncated_history_as_initial(self):
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn(
            f"{RS}c3{US}2026-05-07 10:00:00 +0200{US}newest{NUL}"
            f"{RS}c2{US}2026-04-03 10:00:00 +0200{US}middle{NUL}"
            f"{RS}c1{US}2026-01-02 10:00:00 +0200{US}oldest fetched{NUL}"
        )

        file_cache = {}
        commit_cache = {}
        test._fetch_info_for_commit_file_path_pairs(
            file_cache=file_cache,
            commit_cache=commit_cache,
            limit=2
        )

        self.assertEqual(file_cache, {
            ("c3", None): FileHistoryInfo(None, "c2"),
            ("c2", None): FileHistoryInfo(None, "c1")
        })
        self.assertEqual(commit_cache, {
            "c3": CommitHistoryInfo("newest", "2026-5-7"),
            "c2": CommitHistoryInfo("middle", "2026-4-3")
        })

    def test_fetch_info_with_stop_at_returns_chain_and_warms_caches(self):
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn(
            f"{RS}c3{US}2026-05-07 10:00:00 +0200{US}newest{NUL}"
            f"{RS}c2{US}2026-04-03 10:00:00 +0200{US}middle{NUL}"
            f"{RS}c1{US}2026-01-02 10:00:00 +0200{US}target{NUL}"
        )

        file_cache = {}
        commit_cache = {}
        hashes = test._fetch_info_for_commit_file_path_pairs(
            start_commit="branch_tip",
            stop_at="c1",
            file_cache=file_cache,
            commit_cache=commit_cache,
        )

        self.assertEqual(hashes, ["c3", "c2", "c1"])
        # `stop_at`'s file_cache entry would lie about previous_commit, so
        # only c3 and c2 are written.
        self.assertEqual(file_cache, {
            ("c3", None): FileHistoryInfo(None, "c2"),
            ("c2", None): FileHistoryInfo(None, "c1")
        })
        # commit_cache is populated for every fetched commit, including stop_at.
        self.assertEqual(commit_cache, {
            "c3": CommitHistoryInfo("newest", "2026-5-7"),
            "c2": CommitHistoryInfo("middle", "2026-4-3"),
            "c1": CommitHistoryInfo("target", "2026-1-2")
        })

    def test_fetch_info_with_stop_at_excludes_via_separate_arg(self):
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn("")

        test._fetch_info_for_commit_file_path_pairs(
            start_commit="branch_tip",
            stop_at="c1",
        )

        # The exclusion is passed as a separate `^c1^@` arg, not as a
        # `c1^@..branch_tip` rev-range (which git rejects as ambiguous).
        verify(test).git(
            "log",
            "--topo-order",
            "--format=%x1e%h%x1f%ci%x1f%s",
            "-z",
            None,
            "branch_tip",
            "^c1^@",
        )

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

    def test_recent_commit_with_file_and_follow_returns_first_and_warms_caches(self):
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn(
            f"{RS}c3{US}2026-05-07 10:00:00 +0200{US}touched{NUL}"
            f"\nM{NUL}foo.py{NUL}"
            f"{RS}c2{US}2026-04-03 10:00:00 +0200{US}also{NUL}"
            f"\nM{NUL}foo.py{NUL}"
        )
        when(test).get_repo_path().thenReturn("/repo")
        file_history_cache.clear()
        commit_info_cache.clear()

        result = test.recent_commit("c5", "/repo/foo.py", follow=True)

        self.assertEqual(result, "c3")
        self.assertIn(("c3", "/repo/foo.py"), file_history_cache)
        self.assertIn("c3", commit_info_cache)

    def test_recent_commit_returns_none_when_history_empty(self):
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn("")

        result = test.recent_commit("c5", "/repo/foo.py", follow=True)

        self.assertIsNone(result)

    def test_previous_commit_with_short_hash_uses_cache_after_fetch(self):
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn(
            f"{RS}c3{US}2026-05-07 10:00:00 +0200{US}newest{NUL}"
            f"\nM{NUL}foo.py{NUL}"
            f"{RS}c2{US}2026-04-03 10:00:00 +0200{US}prev{NUL}"
            f"\nM{NUL}foo.py{NUL}"
        )
        when(test).get_repo_path().thenReturn("/repo")
        file_history_cache.clear()
        commit_info_cache.clear()

        result = test.previous_commit("c3", "/repo/foo.py", follow=True)

        self.assertEqual(result, "c2")
        self.assertIn(("c3", "/repo/foo.py"), file_history_cache)

    def test_previous_commit_falls_back_to_list_index_for_non_short_hash_ref(self):
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn(
            f"{RS}c3{US}2026-05-07 10:00:00 +0200{US}newest{NUL}"
            f"\nM{NUL}foo.py{NUL}"
            f"{RS}c2{US}2026-04-03 10:00:00 +0200{US}prev{NUL}"
            f"\nM{NUL}foo.py{NUL}"
        )
        when(test).get_repo_path().thenReturn("/repo")
        file_history_cache.clear()
        commit_info_cache.clear()

        # `"HEAD"` is not a key the fetch will write — cache misses both
        # times, fallback returns hashes[1].
        result = test.previous_commit("HEAD", "/repo/foo.py", follow=True)

        self.assertEqual(result, "c2")

    def test_previous_commit_returns_none_when_only_one_commit_fetched(self):
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn(
            f"{RS}c3{US}2026-05-07 10:00:00 +0200{US}only{NUL}"
            f"\nM{NUL}foo.py{NUL}"
        )
        when(test).get_repo_path().thenReturn("/repo")
        file_history_cache.clear()
        commit_info_cache.clear()

        result = test.previous_commit("HEAD", "/repo/foo.py", follow=True)

        self.assertIsNone(result)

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

    def test_commit_subject_and_date_raises_when_file_path_not_in_history(self):
        test = HistoryMixin()
        when(test).git("log", ...).thenReturn("")
        commit_info_cache.clear()

        with self.assertRaises(ValueError):
            test.commit_subject_and_date("c3", "/repo/never-touched.py")

    def test_empty_path_check_does_not_walk_git(self):
        test = HistoryMixin()
        rev = FileRevision("abc123", "/repo/file")
        self.assertEqual(test.check_path_at_older_commit(rev, rev.commit_hash), rev.filename)
        self.assertEqual(test.check_path_at_newer_commit(rev, rev.commit_hash), rev.filename)

    def test_filename_at_head_keeps_existing_workdir_path(self):
        test = HistoryMixin()
        when(test).get_repo_path().thenReturn("/repo")
        when(test).to_short_path("/repo/current.py").thenReturn("current.py")

        when(os.path).exists(...).thenReturn(True)

        self.assertEqual(test.filename_at_head("/repo/current.py", "abc123"), "/repo/current.py")

    def test_filename_at_head_follows_renames_forward(self):
        test = HistoryMixin()
        repo_path = os.path.abspath("/repo")
        when(test).get_repo_path().thenReturn(repo_path)
        when(test).commit_is_ancestor_of_head("abc123").thenReturn(True)
        when(os.path).exists(...).thenReturn(False)

        when(test).git("log", ...) \
            .thenReturn("rename1\0\nD\0old.py\0") \
            .thenReturn("change1\0\nM\0new.py\0")
        when(test).git("show", ...) \
            .thenReturn("R100\0old.py\0new.py\0") \
            .thenReturn("M\0new.py\0")

        self.assertEqual(
            test.filename_at_head(os.path.join(repo_path, "old.py"), "abc123"),
            os.path.join(repo_path, "new.py")
        )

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
        when(test).resolve("HEAD", short=True).thenReturn("cafe123")
        when(test).check_path_at_older_commit(FileRevision("cafe123", "new.py"), "abc123").thenReturn("old.py")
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
        when(test).resolve("HEAD", short=True).thenReturn("cafe123")
        when(test).check_path_at_older_commit(FileRevision("cafe123", "new.py"), "abc123").thenReturn("old.py")
        when(test).check_path_at_older_commit(FileRevision("cafe123", "new.py"), "def456").thenReturn("new.py")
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
    def test_branch_renames_and_cache_reuse(self):
        # HEAD keeps the original name. Rename twice on another branch,
        # with an unrelated commit at its tip.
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
        self.assertEqual(cmd.previous_revision(new), middle)
        self.assertEqual(cmd.previous_revision(middle), old)
        self.assertEqual(cmd.commit_subject_and_date(middle.commit_hash).subject, "first rename")
        self.assertEqual(calls, [])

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
