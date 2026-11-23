from __future__ import annotations

import os

import sublime
from unittesting import DeferrableTestCase

from GitSavvy.core.git_mixins.history import FileRevision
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

    def test_previous_shown_revision_uses_the_displayed_blob(self):
        cmd = blame.gs_blame_open_previous_commit(self.view)
        when(cmd).previous_revision(self.shown).thenReturn(self.origin)
        when(cmd).find_matching_lineno_between_files(self.shown, self.origin, 8).thenReturn(5)

        cmd.run(None)

        self.assertEqual(blame.shown_revision(cmd), self.origin)
        verify(self.view).run_command("gs_blame_refresh", {"scroll_to": (5, None)})
        when(cmd).find_matching_lineno_between_files(self.origin, self.shown, 8).thenReturn(8)
        # Retrace the rename without choosing a new branch at the fork.
        blame.open_blame_neighbor(cmd, "newer")
        self.assertEqual(blame.shown_revision(cmd), self.shown)

    def test_before_cursor_revision_uses_the_blamed_line_origin(self):
        cmd = blame.gs_blame_open_commit_before_cursor_commit(self.view)
        when(cmd).previous_revision(self.origin).thenReturn(self.previous)
        when(cmd).find_matching_lineno_between_files(self.origin, self.previous, 3).thenReturn(2)
        when(cmd).check_path_at_older_commit(self.shown, self.origin.commit_hash).thenReturn(self.origin.filename)

        cmd.run(None)

        self.assertEqual(blame.shown_revision(cmd), self.previous)
        self.assertEqual(cmd.file_path, self.worktree_path)
        verify(self.view).run_command("gs_blame_refresh", {"scroll_to": (2, None)})
        blame.gs_blame_return_to_newer_commit(self.view).run(None)
        self.assertEqual(blame.shown_revision(cmd), self.shown)

    def test_off_branch_tip_does_not_jump_to_worktree(self):
        cmd = blame.gs_blame_open_next_commit(self.view)
        cmd.window = self.view.window()
        branch = "refs/heads/topic"
        blame.revision_nav.remember_branch_hint_for(self.view, branch)
        when(cmd).next_revisions(self.shown, branch).thenReturn({})
        when(cmd).resolve(branch).thenReturn("123")
        when(cmd).resolve("HEAD").thenReturn("456")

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
