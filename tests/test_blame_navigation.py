from __future__ import annotations

import os

import sublime
from unittesting import DeferrableTestCase

from GitSavvy.core.file_history import FileRevision
from GitSavvy.core.interfaces import blame
from GitSavvy.tests.mockito import unstub, verify, when


class TestBlameNavigation(DeferrableTestCase):
    def setUp(self):
        self.addCleanup(unstub)
        self.view = sublime.active_window().new_file()
        self.addCleanup(self.view.close)
        repo = os.path.dirname(os.path.realpath(__file__))
        self.worktree_path = os.path.join(repo, "new.py")
        self.shown = FileRevision("abcdef3", os.path.join(repo, "shown.py"))
        self.origin = FileRevision("abcdef2", os.path.join(repo, "old.py"))
        self.previous = FileRevision("abcdef1", os.path.join(repo, "old.py"))
        settings = self.view.settings()
        settings.set("git_savvy.repo_path", repo)
        settings.set("git_savvy.file_path", self.worktree_path)
        blame.set_shown_revision(self.view, self.shown)
        blame.remember_navigation_info(self.view, blame.NavigationInfo(0, {
            0: blame.BlameRowInfo(self.origin.commit_hash, 8, "old.py", 3)
        }))
        self.addCleanup(blame._navigation_info_by_view_id.pop, self.view.id(), None)
        when(self.view).run_command("gs_blame_refresh", ...)

    def test_open_historical_blame_looks_up_only_the_missing_path(self):
        cmd = blame.gs_blame(self.view)
        cmd.window = self.view.window()
        self.view.settings().set("git_savvy.blame_view", True)
        when(cmd).to_short_hash(self.shown.commit_hash).thenReturn(self.shown.commit_hash)
        when(cmd).check_path_from_head(self.worktree_path, self.shown.commit_hash).thenReturn(self.shown.filename)
        when(cmd).git(...).thenRaise(AssertionError("unexpected Git lookup"))
        when(blame).focus_view(self.view)
        when(blame).run_as_text_command(blame.scroll_to_lineno, self.view, 5, None)

        cmd.run(None, commit_hash=self.shown.commit_hash, position=(4, 0, None))
        cmd.run(None, commit_hash=self.shown.commit_hash, position=(4, 0, None),
                historical_filepath=self.shown.filename)

        verify(cmd, times=1).check_path_from_head(self.worktree_path, self.shown.commit_hash)
        verify(blame, times=2).focus_view(self.view)

    def test_open_historical_blame_maps_a_source_row_but_not_a_graph_row(self):
        self.view.settings().set("git_savvy.blame_view", True)
        source = self.view.window().new_file()
        self.addCleanup(source.close)
        source.set_scratch(True)
        source.run_command("insert", {"characters": "first\nsecond\nthird"})
        source.sel().clear()
        source.sel().add(sublime.Region(source.size()))
        cmd = blame.gs_blame(source)
        cmd.window = self.view.window()
        when(cmd).to_short_hash(self.shown.commit_hash).thenReturn(self.shown.commit_hash)
        when(cmd).git(...).thenRaise(AssertionError("unexpected Git lookup"))
        when(blame).focus_view(self.view)
        when(blame).run_as_text_command(blame.scroll_to_lineno, self.view, ...)
        args = dict(repo_path=os.path.dirname(self.worktree_path), file_path=self.worktree_path,
                    historical_filepath=self.shown.filename, commit_hash=self.shown.commit_hash)

        cmd.run(None, **args)  # unnamed scratch view, e.g. the graph
        verify(blame).run_as_text_command(blame.scroll_to_lineno, self.view, 1, None)

        when(source).file_name().thenReturn(self.worktree_path)
        when(cmd).reverse_find_matching_lineno_between_files(self.shown, (None, self.worktree_path), 3).thenReturn(7)
        cmd.run(None, **args)
        verify(blame).run_as_text_command(blame.scroll_to_lineno, self.view, 7, None)

    def test_previous_shown_revision_uses_the_displayed_blob(self):
        cmd = blame.gs_blame_open_previous_commit(self.view)
        history = blame.revision_nav.history_for(self.view)
        when(history.cursor).previous_revision(...).thenReturn(self.origin)
        patch = ("diff", "--no-color", "-U0", "abcdef2:old.py", "abcdef3:shown.py")
        when(cmd).git(*patch).thenReturn("@@ -4,0 +5,3 @@\n+a\n+b\n+c\n")

        cmd.run(None)

        self.assertEqual(blame.shown_revision(cmd), self.origin)
        verify(self.view).run_command("gs_blame_refresh", {"scroll_to": (5, None)})
        # Retrace the rename without choosing a new branch or diffing again.
        when(blame).current_lineno(self.view).thenReturn(5)
        blame.open_blame_neighbor(cmd, "newer")
        self.assertEqual(blame.shown_revision(cmd), self.shown)
        verify(self.view).run_command("gs_blame_refresh", {"scroll_to": (8, None)})
        verify(cmd, times=1).git(*patch)

    def test_before_cursor_revision_uses_the_blamed_line_origin(self):
        cmd = blame.gs_blame_open_commit_before_cursor_commit(self.view)
        when(cmd).previous_change_before(self.origin).thenReturn(self.previous)
        when(cmd).reverse_find_matching_lineno_between_files(self.previous, self.origin, 3).thenReturn(2)
        when(cmd).check_path_at_older_commit(self.shown, self.origin.commit_hash).thenReturn(self.origin.filename)

        cmd.run(None)

        self.assertEqual(blame.shown_revision(cmd), self.previous)
        self.assertEqual(cmd.file_path, self.worktree_path)
        verify(self.view).run_command("gs_blame_refresh", {"scroll_to": (2, None)})
        blame.gs_blame_return_to_newer_commit(self.view).run(None)
        self.assertEqual(blame.shown_revision(cmd), self.shown)

    def test_previous_from_worktree_blame_starts_at_head_without_resolving_it(self):
        cmd = blame.gs_blame_open_previous_commit(self.view)
        blame.set_shown_revision(self.view, None)
        when(blame.revision_nav.history_for(self.view)).recent_revision(self.worktree_path).thenReturn(self.shown)
        when(cmd).reverse_find_matching_lineno_between_files(self.shown, (None, self.worktree_path), 8).thenReturn(5)
        when(cmd).git(...).thenRaise(AssertionError("unexpected Git lookup"))

        cmd.run(None)

        self.assertEqual(blame.shown_revision(cmd), self.shown)
        verify(self.view).run_command("gs_blame_refresh", {"scroll_to": (5, None)})

    def test_focus_worktree_line_in_same_file_uses_only_porcelain_coordinates(self):
        cmd = blame.gs_blame_focus_commit(self.view)
        blame.set_shown_revision(self.view, None)
        blame.remember_navigation_info(self.view, blame.NavigationInfo(0, {
            0: blame.BlameRowInfo(self.origin.commit_hash, 8, "new.py", 3)
        }))
        when(cmd).git(...).thenRaise(AssertionError("unexpected Git lookup"))

        cmd.run(None)

        self.assertEqual(blame.shown_revision(cmd), FileRevision(self.origin.commit_hash, self.worktree_path))
        verify(self.view).run_command("gs_blame_refresh", {"scroll_to": (3, None)})

    def test_focus_worktree_line_copied_from_another_file(self):
        cmd = blame.gs_blame_focus_commit(self.view)
        blame.set_shown_revision(self.view, None)
        when(cmd).check_path_from_head(self.worktree_path, self.origin.commit_hash).thenReturn(self.shown.filename)
        when(cmd).guess_worktree_path(self.origin).thenReturn(self.origin.filename)
        when(cmd).git(...).thenRaise(AssertionError("unexpected Git lookup"))

        cmd.run(None)

        self.assertEqual(blame.shown_revision(cmd), self.origin)
        self.assertEqual(cmd.file_path, self.origin.filename)
        verify(self.view).run_command("gs_blame_refresh", {"scroll_to": (3, None)})

    def test_off_branch_tip_does_not_jump_to_worktree(self):
        cmd = blame.gs_blame_open_next_commit(self.view)
        cmd.window = self.view.window()
        branch = "refs/heads/topic"
        blame.revision_nav.anchor_on_branch(self.view, branch, self.shown.commit_hash)
        when(blame.revision_nav.GitContext).resolve(branch, on_error="suppress_panel").thenReturn("123")
        when(blame.revision_nav.GitContext).next_revisions_at_tip(self.shown, "123").thenReturn({})
        when(blame.revision_nav.GitContext).resolve(branch).thenReturn("123")
        when(blame.revision_nav.GitContext).resolve("HEAD").thenReturn("456")

        cmd.run(None)

        self.assertEqual(blame.shown_revision(cmd), self.shown)
        verify(self.view, times=0).run_command("gs_blame_refresh", ...)

    def test_porcelain_captures_per_line_origin_and_preserves_it_across_reload(self):
        cmd = blame.gs_blame_refresh(self.view)
        full_hash = "a" * 40
        when(cmd).to_short_hash(full_hash).thenReturn("aaaaaaa")
        lines, _ = cmd.parse_blame([
            f"{full_hash} 4 1 2", 'filename "with\tspace.py"', "\tfirst",
            f"{full_hash} 5 2", "\tsecond",
        ])
        info = blame.NavigationInfo(0, {row: blame.blame_row_info(line) for row, line in enumerate(lines)})
        blame.remember_navigation_info(self.view, info)
        self.assertEqual(blame.restore_navigation_info(self.view).by_row[1],
                         blame.BlameRowInfo("aaaaaaa", 2, "with\tspace.py", 5))
