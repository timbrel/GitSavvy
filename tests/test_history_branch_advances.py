from pathlib import Path
import subprocess

import sublime

from GitSavvy.core.interfaces.show_file_at_commit import current_revision
from GitSavvy.tests.test_git.common import GitRepoTestCase, startupinfo


class TestFollowingAReviewedBranch(GitRepoTestCase):
    def test_file_opened_from_previous_commit_can_follow_a_later_branch_tip(self):
        # Both branches contain the file change. Choosing a branch from that
        # change alone would prefer master, the current checkout.
        path = Path(self._temp_dir, "notes")
        path.write_text("first\n")
        self.git("add", "notes")
        self.git("commit", "-qm", "Start notes")
        path.write_text("first\nreview this\n")
        self.git("commit", "-qam", "Edit notes")
        change = self.git("rev-parse", "--short", "HEAD")
        self.git("switch", "-qc", "topic")
        self.git("commit", "--allow-empty", "-qm", "Review starts here")
        anchor = self.git("rev-parse", "--short", "HEAD")
        self.git("switch", "-q", "master")
        path.write_text("wrong branch\n")
        self.git("commit", "-qam", "Unrelated direction on master")

        self.window.run_command("gs_show_commit", {"commit_hash": anchor, "branch_hint": "refs/heads/topic"})
        source = self.window.active_view()
        source.run_command("gs_show_commit_open_previous_commit")
        self.assertEqual(source.settings().get("git_savvy.show_commit_view.commit"), change)
        hunk = source.find("+review this", 0, sublime.LITERAL)
        self.assertFalse(hunk.empty())
        source.sel().clear()
        source.sel().add(sublime.Region(hunk.begin()))
        source.run_command("gs_diff_open_hunk_at_target_revision")
        yield lambda: self.window.active_view().settings().get("git_savvy.show_file_at_commit_view")
        revision = self.window.active_view()
        self.assertEqual(current_revision(revision).commit_hash, change)
        source.close()

        # The source tab is gone and the branch tip recorded at open never
        # changed notes. Only a live lookup on topic can find this revision.
        self.git("switch", "-q", "topic")
        path.write_text("new topic tip\n")
        self.git("commit", "-qam", "Continue the review")
        new_tip = self.git("rev-parse", "--short", "HEAD")
        self.git("switch", "-q", "master")
        revision.run_command("gs_show_file_at_commit_open_next_commit")
        yield lambda: current_revision(revision).commit_hash != change
        self.assertEqual(current_revision(revision).commit_hash, new_tip)
        self.assertEqual(revision.substr(sublime.Region(0, revision.size())), "new topic tip\n")

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self._temp_dir, startupinfo=startupinfo, text=True
        ).strip()
