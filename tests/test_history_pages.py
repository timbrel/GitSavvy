from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
import subprocess
from pathlib import Path
from threading import Event

import sublime
from unittesting import DeferrableTestCase

from GitSavvy.core import history_pages as pages
from GitSavvy.core.history_navigation import (
    PendingOpen, close_navigation, history_for, inherit_navigation, reset_navigation
)
from GitSavvy.core.view_open import ViewPreparation
from GitSavvy.core.git_command import GitContext
from GitSavvy.core.file_history import FileHistoryEntry, FileRevision, FileStatus, commit_info_cache
from GitSavvy.tests.mockito import unstub, verify, when
from GitSavvy.tests.test_git.common import GitRepoTestCase, startupinfo


def cursor_for(view):
    return history_for(view).cursor


class TestShowCommitHistory(GitRepoTestCase):
    def test_backward_steps_match_unfiltered_topological_log_across_page_boundary(self):
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self._temp_dir, startupinfo=startupinfo).decode().strip()

        # Empty commits, including a merge, must not disappear from history.
        git("checkout", "-qb", "left")
        git("commit", "-q", "--allow-empty", "-m", "left commit")
        git("checkout", "-qb", "right", "HEAD~")
        git("commit", "-q", "--allow-empty", "-m", "right commit")
        git("merge", "-qm", "merge left", "left")
        commits = git("log", "--topo-order", "--format=%h").splitlines()

        self.window.run_command("gs_show_commit", {"commit_hash": commits[0]})
        view = self.window.active_view()
        self.addCleanup(view.close)
        self.addCleanup(unstub)
        self.addCleanup(setattr, pages, "HISTORY_PAGE_SIZE", pages.HISTORY_PAGE_SIZE)
        pages.HISTORY_PAGE_SIZE = 1
        reads = []
        stream = pages.stream_history

        def record(cmd, start, filename, limit, got_proc, *, skip=0):
            reads.append((start, filename, skip))
            return stream(cmd, start, filename, limit, got_proc, skip=skip)

        when(pages).stream_history(...).thenAnswer(record)
        for commit in commits[1:]:
            view.run_command("gs_show_commit_open_previous_commit")
            self.assertEqual(view.settings().get("git_savvy.show_commit_view.commit"), commit)
        # At the root, a short final page proves that no earlier entry exists.
        view.run_command("gs_show_commit_open_previous_commit")
        self.assertEqual(view.settings().get("git_savvy.show_commit_view.commit"), commits[-1])
        self.assertEqual(reads, [(commits[0], None, skip) for skip in range(len(commits))])


class TestFileWalkAcrossPages(GitRepoTestCase):
    def test_file_walk_replays_renames_and_merge_siblings_from_its_original_head(self):
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=self._temp_dir, startupinfo=startupinfo).decode().strip()

        old = Path(self._temp_dir, "old")
        new = Path(self._temp_dir, "new")
        old.write_text("a\nb\nc\n")
        git("add", "old")
        git("commit", "-qm", "add")
        git("mv", "old", "new")
        git("commit", "-qm", "rename")
        git("branch", "side")
        new.write_text("A\nb\nc\n")
        git("commit", "-qam", "left")
        left = git("rev-parse", "--short", "HEAD")
        git("checkout", "-q", "side")
        new.write_text("a\nb\nC\n")
        git("commit", "-qam", "right")
        right = git("rev-parse", "--short", "HEAD")
        git("checkout", "-q", "master")
        git("merge", "-qm", "merge", "side")
        new.write_text("A\nB\nC\n")
        git("commit", "-qam", "tip")
        changes = git("log", "--topo-order", "--format=%h", "--follow", "--", "new").splitlines()
        self.assertEqual(changes[1:3], [right, left])
        self.addCleanup(setattr, pages, "HISTORY_PAGE_SIZE", pages.HISTORY_PAGE_SIZE)
        pages.HISTORY_PAGE_SIZE = 1
        view = self.window.new_file()
        self.addCleanup(view.close)
        cmd = GitContext.for_view(view)
        cursor = cursor_for(view)
        tip = cursor.recent_revision(cmd, str(new))
        git("checkout", "-q", "side")
        expected = [FileRevision(oid, str(new)) for oid in changes[:-1]] + [FileRevision(changes[-1], str(old))]
        restored = pages.HistoryCursor(pages.HistoryPages())
        self.addCleanup(restored.close)
        restored.restore(json.loads(json.dumps(cursor_for(view).checkpoint())))
        self.assertEqual(tip, expected[0])
        for i, revision in enumerate(expected[1:], 1):
            self.assertEqual(cursor.previous_revision(cmd, expected[i - 1]), revision)
            if i > 1:
                self.assertEqual(restored.previous_revision(cmd, expected[i - 1]), revision)
        self.assertIsNone(restored.previous_revision(cmd, expected[-1]))
        sibling = self.window.new_file()
        self.addCleanup(sibling.close)
        fresh = GitContext.for_view(sibling)
        previous = cursor_for(sibling).previous_revision(fresh, FileRevision(right, str(new)))
        self.assertNotEqual(previous.commit_hash, left)


