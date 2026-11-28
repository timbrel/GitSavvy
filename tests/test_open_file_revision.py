import os
import subprocess
from pathlib import Path
from threading import current_thread, Event

import sublime
from unittesting import DeferrableTestCase

from GitSavvy.core import history_navigation as nav, history_pages, view_open
from GitSavvy.core.git_future import AbortableFuture
from GitSavvy.core.interfaces import show_file_at_commit as module
from GitSavvy.core.file_history import FileHistoryEntry, FileRevision
from GitSavvy.tests.mockito import ANY, unstub, verify, when
from GitSavvy.tests.test_git.common import GitRepoTestCase, startupinfo


class TestOpenFileInRepository(GitRepoTestCase):
    def test_opens_latest_revision_without_a_waiting_view(self):
        self.window.run_command("gs_show_file_at_commit", {"filepath": os.path.join(self._temp_dir, "README.md")})
        view = self.window.active_view()
        self.assertEqual(view.substr(sublime.Region(0, view.size())), "README")

    def test_latest_opens_and_navigates_before_history_reaches_eof(self):
        path = Path(self._temp_dir, "tail.txt")
        for line in ("first", "second", "third"):
            path.write_text(line)
            subprocess.check_call(["git", "add", path.name], cwd=self._temp_dir, startupinfo=startupinfo)
            subprocess.check_call(["git", "commit", "-qm", line], cwd=self._temp_dir, startupinfo=startupinfo)

        release = Event()
        self.addCleanup(unstub)
        self.addCleanup(release.set)
        stream = history_pages.stream_history
        starts = []

        def delay_tail(cmd, start, filename, limit, got_proc):
            starts.append(start)
            for i, entry in enumerate(stream(cmd, start, filename, limit, got_proc)):
                if i == 2 and not release.wait(5):
                    raise AssertionError("navigation waited for the rest of the history page")
                yield entry

        when(history_pages).stream_history(...).thenAnswer(delay_tail)
        self.window.run_command("gs_show_file_at_commit", {"filepath": str(path)})
        view = self.window.active_view()
        self.addCleanup(view.close)
        self.assertEqual(view.substr(sublime.Region(0, view.size())), "third")
        view.run_command("gs_show_file_at_commit_open_previous_commit")
        self.assertEqual(view.substr(sublime.Region(0, view.size())), "second")
        release.set()
        yield lambda: view in module.views_with_reference_document
        tip = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self._temp_dir, startupinfo=startupinfo)
        self.assertEqual(starts, [tip.decode().strip()])

    def test_closing_dinosaur_aborts_previous_revision_walk(self):
        self.addCleanup(unstub)
        self.addCleanup(setattr, module, "OPEN_BUDGET", module.OPEN_BUDGET)
        module.OPEN_BUDGET = 0
        marker = Path(self._temp_dir, "git-started")
        children = []
        run_git = module.GitContext.git

        def slow_log(cmd, verb, *args, **kwargs):
            if verb == "log" and kwargs.get("just_the_proc"):
                proc = run_git(cmd, "-c", "alias.slow=!echo ready > git-started; exec sleep 10", "slow", **kwargs)
                children.append(proc)
                return proc
            return run_git(cmd, verb, *args, **kwargs)

        module.GitContext.git = slow_log
        self.addCleanup(delattr, module.GitContext, "git")
        self.window.run_command("gs_show_file_at_commit", {"filepath": os.path.join(self._temp_dir, "README.md")})
        waiting = self.window.active_view()
        self.assertTrue(waiting.settings().get("git_savvy.loading_revision_view"))
        yield marker.exists
        waiting.close()
        yield lambda: children and children[0].poll() is not None
        proc, = children
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(proc.aborted_by_user)


