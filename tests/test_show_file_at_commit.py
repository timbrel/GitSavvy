from __future__ import annotations

from concurrent.futures import Future
from threading import current_thread

import sublime
from unittesting import DeferrableTestCase

from GitSavvy.tests.mockito import unstub, verify, when
from GitSavvy.core import history_navigation as nav
from GitSavvy.core.interfaces import show_file_at_commit as module
from GitSavvy.core.file_history import FileRevision
from GitSavvy.core.view import Position


class TestShowFileAtCommitPosition(DeferrableTestCase):
    def setUp(self) -> None:
        self.addCleanup(unstub)
        self.cmd = module.GitCommand()

    def test_maps_row_using_historical_paths_and_preserves_column_and_offset(self):
        when(self.cmd).find_matching_lineno_between_files(
            ("older", "/repo/old.py"), ("newer", "/repo/new.py"), 4
        ).thenReturn(12)

        position = module.map_position(
            self.cmd, FileRevision("older", "/repo/old.py"), FileRevision("newer", "/repo/new.py"), Position(3, 7, 20.5)
        )

        self.assertEqual(position, Position(11, 7, 20.5))
        verify(self.cmd).find_matching_lineno_between_files(
            ("older", "/repo/old.py"), ("newer", "/repo/new.py"), 4
        )

    def test_missing_position_does_not_query_git(self):
        when(self.cmd).find_matching_lineno_between_files(...).thenRaise(
            AssertionError("Unexpected line mapping")
        )

        position = module.map_position(
            self.cmd, FileRevision("older", "/repo/old.py"), FileRevision("newer", "/repo/new.py"), None
        )

        self.assertIsNone(position)
        verify(self.cmd, times=0).find_matching_lineno_between_files(...)