class TestHistoryPages(DeferrableTestCase):
    def setUp(self):
        self.view = sublime.active_window().new_file()
        repo = sublime.packages_path()
        self.view.settings().set("git_savvy.repo_path", repo)
        self.cmd = GitContext.for_view(self.view)
        self.path = os.path.join(repo, self._testMethodName)
        self.old = os.path.join(repo, self._testMethodName + "-old")
        self.addCleanup(self.view.close)
        self.addCleanup(unstub)
        self.addCleanup(pages.start)
        self.addCleanup(pages.shutdown)
        self.gate = Event()
        self.addCleanup(self.gate.set)
        self.starts = []

    @property
    def cursor(self):
        return cursor_for(self.view)

    def install(self, entries):
        def stream(cmd, start, filename, limit, got_proc):
            self.starts.append((start, filename, limit))
            yield from entries(start)

        when(pages).stream_history(...).thenAnswer(stream)

    def test_commit_walk_returns_after_two_records_and_shares_the_drain(self):
        def entries(start):
            yield FileHistoryEntry(start, "date", "tip", None)
            yield FileHistoryEntry("abc2", "date", "edit another file", None)
            if not self.gate.wait(3):
                raise AssertionError("navigation waited for EOF")
            yield FileHistoryEntry("abc1", "date", "root", None)

        self.install(entries)
        self.assertEqual(self.cursor.previous_commit(self.cmd, "abc3"), "abc2")
        self.gate.set()
        self.assertEqual(self.cursor.previous_commit(self.cmd, "abc2"), "abc1")
        self.assertIsNone(self.cursor.previous_commit(self.cmd, "abc1"))
        self.assertEqual(self.starts, [("abc3", None, 201)])

    def test_commit_checkpoint_reopens_the_selected_page_from_the_pinned_tip(self):
        self.addCleanup(setattr, pages, "HISTORY_PAGE_SIZE", pages.HISTORY_PAGE_SIZE)
        pages.HISTORY_PAGE_SIZE = 2
        commits = [f"abc{n}" for n in range(6, 0, -1)]

        def stream(cmd, start, filename, limit, got_proc, *, skip=0):
            self.starts.append((start, skip))
            self.assertIn(start, ("HEAD", commits[0]), "an intersection became a new walk")
            for oid in commits[skip:skip + limit]:
                yield FileHistoryEntry(oid, "date", oid, None)

        when(pages).stream_history(...).thenAnswer(stream)
        self.assertEqual(self.cursor.previous_commit(self.cmd, "HEAD"), commits[1])
        resumed = self.restore_cursor(self.cursor)
        self.assertEqual(resumed.previous_commit(self.cmd, commits[1] + "f" * 36), commits[2])
        self.assertEqual(resumed.previous_commit(self.cmd, commits[2]), commits[3])
        resumed = self.restore_cursor(resumed)
        self.assertEqual(resumed.previous_commit(self.cmd, commits[3]), commits[4])
        self.assertEqual(self.starts, [("HEAD", 0), (commits[0], 0), (commits[0], 2), (commits[0], 2)])

    def test_file_checkpoint_replays_renames_with_the_continuation_path(self):
        self.addCleanup(setattr, pages, "HISTORY_PAGE_SIZE", pages.HISTORY_PAGE_SIZE)
        pages.HISTORY_PAGE_SIZE = 2
        commits = [f"abc{n}" for n in range(6, 0, -1)]
        rename = FileStatus("R100", os.path.basename(self.old), os.path.basename(self.path))
        revisions = [FileRevision(oid, self.path if i == 0 else self.old) for i, oid in enumerate(commits)]

        def entries(start):
            self.assertEqual(start, commits[0], "did not replay --follow from the original tip")
            for i, oid in enumerate(commits[:self.starts[-1][2]]):
                yield FileHistoryEntry(oid, "date", oid, None if i else rename)

        self.install(entries)
        self.assertEqual(self.cursor.previous_revision(self.cmd, revisions[0]), revisions[1])
        resumed = self.restore_cursor(self.cursor)
        full = FileRevision(commits[1] + "f" * 36, self.old)
        self.assertEqual(resumed.previous_revision(self.cmd, full), revisions[2])
        self.assertEqual(resumed.previous_revision(self.cmd, revisions[2]), revisions[3])
        resumed = self.restore_cursor(resumed)
        self.assertEqual(resumed.previous_revision(self.cmd, revisions[3]), revisions[4])
        self.assertEqual(self.starts, [(commits[0], self.path, n) for n in (3, 3, 5, 5)])

    def restore_cursor(self, source):
        checkpoint = json.loads(json.dumps(source.checkpoint()))
        source.close()
        restored = pages.HistoryCursor(pages.HistoryPages())
        self.addCleanup(restored.close)
        restored.restore(checkpoint)
        # Preparing an open must also preserve a not-yet-demanded page.
        fork = restored.fork()
        self.addCleanup(fork.close)
        restored.close()
        self.assertIsNone(fork.file)
        self.assertIsNone(fork.commits)
        self.assertEqual(fork.checkpoint(), checkpoint)
        return fork

    def test_previous_commit_does_not_cache_a_symbolic_start(self):
        def entries(start):
            tip, parent = ("abc2", "abc1") if len(self.starts) == 1 else ("abc3", "abc2")
            yield FileHistoryEntry(tip, "date", "tip", None)
            yield FileHistoryEntry(parent, "date", "parent", None)

        self.install(entries)
        self.assertEqual(self.cursor.previous_commit(self.cmd, "HEAD"), "abc1")
        self.assertEqual(self.cursor.previous_commit(self.cmd, "HEAD"), "abc2")
        self.assertEqual(self.starts, [("HEAD", None, 201)] * 2)

    def test_recent_revision_at_an_unchanged_snapshot_returns_before_the_second_record(self):
        def entries(start):
            yield FileHistoryEntry("abc2", "date", "rename", FileStatus("R100", os.path.basename(self.old), "new"))
            if not self.gate.wait(3):
                raise AssertionError("first change waited for the next record")
            yield FileHistoryEntry("abc1", "date", "root", None)

        self.install(entries)
        snapshot = FileRevision("abc3", self.path)
        rename = FileRevision("abc2", self.path)
        root = FileRevision("abc1", self.old)
        self.assertEqual(self.cursor.recent_revision(self.cmd, snapshot), rename)
        self.assertEqual(self.cursor.previous_revision(self.cmd, snapshot), rename)
        self.assertEqual(self.cursor.recent_revision(self.cmd, rename), rename)
        self.gate.set()
        self.assertEqual(self.cursor.previous_revision(self.cmd, rename), root)
        self.assertEqual(self.starts, [(snapshot.commit_hash, self.path, 201)])

    def test_fork_can_continue_its_read_after_the_origin_selects_another_page(self):
        def entries(start):
            yield FileHistoryEntry(start, "date", "tip", None)
            if start == "abc3":
                if not self.gate.wait(3):
                    raise AssertionError("first item waited for the whole page")
                yield FileHistoryEntry("abc1", "date", "root", None)

        self.install(entries)
        first = FileRevision("abc3", self.path)
        other = FileRevision("abc4", self.old)
        self.assertEqual(self.cursor.recent_revision(self.cmd, first), first)
        opening = self.cursor.fork()
        self.addCleanup(opening.close)
        self.assertEqual(self.cursor.recent_revision(self.cmd, other), other)
        self.gate.set()
        self.assertEqual(opening.previous_revision(self.cmd, first), FileRevision("abc1", self.path))
        self.assertEqual(len(self.starts), 2)

    def test_return_after_two_records_and_follow_the_same_page_through_a_rename(self):
        def entries(start):
            yield FileHistoryEntry("abc3", "date", "rename", FileStatus("R100", os.path.basename(self.old), "new"))
            yield FileHistoryEntry("abc2", "date", "edit", None)
            if not self.gate.wait(3):
                raise AssertionError("navigation waited for the whole page")
            yield FileHistoryEntry("abc1", "date", "root", None)

        self.install(entries)
        tip = FileRevision("abc3" + "f" * 36, self.path)
        edit = FileRevision("abc2", self.old)
        root = FileRevision("abc1", self.old)
        self.assertEqual(self.cursor.previous_revision(self.cmd, tip), edit)
        self.gate.set()
        self.assertEqual(self.cursor.previous_revision(self.cmd, edit), root)
        self.assertIsNone(self.cursor.previous_revision(self.cmd, root))
        self.assertEqual(commit_info_cache[self.cmd.repo_path, "abc1"].subject, "root")
        self.assertEqual(self.starts, [(tip.commit_hash, self.path, 201)])

    def test_forward_navigation_uses_the_opening_prefix_without_waiting_for_eof(self):
        def entries(start):
            yield FileHistoryEntry(start, "date", "rename", FileStatus("R100", os.path.basename(self.old), "new"))
            yield FileHistoryEntry("abc2", "date", "edit", None)
            yield FileHistoryEntry("abc1", "date", "older edit", None)
            if not self.gate.wait(3):
                raise AssertionError("next waited for EOF")

        self.install(entries)
        destination = self.view.window().new_file()
        self.addCleanup(destination.close)
        destination.settings().set("git_savvy.repo_path", self.cmd.repo_path)
        cmd = GitContext.for_view(destination)
        tip = FileRevision("abc3", self.path)
        edit = FileRevision("abc2", self.old)
        older = FileRevision("abc1", self.old)

        with closing(PendingOpen(self.cmd)) as pending:
            self.assertEqual(pending.previous_revision(self.path, tip), edit)
            pending.attach(destination)
        self.assertEqual(cursor_for(destination).previous_revision(cmd, edit), older)
        when(cmd).resolve("topic", on_error="suppress_panel").thenReturn("abc3" + "f" * 36)
        when(cmd).check_path_at_newer_commit(...).thenRaise(AssertionError("unexpected rename scan"))
        when(cmd)._walk_revisions(...).thenRaise(AssertionError("unexpected forward log"))

        def from_page(tip):
            return cursor_for(destination).forward_edges(older, tip)

        when(GitContext).for_view(destination).thenReturn(cmd)
        when(cmd).get_branch_hint_for_commit(older.commit_hash).thenReturn("topic")
        self.assertEqual(history_for(destination).next_revision(older).revision, edit)
        verify(cmd, times=1).resolve(...)
        self.assertIsNone(from_page("abc4"))  # Branch advanced; this page is no longer enough.
        self.assertIsNone(cursor_for(destination).forward_edges(FileRevision("abc1", self.path), "abc3"))
        self.assertIsNone(cursor_for(destination).forward_edges(FileRevision("abc0", self.old), "abc3"))
        reset_navigation(destination)
        self.assertIsNone(from_page("abc3"))

    def test_lookahead_starts_next_page_but_does_not_become_a_root(self):
        self.addCleanup(setattr, pages, "HISTORY_PAGE_SIZE", pages.HISTORY_PAGE_SIZE)
        pages.HISTORY_PAGE_SIZE = 2

        def entries(start):
            for oid in ["abc4", "abc3", "abc2", "abc1"][:self.starts[-1][2]]:
                yield FileHistoryEntry(oid, "date", oid, None)

        self.install(entries)
        revs = [FileRevision(f"abc{n}", self.path) for n in (4, 3, 2, 1)]
        for newer, older in zip(revs, revs[1:]):
            self.assertEqual(self.cursor.previous_revision(self.cmd, newer), older)
        self.assertIsNone(self.cursor.previous_revision(self.cmd, revs[-1]))
        self.assertEqual(self.starts, [("abc4", self.path, 3), ("abc4", self.path, 5)])

    def test_failed_read_does_not_mark_a_root(self):
        def entries(start):
            yield FileHistoryEntry(start, "date", "tip", None)
            if len(self.starts) == 1:
                raise ValueError("truncated history")

        self.install(entries)
        tip = FileRevision("abc4", self.path)
        with self.assertRaisesRegex(ValueError, "truncated history"):
            self.cursor.previous_revision(self.cmd, tip)
        self.assertIsNone(self.cursor.previous_revision(self.cmd, tip))
        self.assertEqual(len(self.starts), 2)

    def test_head_is_fresh_and_closing_a_view_discards_its_unread_tail(self):
        def entries(start):
            yield FileHistoryEntry("abc4" if len(self.starts) == 1 else "abc5", "date", "tip", None)
            self.gate.wait(3)
            yield FileHistoryEntry("abc1", "date", "root", None)

        self.install(entries)
        when(self.cmd).resolve("HEAD").thenReturn("abc4").thenReturn("abc5")
        first = self.cursor.recent_revision(self.cmd, self.path)
        self.assertEqual(first, FileRevision("abc4", self.path))
        close_navigation(self.view)
        self.gate.set()
        second = self.cursor.recent_revision(self.cmd, self.path)
        self.assertEqual(second, FileRevision("abc5", self.path))
        self.assertEqual(self.cursor.previous_revision(self.cmd, second), FileRevision("abc1", self.path))
        self.assertNotIn(first, cursor_for(self.view).file.previous)
        self.assertEqual(self.starts, [("abc4", self.path, 201), ("abc5", self.path, 201)])

    def test_pending_open_transfers_unread_tail_to_destination(self):
        destination = sublime.active_window().new_file()
        self.addCleanup(destination.close)
        destination.settings().set("git_savvy.repo_path", sublime.packages_path())
        dest = GitContext.for_view(destination)

        def entries(start):
            self.assertEqual(len(self.starts), 1, "destination launched a duplicate reader")
            yield FileHistoryEntry("abc3", "date", "tip", None)
            yield FileHistoryEntry("abc2", "date", "edit", None)
            if not self.gate.wait(3):
                raise AssertionError("destination did not join the pending read")
            yield FileHistoryEntry("abc1", "date", "root", None)

        self.install(entries)
        when(GitContext).resolve("HEAD").thenReturn("abc3")

        def prepare(cmd, pending):
            tip = pending.recent_revision(self.path)
            close_navigation(self.view)  # The origin doesn't own the pending demand.
            return pending.previous_revision(self.path, tip)

        load = ViewPreparation(self.view.window(), self.view, prepare)
        yield load.future.done
        edit = load.future.result()
        self.assertEqual(edit, FileRevision("abc2", self.path))
        with load.result():
            load.attach(destination)
        with ThreadPoolExecutor(1) as worker:
            demanded = worker.submit(cursor_for(destination).previous_revision, dest, edit)
            reader = cursor_for(destination).file
            yield lambda: reader.waiters > 0
            self.gate.set()
            yield demanded.done
            root = demanded.result()
        self.assertEqual(root, FileRevision("abc1", self.path))
        self.assertIsNone(cursor_for(destination).previous_revision(dest, root))
        self.assertEqual(self.starts, [("abc3", self.path, 201)])

    def test_close_wakes_pending_open_and_aborts_a_late_process(self):
        launching = Event()
        aborted = Event()
        proc = object()

        def stream(context, start, filename, limit, got_proc):
            self.starts.append(start)
            launching.set()
            if not self.gate.wait(3):
                raise AssertionError("close waited for process launch")
            got_proc(proc)
            yield FileHistoryEntry("abc1", "date", "root", None)

        when(pages).stream_history(...).thenAnswer(stream)
        when(pages).abort_proc(proc).thenAnswer(lambda _: aborted.set())
        when(GitContext).resolve("HEAD").thenReturn("abc4")
        load = ViewPreparation(self.view.window(), self.view, lambda cmd, pending: pending.recent_revision(self.path))
        self.assertTrue(launching.wait(3))
        load.abort()
        load.abort()
        with self.assertRaises(pages.AbortedGitCall):
            load.future.result(2)
        self.gate.set()
        self.assertTrue(aborted.wait(3))
        self.assertEqual(self.starts, ["abc4"])

    def sibling(self):
        self.view.settings().set("git_savvy.show_commit_view.commit", "abc4")
        sibling = self.view.window().new_file()
        self.addCleanup(sibling.close)
        sibling.settings().set("git_savvy.repo_path", self.cmd.repo_path)
        inherit_navigation(self.view, sibling)
        self.assertIs(cursor_for(self.view).pages, cursor_for(sibling).pages)
        return GitContext.for_view(sibling)

    def test_sibling_shares_a_blocked_file_read_after_source_leaves(self):
        launched = Event()
        joined = Event()
        tip = FileRevision("abc4", self.path)
        sibling = self.sibling()
        cursor = cursor_for(sibling.view)

        def entries(start):
            launched.set()
            if not self.gate.wait(3):
                raise AssertionError("reader wasn't shared")
            yield FileHistoryEntry(start, "date", "tip", None)
            yield FileHistoryEntry("abc2", "date", "parent", None)

        self.install(entries)
        with ThreadPoolExecutor(2) as workers:
            first = workers.submit(self.cursor.previous_revision, self.cmd, tip)
            yield launched.is_set
            cursor = cursor_for(sibling.view)
            select = cursor._set_file

            def join(reader):
                select(reader)
                joined.set()

            when(cursor)._set_file(...).thenAnswer(join)
            second = workers.submit(cursor.previous_revision, sibling, FileRevision("abc4" + "f" * 36, self.path))
            yield joined.is_set
            close_navigation(self.view)
            yield first.done
            with self.assertRaises(pages.AbortedGitCall):
                first.result()
            self.gate.set()
            yield second.done
            self.assertEqual(second.result(), FileRevision("abc2", self.path))
        self.assertEqual(self.starts, [("abc4", self.path, 201)])

    def test_distinct_sibling_file_walks_keep_their_own_predecessors(self):
        sibling = self.sibling()
        cursor = cursor_for(sibling.view)
        launched = Event()

        def entries(start):
            if start == "aaa4":
                launched.set()
                if not self.gate.wait(3):
                    raise AssertionError("first walk did not survive the second")
            for commit in (start, "ccc3", "aaa2" if start == "aaa4" else "bbb2"):
                yield FileHistoryEntry(commit, "date", commit, None)

        self.install(entries)
        shared = FileRevision("ccc3", self.path)
        with ThreadPoolExecutor(1) as worker:
            pending = worker.submit(self.cursor.previous_revision, self.cmd, FileRevision("aaa4", self.path))
            yield launched.is_set
            self.assertEqual(cursor.previous_revision(sibling, FileRevision("bbb4", self.path)), shared)
            self.gate.set()
            yield pending.done
            self.assertEqual(pending.result(), shared)
        self.assertEqual(self.cursor.previous_revision(self.cmd, shared), FileRevision("aaa2", self.path))
        self.assertEqual(cursor.previous_revision(sibling, shared), FileRevision("bbb2", self.path))
        self.assertEqual(len(self.starts), 2)

    def test_distinct_sibling_commit_walks_do_not_exchange_topological_neighbors(self):
        sibling = self.sibling()
        cursor = cursor_for(sibling.view)

        def entries(start):
            for commit in (start, "ccc3", "aaa2" if start == "aaa4" else "bbb2"):
                yield FileHistoryEntry(commit, "date", commit, None)

        self.install(entries)
        self.assertEqual(self.cursor.previous_commit(self.cmd, "aaa4"), "ccc3")
        self.assertEqual(cursor.previous_commit(sibling, "aaa4"), "ccc3")
        self.assertEqual(cursor.previous_commit(sibling, "bbb4"), "ccc3")
        self.assertEqual(self.cursor.previous_commit(self.cmd, "ccc3"), "aaa2")
        self.assertEqual(cursor.previous_commit(sibling, "ccc3"), "bbb2")
        self.assertEqual(self.starts, [("aaa4", None, 201), ("bbb4", None, 201)])

        inherit_navigation(self.view, sibling.view, "ccc3")
        self.assertEqual(cursor_for(sibling.view).previous_commit(sibling, "ccc3"), "aaa2")
        self.assertEqual(len(self.starts), 2)

    def test_queued_history_lookup_does_not_start_after_view_closes(self):
        self.view.close()
        yield lambda: not self.view.is_valid()
        with self.assertRaises(pages.AbortedGitCall):
            self.cursor.previous_revision(self.cmd, FileRevision("abc1", self.path))
        with self.assertRaises(pages.AbortedGitCall):
            self.cursor.recent_revision(self.cmd, self.path)