class TestWaitingView(DeferrableTestCase):
    def setUp(self):
        self.window = sublime.active_window()
        source = self.window.new_file()
        source.set_scratch(True)
        source.settings().set("git_savvy.repo_path", sublime.packages_path())
        self.addCleanup(source.close)
        self.addCleanup(unstub)
        self.addCleanup(setattr, module, "OPEN_BUDGET", module.OPEN_BUDGET)
        module.OPEN_BUDGET = 0.05
        self.future = AbortableFuture()
        self.ticks = []
        self.ui_turns = []

        self.events = []

        def timeout_expired(futures, timeout):
            self.events.append("wait")
            return set(), set(futures)

        when(module).wait([self.future], timeout=module.OPEN_BUDGET).thenAnswer(timeout_expired)

        def start(*args):
            sublime.set_timeout(lambda: self.ui_turns.append("yield"))
            return self.future

        new_buffer = module.new_revision_buffer

        def create(*args):
            self.events.append("create")
            return new_buffer(*args)

        when(view_open).run_as_abortable_future(...).thenAnswer(start)
        when(module).new_revision_buffer(...).thenAnswer(create)
        when(module).enqueue_on_worker(...)
        schedule = sublime.set_timeout
        when(sublime).set_timeout(...).thenAnswer(schedule)
        when(sublime).set_timeout(ANY, 250).thenAnswer(lambda fn, ms: self.ticks.append(fn))

        self.window.run_command("gs_show_file_at_commit", {"filepath": "/repo/test", "commit_hash": "abc"})
        self.view = self.window.active_view()
        self.addCleanup(self.view.close)

    def test_blocks_main_before_creating_any_view(self):
        self.assertEqual(self.events, ["wait", "create"])
        self.assertEqual(self.ui_turns, [])
        self.assertTrue(self.view.settings().get("git_savvy.loading_revision_view"))

    def test_slow_load_finishes_in_place_without_stealing_focus(self):
        self.assertIn("unusually long", self.view.substr(sublime.Region(0, self.view.size())))
        self.assertTrue(self.view.get_regions(module.WAIT_LINK))
        self.assertFalse(self.view.settings().get("git_savvy.show_file_at_commit_view"))
        self.ticks.pop()()
        other = self.window.new_file()
        self.addCleanup(other.close)

        self.future.set_result(module.Revision("/repo/test", FileRevision("abc", "/repo/old"), None, "done", None))
        self.ticks.pop()()

        self.assertEqual(self.window.active_view(), other)
        self.assertEqual(self.view.substr(sublime.Region(0, self.view.size())), "done")
        self.assertTrue(self.view.settings().get("git_savvy.show_file_at_commit_view"))
        self.assertFalse(self.view.get_regions(module.WAIT_LINK))
        self.assertFalse(self.ticks)

    def test_closing_placeholder_discards_late_result(self):
        self.view.close()
        remaining = self.window.views()
        self.future.set_result(module.Revision("/repo/test", FileRevision("abc", "/repo/old"), None, "done", None))
        self.ticks.pop()()
        self.assertEqual(self.window.views(), remaining)
        self.assertFalse(self.ticks)

    def test_existing_revision_takes_focus_from_waiting_view(self):
        existing = self.make_existing_revision()
        self.window.focus_view(self.view)
        self.finish_with_existing_revision()

        self.assertFalse(self.view.is_valid())
        self.assertEqual(self.window.active_view(), existing)

    def test_existing_revision_does_not_take_focus_from_another_view(self):
        self.make_existing_revision()
        other = self.window.new_file()
        self.addCleanup(other.close)
        self.finish_with_existing_revision()

        self.assertFalse(self.view.is_valid())
        self.assertEqual(self.window.active_view(), other)

    def test_missing_revision_removes_waiting_view(self):
        self.future.set_result(None)
        self.ticks.pop()()
        self.assertFalse(self.view.is_valid())

    def test_unexpected_failure_closes_waiting_view_and_propagates(self):
        self.future.set_exception(RuntimeError("load failed"))
        with self.assertRaisesRegex(RuntimeError, "load failed"):
            self.ticks.pop()()
        self.assertFalse(self.view.is_valid())

    def test_abort_removes_waiting_view(self):
        self.future.set_exception(module.AbortedGitCall("Aborted", show_panel=False))
        self.ticks.pop()()
        self.assertFalse(self.view.is_valid())
        self.assertFalse(self.ticks)

    def make_existing_revision(self):
        existing = self.window.new_file()
        existing.set_scratch(True)
        self.addCleanup(existing.close)
        settings = existing.settings()
        settings.set("git_savvy.repo_path", sublime.packages_path())
        settings.set(module.HISTORICAL_FILEPATH, "/repo/old")
        settings.set("git_savvy.file_path", "/repo/test")
        settings.set("git_savvy.show_file_at_commit_view.commit", "abc")
        settings.set("git_savvy.show_file_at_commit_view", True)
        return existing

    def finish_with_existing_revision(self):
        self.future.set_result(module.Revision("/repo/test", FileRevision("abc", "/repo/old"), None, None, None))
        self.ticks.pop()()