class TestShowFileAtCommitRefresh(DeferrableTestCase):
    def setUp(self) -> None:
        self.view = sublime.active_window().new_file()
        self.view.set_scratch(True)
        self.addCleanup(self.view.close)
        self.addCleanup(unstub)
        self.addCleanup(module.views_with_reference_document.discard, self.view)
        settings = self.view.settings()
        settings.set("git_savvy.repo_path", sublime.packages_path())
        settings.set("git_savvy.file_path", "/repo/current.py")
        settings.set("git_savvy.show_file_at_commit_view.commit", "abc123")
        self.target = FileRevision("abc123", "/repo/historical.py")
        settings.set(module.HISTORICAL_FILEPATH, self.target.filename)
        self.cmd = module.GitContext.for_view(self.view)
        when(module.GitContext).for_view(self.view).thenReturn(self.cmd)
        self.queued = []
        self.events = []
        when(module).enqueue_on_worker(...).thenAnswer(
            lambda fn, *args: self.queued.append((fn, args))
        )
        when(self.cmd).get_file_content_at_commit(
            "/repo/historical.py", "abc123"
        ).thenAnswer(lambda *args: self.record("load", "historical content"))
        when(module).render(...).thenAnswer(
            lambda *args: self.record("render")
        )
        when(self.view).reset_reference_document().thenAnswer(
            lambda: self.record("reset reference")
        )

    def test_refreshes_inline_and_defers_details_and_reference(self) -> None:
        position = Position(3, 2, 0)
        settings = self.view.settings()
        settings.set("git_savvy.show_file_at_commit_view.commit", "older")
        settings.set(module.HISTORICAL_FILEPATH, "/repo/older.py")

        module.refresh_view(self.view, self.target, position)

        self.assertEqual(module.current_revision(self.view), self.target)
        self.assertEqual(self.events, ["load", "render", "reset reference"])
        verify(module).render(self.view, "historical content", position)
        self.assert_deferred_updates()

    def test_log_highlight_queues_refresh_at_the_call_site(self) -> None:
        settings = self.view.settings()
        settings.set("git_savvy.show_file_at_commit_view.commit", "older")
        settings.set(module.HISTORICAL_FILEPATH, "/repo/older.py")
        cmd = module.gs_show_file_at_commit_open_log(self.view)
        cmd.initial_revision = module.current_revision(self.view)
        cmd.log_tip = FileRevision("abcdef", "/repo/topic.py")
        when(cmd).check_path_at_older_commit(cmd.log_tip, "abc123").thenReturn(self.target.filename)
        when(cmd).to_short_hash("abc123").thenReturn("abc123")
        when(module).capture_cur_position(self.view).thenReturn(None)

        cmd._on_highlight("abc123")

        self.assertEqual(self.events, [])
        self.assertEqual(
            settings.get("git_savvy.show_file_at_commit_view.commit"), "older"
        )
        verify(module.GitContext, times=0).for_view(self.view)
        self.assertEqual(self.queued, [
            (module.refresh_view, (self.view, self.target, None)),
        ])
        fn, args = self.queued.pop(0)
        fn(*args)

        self.assertEqual(module.current_revision(self.view), self.target)
        self.assertEqual(self.events, ["load", "render", "reset reference"])
        self.assert_deferred_updates()

    def test_worker_refresh_runs_inline_on_worker(self):
        context_threads = []
        worker_threads = []

        def create_context(view):
            context_threads.append(current_thread())
            return self.cmd

        when(module.GitContext).for_view(self.view).thenAnswer(create_context)
        future = Future()

        def refresh():
            try:
                worker_threads.append(current_thread())
                module.refresh_view(self.view, self.target)
                future.set_result(len(self.queued))
            except Exception as e:
                future.set_exception(e)

        sublime.set_timeout_async(refresh)
        yield future.done

        self.assertEqual(future.result(), 2)
        self.assertEqual(context_threads, worker_threads)
        self.assertEqual(module.current_revision(self.view), self.target)
        self.assertEqual(self.events, ["load", "render", "reset reference"])
        self.assert_deferred_updates()

    def test_reference_only_refresh_resets_inline_and_defers_loading(self) -> None:
        module.refresh_reference_document(self.view)

        verify(module.GitContext).for_view(self.view)
        self.assertEqual(self.events, ["reset reference"])
        self.assertEqual(self.queued, [(
            module.update_reference_document,
            (self.cmd, self.view, self.target)
        )])

    def test_activation_refreshes_reference_document_directly(self) -> None:
        listener = module.RenewReferenceDocument(self.view)

        listener.on_activated()

        verify(module.GitContext).for_view(self.view)
        self.assertEqual(self.events, ["reset reference"])
        self.assertEqual(len(self.queued), 1)

    def test_activation_keeps_existing_reference_document(self) -> None:
        module.views_with_reference_document.add(self.view)
        listener = module.RenewReferenceDocument(self.view)

        listener.on_activated()

        self.assertEqual(self.events, [])
        self.assertEqual(self.queued, [])

    def test_missing_branch_hint_reports_disappeared_branch(self) -> None:
        branch = "refs/heads/removed"
        nav.anchor_on_branch(self.view, branch, self.target.commit_hash)
        error = module.GitSavvyError(
            "Could not pin branch tip", cmd=["git", "rev-parse", "--verify", "--short", branch],
            stderr="fatal: Needed a single revision", show_panel=False
        )
        history = nav.history_for(self.view)
        when(self.cmd).resolve(branch, on_error="suppress_panel").thenRaise(error)

        result = history.next_revision(self.target)

        self.assertEqual(result, module.NextRevision(None, "The correlated branch removed is gone."))

    def test_n_consumes_preloaded_walk_anchored_before_the_line_jump(self):
        self.view.settings().set(nav.BRANCH_ANCHOR, "opening-commit")
        newer = FileRevision("newer", self.target.filename)
        branch = "refs/heads/pr"
        when(self.cmd).get_branch_hint_for_commit("opening-commit").thenReturn(branch)
        history = nav.history_for(self.view)
        when(self.cmd).resolve(branch, on_error="suppress_panel").thenReturn(newer.commit_hash)
        when(self.cmd).next_revisions_at_tip(self.target, newer.commit_hash).thenReturn({self.target: newer})
        cmd = module.gs_show_file_at_commit_open_next_commit(self.view)
        navigations = []
        when(cmd).navigate(...).thenAnswer(lambda *args: navigations.append(args))

        history.warm_branch()
        history.request_next_revision(self.target)
        cmd.run(None)
        yield lambda: navigations

        self.assertEqual(navigations, [(self.target, module.NextRevision(newer))])

        verify(self.cmd, times=1).get_branch_hint_for_commit(...)
        verify(self.cmd, times=1).next_revisions_at_tip(...)

    def test_delayed_next_does_not_navigate_a_different_displayed_revision(self) -> None:
        callbacks = []
        history = nav.history_for(self.view)
        when(history).request_next_revision(...).thenAnswer(lambda rev, done: callbacks.append(done))
        cmd = module.gs_show_file_at_commit_open_next_commit(self.view)
        when(cmd).navigate(...)

        cmd.run(None)
        self.view.settings().set(module.HISTORICAL_FILEPATH, "/repo/another.py")
        finish, = callbacks
        finish(module.NextRevision(FileRevision("newer", self.target.filename)))

        verify(cmd, times=0).navigate(...)

    def test_reference_document_loads_previous_historical_path(self) -> None:
        older = FileRevision("older", "/repo/old.py")
        when(nav.history_for(self.view)).previous_revision(self.target).thenReturn(older)
        when(self.cmd).get_file_content_at_commit(
            "/repo/old.py", "older"
        ).thenReturn("previous content")
        when(self.view).set_reference_document("previous content")

        module.update_reference_document(self.cmd, self.view, self.target)

        verify(self.view).set_reference_document("previous content")
        self.assertIn(self.view, module.views_with_reference_document)

    def test_initial_revision_uses_empty_reference_document(self) -> None:
        when(nav.history_for(self.view)).previous_revision(self.target).thenReturn(None)
        when(self.view).set_reference_document("")

        module.update_reference_document(self.cmd, self.view, self.target)

        verify(self.view).set_reference_document("")
        verify(self.cmd, times=0).get_file_content_at_commit(...)
        self.assertIn(self.view, module.views_with_reference_document)

    def assert_deferred_updates(self) -> None:
        args = (self.cmd, self.view, "abc123", "/repo/current.py")
        self.assertEqual(self.queued, [
            (module.update_commit_details, args),
            (module.update_reference_document, (self.cmd, self.view, self.target)),
        ])

    def record(self, event, result=None):
        self.events.append(event)
        return result
