from pathlib import Path
import subprocess

import sublime

from GitSavvy.core.settings import app_settings
from GitSavvy.tests.test_git.common import GitRepoTestCase, startupinfo


class TestHistoricalInlineDiff(GitRepoTestCase):
    def test_patch_and_revision_open_the_same_change_before_a_rename(self):
        old = Path(self._temp_dir, "old.txt")
        old.write_text("base line\n")
        self.git("add", "old.txt")
        self.git("commit", "-m", "Add old.txt")
        old.write_text("target line\n")
        self.git("commit", "-am", "Edit old.txt")
        edit = self.git("rev-parse", "--short", "HEAD")
        self.git("mv", "old.txt", "new.txt")
        self.git("commit", "-m", "Rename old.txt to new.txt")
        new = Path(self._temp_dir, "new.txt")
        new.write_text("worktree only\n")
        self.addCleanup(self.git, "restore", "new.txt")

        self.window.run_command("gs_show_commit", {"commit_hash": edit})
        patch = self.window.active_view()
        self.addCleanup(patch.close)
        line = patch.find("+target line", 0, sublime.LITERAL)
        self.assertFalse(line.empty())
        patch.sel().clear()
        patch.sel().add(sublime.Region(line.begin()))
        first_view = None
        for from_revision in (False, True):
            self.window.focus_view(patch)
            if from_revision:
                patch.run_command("gs_diff_open_hunk_at_target_revision")
                self.addCleanup(self.window.active_view().close)
            self.window.run_command("gs_inline_diff")
            view = self.window.active_view()
            if first_view is None:
                self.addCleanup(view.close)
                first_view = view
            else:
                self.assertEqual(view, first_view)
            self.assertEqual(view.settings().get("git_savvy.file_path"), str(new))
            self.assertEqual(self.contents(view), "base line\ntarget line\n")
            view.run_command("gs_inline_diff_refresh")
            self.assertEqual(self.contents(view), "base line\ntarget line\n")
            view.run_command("gs_inline_diff_next_commit")  # pure rename
            self.assertEqual(self.contents(view), "target line\n")
            view.run_command("gs_inline_diff_previous_commit")
            self.assertEqual(self.contents(view), "base line\ntarget line\n")
            view.run_command("gs_inline_diff_previous_commit")  # initial change
            self.assertEqual(self.contents(view), "base line\n")
            view.run_command("gs_inline_diff_next_commit")
            self.assertEqual(self.contents(view), "base line\ntarget line\n")

    def test_forward_step_maps_the_cursor_with_the_displayed_whitespace_policy(self):
        setting = "inline_diff_ignore_eol_whitespaces"
        self.addCleanup(app_settings.set, setting, app_settings.get(setting))
        app_settings.set(setting, True)
        path = Path(self._temp_dir, "spaces.txt")
        path.write_text("first\nlast\n")
        self.git("add", path.name)
        self.git("commit", "-m", "Add two lines")
        initial = self.git("rev-parse", "--short", "HEAD")
        path.write_text("first  \ninserted\nlast\n")
        self.git("commit", "-am", "Insert a line and add trailing spaces")
        self.window.run_command("gs_inline_diff_open", {
            "repo_path": self._temp_dir, "file_path": str(path), "target_commit": initial,
            "target_path": str(path), "syntax": "Packages/Text/Plain text.tmLanguage"
        })
        view = self.window.active_view()
        self.addCleanup(view.close)
        view.sel().clear()
        view.sel().add(view.text_point(1, 2))
        view.run_command("gs_inline_diff_next_commit")
        self.assertEqual(self.contents(view), "first\ninserted\nlast\n")
        self.assertEqual(view.rowcol(view.sel()[0].b), (2, 2))

    def test_return_from_history_to_staged_diff(self):
        path = Path(self._temp_dir, "stage.txt")
        path.write_text("committed\n")
        self.git("add", "stage.txt")
        self.git("commit", "-m", "Add stage.txt")
        path.write_text("staged\n")
        self.git("add", "stage.txt")
        path.write_text("unstaged\n")
        self.addCleanup(self.git, "restore", "--staged", "--worktree", "stage.txt")
        self.window.run_command("gs_inline_diff_open", {
            "repo_path": self._temp_dir, "file_path": str(path), "cached": True,
            "syntax": "Packages/Text/Plain text.tmLanguage"
        })
        view = self.window.active_view()
        self.addCleanup(view.close)
        self.assertEqual(self.contents(view), "committed\nstaged\n")
        view.run_command("gs_inline_diff_previous_commit")
        self.assertEqual(self.contents(view), "committed\n")
        view.run_command("gs_inline_diff_next_commit")
        self.assertEqual(self.contents(view), "committed\nstaged\n")

    def test_range_patch_keeps_both_names_and_the_selected_base(self):
        path = Path(self._temp_dir, "before.txt")
        path.write_text("same\nsame\nremoved\n")
        self.git("add", "before.txt")
        self.git("commit", "-m", "Add before.txt")
        base = self.git("rev-parse", "--short", "HEAD")
        self.git("switch", "-qc", "range-left")
        path.write_text("left branch only\n")
        self.git("commit", "-am", "Change the left side after the fork")
        self.git("switch", "-q", "-")
        self.git("mv", "before.txt", "after.txt")
        self.git("commit", "-m", "Rename before.txt")
        Path(self._temp_dir, "after.txt").write_text("same\nsame\nadded\n")
        self.git("commit", "-am", "Modify after.txt")
        self.window.run_command("gs_diff", {"base_commit": "range-left...HEAD"})
        patch = self.window.active_view()
        self.addCleanup(patch.close)
        yield lambda: not patch.find("+added", 0, sublime.LITERAL).empty()
        patch.sel().clear()
        patch.sel().add(sublime.Region(patch.find("+added", 0, sublime.LITERAL).begin()))
        self.window.run_command("gs_inline_diff")
        view = self.window.active_view()
        self.addCleanup(view.close)
        self.assertTrue(view.settings().get("git_savvy.inline_diff_view"))
        self.assertEqual(view.settings().get("git_savvy.inline_diff_view.base_commit"), base)
        self.assertEqual(self.contents(view), "same\nsame\nremoved\nadded\n")

    def test_added_file_in_range_has_no_base_blob(self):
        base = self.git("rev-parse", "--short", "HEAD")
        path = Path(self._temp_dir, "addition.txt")
        path.write_text("added to range\n")
        self.git("add", path.name)
        self.git("commit", "-m", "Add file after selected base")
        self.window.run_command("gs_diff", {
            "base_commit": base, "target_commit": "HEAD", "file_path": str(path)
        })
        patch = self.window.active_view()
        self.addCleanup(patch.close)
        yield lambda: not patch.find("+added to range", 0, sublime.LITERAL).empty()
        patch.sel().clear()
        patch.sel().add(sublime.Region(0))
        self.window.run_command("gs_inline_diff")
        self.assertEqual(self.window.active_view(), patch)

        patch.sel().clear()
        patch.sel().add(patch.find("+added to range", 0, sublime.LITERAL).begin())
        self.window.run_command("gs_inline_diff")
        view = self.window.active_view()
        self.addCleanup(view.close)
        self.assertEqual(view.settings().get("git_savvy.inline_diff_view.base_commit"), base)
        self.assertIsNone(view.settings().get("git_savvy.inline_diff_view.base_path"))
        self.assertEqual(self.contents(view), "added to range\n")

    def test_initial_revision_compares_the_committed_file_to_empty(self):
        root = self.git("rev-list", "--max-parents=0", "HEAD")
        path = Path(self._temp_dir, "README.md")
        path.write_text("not the committed README")
        self.addCleanup(self.git, "restore", "README.md")
        self.window.run_command("gs_inline_diff_open", {
            "repo_path": self._temp_dir, "file_path": str(path),
            "syntax": "Packages/Text/Plain text.tmLanguage", "target_commit": root
        })
        view = self.window.active_view()
        self.addCleanup(view.close)
        self.assertIn("README", self.contents(view))
        self.assertNotIn("not the committed", self.contents(view))
        self.assertIn("initial version", view.name())

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self._temp_dir, startupinfo=startupinfo, text=True
        ).strip()

    def contents(self, view):
        return view.substr(sublime.Region(0, view.size()))