class TestPendingRevisionNavigation(DeferrableTestCase):
    def setUp(self):
        self.window = sublime.active_window()
        self.addCleanup(unstub)
        self.source = self.make_view()
        self.path = "/repo/file"
        self.x = FileRevision("ccc3", self.path)
        self.parent = FileRevision("aaa2", self.path)
        self.source.settings().set("git_savvy.commit_hash", self.x.commit_hash)
        nav.anchor_on_branch(self.source, "topic", "aaa4")
        source_history = nav.history_for(self.source)
        self.original = source_history.investigation
        source_history.trail.remember_revisions(self.path, self.x, {self.parent: self.x})

        def stream(cmd, start, *args, **kwargs):
            for commit in (start, "ccc3", "aaa2" if start == "aaa4" else "bbb2"):
                yield FileHistoryEntry(commit, "date", commit, None)

        when(history_pages).stream_history(...).thenAnswer(stream)
        source_history.previous_commit("aaa4")
        when(module.GitContext).to_short_hash("ccc3").thenReturn("ccc3")
        when(module.GitContext).get_revision_content(self.x).thenReturn("file at X")
        when(nav.HistoryCursor).previous_revision(...).thenRaise(AssertionError("lost opening trail"))
        when(module).enqueue_on_worker(...)
        self.addCleanup(setattr, module, "OPEN_BUDGET", module.OPEN_BUDGET)
        module.OPEN_BUDGET = 0
        self.future = AbortableFuture()
        self.ticks = []

        def delay(prepare, cmd, pending):
            self.pending = pending
            self.prepare = lambda: prepare(cmd, pending)
            return self.future

        when(view_open).run_as_abortable_future(...).thenAnswer(delay)
        schedule = sublime.set_timeout
        when(sublime).set_timeout(...).thenAnswer(schedule)
        when(sublime).set_timeout(ANY, 250).thenAnswer(lambda fn, ms: self.ticks.append(fn))

    def make_view(self):
        view = self.window.new_file()
        view.set_scratch(True)
        view.settings().set("git_savvy.repo_path", sublime.packages_path())
        self.addCleanup(view.close)
        return view

    def open_revision(self):
        self.window.focus_view(self.source)
        self.window.run_command("gs_show_file_at_commit", {
            "filepath": self.path, "historical_filepath": self.path, "commit_hash": "ccc3"
        })
        waiting = self.window.active_view()
        self.addCleanup(waiting.close)
        self.assertTrue(waiting.settings().get("git_savvy.loading_revision_view"))
        self.tick = self.ticks.pop()
        return waiting

    def deliver(self):
        self.future.set_result(self.prepare())
        self.tick()

    def assert_opening_route(self, view):
        history = nav.history_for(view)
        self.assertIs(history.investigation, self.original)
        self.assertEqual(history.branch_name, "topic")
        self.assertEqual(history.previous_revision(self.x), self.parent)
        self.assertEqual(history.previous_commit("ccc3"), "aaa2")

    def test_last_source_closes_before_prepare_populates_placeholder(self):
        waiting = self.open_revision()
        wrong = FileRevision("bbb2", self.path)
        nav.history_for(self.source).trail.remember_revisions(self.path, wrong, {wrong: self.x})
        self.source.close()
        self.deliver()
        self.assertEqual(waiting.substr(sublime.Region(0, waiting.size())), "file at X")
        self.assert_opening_route(waiting)

    def make_revision_sibling(self):
        sibling = self.make_view()
        settings = sibling.settings()
        settings.set("git_savvy.file_path", self.path)
        settings.set(module.HISTORICAL_FILEPATH, self.path)
        settings.set("git_savvy.show_file_at_commit_view.commit", "ccc3")
        settings.set("git_savvy.show_file_at_commit_view", True)
        nav.inherit_navigation(self.source, sibling, "ccc3")
        return sibling

    def test_reused_sibling_adopts_opening_route_after_origin_changes(self):
        sibling = self.make_revision_sibling()
        wrong = FileRevision("bbb2", self.path)
        history = nav.history_for(sibling)
        history.trail.remember_revisions(self.path, wrong, {wrong: self.x})
        history.previous_commit("bbb4")
        waiting = self.open_revision()
        nav.history_for(self.source).trail.remember_revisions(self.path, wrong, {wrong: self.x})
        nav.anchor_on_branch(self.source, "other", "bbb4")
        self.deliver()
        self.assertFalse(waiting.is_valid())
        self.assertEqual(self.window.active_view(), sibling)
        self.assert_opening_route(sibling)
        self.assertEqual(nav.history_for(self.source).branch_name, "other")

    def test_orphaned_reuse_drops_last_claim_without_populating_placeholder(self):
        sibling = self.make_revision_sibling()
        waiting = self.open_revision()
        self.source.close()
        sibling.close()
        self.deliver()
        self.assertIsNone(self.future.result().text)
        self.assertTrue(self.pending.closed)
        self.assertNotIn(waiting, self.window.views())

    def test_closed_placeholder_drops_last_claim_on_late_success(self):
        waiting = self.open_revision()
        self.source.close()
        waiting.close()
        self.deliver()
        self.assertNotIn(waiting, self.window.views())
        self.assertTrue(self.pending.closed)


class TestOpenFileRevision(DeferrableTestCase):
    def test_constructor_loads_historical_path_off_main_thread(self):
        window = sublime.active_window()
        source = window.new_file()
        source.set_scratch(True)
        self.addCleanup(source.close)
        self.addCleanup(unstub)
        source.settings().set("git_savvy.repo_path", sublime.packages_path())
        path = "/repo/current.py"
        threads = []

        def resolve(*args):
            threads.append(current_thread())
            return "/repo/older.py"

        when(module.GitCommand).to_short_hash("123abcd").thenReturn("123abcd")
        when(module.GitCommand).check_path_from_head(path, "123abcd").thenAnswer(resolve)
        target = FileRevision("123abcd", "/repo/older.py")
        when(nav.HistoryCursor).previous_revision(ANY, target).thenAnswer(
            lambda cmd, rev: threads.append(current_thread())
        )
        when(module.GitCommand).get_file_content_at_commit("/repo/older.py", "123abcd").thenReturn("old text")
        when(module).enqueue_on_worker(...)

        window.run_command("gs_show_file_at_commit", {"filepath": path, "commit_hash": "123abcd"})

        result = window.active_view()
        self.addCleanup(result.close)
        self.assertEqual(result.substr(sublime.Region(0, result.size())), "old text")
        self.assertEqual(module.current_revision(result), target)
        self.assertEqual(len(threads), 2)
        self.assertIs(threads[0], threads[1])
        self.assertIsNot(threads[0], current_thread())


class TestOpenPreRenameHunk(GitRepoTestCase):
    def test_open_hunk_from_show_commit_without_prior_file_history(self):
        def git(*args):
            return subprocess.check_output(
                ["git", *args], cwd=self._temp_dir, startupinfo=startupinfo, text=True
            ).strip()

        path = Path(self._temp_dir, "old.txt")
        path.write_text("first line\n")
        git("add", "old.txt")
        git("commit", "-m", "Add old.txt")
        parent = git("rev-parse", "--short", "HEAD")
        path.write_text("first line\nline in the patch\n")
        git("commit", "-am", "Edit old.txt")
        commit = git("rev-parse", "HEAD")
        git("mv", "old.txt", "new.txt")
        git("commit", "-m", "Rename old.txt to new.txt")
        renamed = git("rev-parse", "--short", "HEAD")

        # A hunk already supplies the exact path. Reconstructing it from the
        # current checkout is not only unnecessary, it could pick a reused name.
        self.addCleanup(unstub)
        when(module.GitCommand).check_path_from_head(...).thenRaise(AssertionError("Unexpected lookup"))
        walks = []
        stream = history_pages.stream_history

        def counted(cmd, start, filename, limit, got_proc):
            walks.append((FileRevision(start, filename), current_thread()))
            return stream(cmd, start, filename, limit, got_proc)

        when(history_pages).stream_history(...).thenAnswer(counted)
        self.window.run_command("gs_show_commit", {"commit_hash": commit})
        patch = self.window.active_view()
        line = patch.find("+line in the patch", 0, sublime.LITERAL)
        self.assertFalse(line.empty(), "Expected an added line in the Show Commit patch")
        patch.sel().clear()
        patch.sel().add(sublime.Region(line.begin()))
        patch.run_command("gs_diff_open_hunk_at_target_revision")  # lowercase o in Show Commit

        yield lambda: not self.window.active_view().settings().get("git_savvy.loading_revision_view")
        revision = self.window.active_view()
        self.assertTrue(revision.settings().get("git_savvy.show_file_at_commit_view"))
        self.assertEqual(revision.substr(sublime.Region(0, revision.size())), "first line\nline in the patch\n")
        self.assertEqual(revision.rowcol(revision.sel()[0].begin()), (1, 0))
        self.assertEqual(revision.settings().get(module.HISTORICAL_FILEPATH), os.path.join(self._temp_dir, "old.txt"))
        self.assertEqual(revision.settings().get("git_savvy.file_path"), os.path.join(self._temp_dir, "new.txt"))
        old = module.current_revision(revision)
        self.assertTrue(commit.startswith(old.commit_hash))

        diffs = []
        run_git = module.GitCommand.git

        def count_diffs(cmd, verb, *args, **kwargs):
            if verb == "diff":
                diffs.append(args)
            return run_git(cmd, verb, *args, **kwargs)

        module.GitCommand.git = count_diffs
        self.addCleanup(delattr, module.GitCommand, "git")
        revision.run_command("gs_show_file_at_commit_open_previous_commit")
        self.assertEqual(module.current_revision(revision), FileRevision(parent, str(path)))
        revision.run_command("gs_show_file_at_commit_open_next_commit")
        self.assertEqual(module.current_revision(revision), old)

        # Opening and navigating share a single streamed page.
        self.assertEqual([rev for rev, _ in walks], [old])
        self.assertIsNot(walks[0][1], current_thread())

        revision.run_command("gs_show_file_at_commit_open_next_commit")
        yield lambda: module.current_revision(revision) != old
        self.assertEqual(
            module.current_revision(revision), FileRevision(renamed, os.path.join(self._temp_dir, "new.txt"))
        )
        revision.run_command("gs_show_file_at_commit_open_previous_commit")
        self.assertEqual(module.current_revision(revision), old)
        self.assertEqual(revision.settings().get("git_savvy.file_path"), os.path.join(self._temp_dir, "new.txt"))
        verify(module.GitCommand, times=0).check_path_from_head(...)
        self.assertEqual(diffs, [
            ("--no-color", "-U0", f"{parent}:old.txt", f"{old.commit_hash}:old.txt"),
            ("--no-color", "-U0", f"{old.commit_hash}:old.txt", f"{renamed}:new.txt"),
        ])
