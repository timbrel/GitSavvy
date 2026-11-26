from pathlib import Path
import subprocess

import sublime
from unittesting import DeferrableTestCase

from GitSavvy.core import history_navigation as nav
from GitSavvy.core.file_history import FileRevision
from GitSavvy.tests.mockito import unstub, verify, when
from GitSavvy.tests.test_git.common import GitRepoTestCase, startupinfo


class TestHistoryNavigation(DeferrableTestCase):
    def view(self, path, repo="/repo"):
        view = sublime.active_window().new_file()
        view.set_scratch(True)
        view.settings().set("is_widget", True)  # No repository refreshes on these synthetic views.
        self.addCleanup(view.close)
        self.addCleanup(nav.close_navigation, view)
        view.settings().set("git_savvy.repo_path", repo)
        view.settings().set("git_savvy.file_path", path)
        return view

    def test_siblings_share_topology_but_not_different_file_walks_or_line_undo(self):
        source = self.view("/repo/new")
        other = self.view("/repo/copy")
        same = self.view("/repo/new")
        nav.inherit_navigation(None, source, "C")
        walk = nav.trail_for(source)
        old, new = FileRevision("A", "/repo/old"), FileRevision("C", "/repo/new")
        walk.remember_commits("C", {"B": "C"})
        walk.remember_revisions("/repo/new", new, {old: new})
        source.settings().set("git_savvy.line_change_navigation", [{"from_commit": "B"}])

        nav.inherit_navigation(source, other, "B")
        nav.inherit_navigation(source, same, "C")
        self.assertEqual(nav.trail_for(other).next_commit("B"), "C")
        self.assertIsNone(nav.trail_for(other).next_revision("/repo/copy", old))
        self.assertEqual(nav.trail_for(same).next_revision("/repo/new", old), new)
        self.assertFalse(same.settings().has("git_savvy.line_change_navigation"))

        # Restore just the destination, using its settings without a source view.
        nav.close_navigation(same)
        restored = nav.navigation_for(same)
        self.assertIsNot(nav.trail_for(same), walk)
        self.assertEqual(restored.anchor, "C")
        self.assertEqual(nav.trail_for(same).previous_commit("C"), "B")
        self.assertEqual(nav.trail_for(same).previous_revision("/repo/new", new), old)

    def test_explicit_branch_reanchors_only_one_view(self):
        source, sibling = self.view(None), self.view(None)
        nav.anchor_on_branch(source, "topic", "C")
        walk = nav.navigation_for(source)
        nav.trail_for(source).remember_commits("C", {"B": "C"})
        self.addCleanup(unstub)
        when(walk.pages).inherit(source, sibling)
        when(walk.pages).release(...)
        when(walk.pages).close()
        nav.inherit_navigation(source, sibling, "B")
        verify(walk.pages).inherit(source, sibling)

        nav.anchor_on_branch(source, "main", "B")
        self.assertEqual(nav.navigation_for(source).anchor, "B")
        self.assertIsNone(nav.trail_for(source).next_commit("B"))
        self.assertEqual(nav.navigation_for(sibling).branch, "topic")
        self.assertEqual(nav.trail_for(sibling).next_commit("B"), "C")
        verify(walk.pages).release(source)
        verify(walk.pages, times=0).close()
        nav.close_navigation(sibling)
        verify(walk.pages).release(sibling)
        verify(walk.pages, times=1).close()

    def test_converging_walks_keep_their_own_neighbors_even_for_the_same_file(self):
        path = "/repo/one"
        merged, independent = self.view(path), self.view(path)
        nav.inherit_navigation(None, merged, "tip")
        tip, right, left, root = (FileRevision(c, path) for c in ("tip", "right", "left", "root"))
        first = nav.trail_for(merged)
        first.remember_revisions(path, tip, {right: tip})
        first.remember_commits("tip", {"right": "tip"})
        nav.inherit_navigation(merged, independent, "unrelated")
        second = nav.trail_for(independent)
        self.assertIsNone(second.next_revision(path, right))
        self.assertIsNone(second.next_commit("right"))

        second.remember_revisions(path, right, {root: right})
        second.remember_commits("right", {"root": "right"})
        first.remember_revisions(path, right, {left: right})
        first.remember_commits("right", {"left": "right"})
        self.assertEqual(first.previous_revision(path, right), left)
        self.assertEqual(second.previous_revision(path, right), root)
        self.assertEqual(first.previous_commit("right"), "left")
        self.assertEqual(second.previous_commit("right"), "root")

        nav.inherit_navigation(merged, independent, "right")
        reopened = nav.trail_for(independent)
        self.assertEqual(reopened.previous_revision(path, right), left)
        self.assertEqual(reopened.previous_commit("right"), "left")
        self.assertIsNot(reopened, first)

    def test_reuse_only_inherits_from_a_historical_view_in_the_same_repo(self):
        target = self.view(None)
        nav.inherit_navigation(None, target, "B")
        original = nav.navigation_for(target)
        nav.inherit_navigation(self.view(None), target, "B")
        other_repo = self.view(None, repo="/elsewhere")
        nav.anchor_on_branch(other_repo, "topic", "C")
        nav.inherit_navigation(other_repo, target, "B")
        self.assertIs(nav.navigation_for(target), original)
        self.assertEqual(original.anchor, "B")
        self.assertIsNone(original.branch)


class TestInvestigationAcrossViews(GitRepoTestCase):
    def test_patch_revision_inline_and_blame_follow_the_entry_branch_as_it_advances(self):
        def git(*args):
            return subprocess.check_output(
                ["git", *args], cwd=self._temp_dir, startupinfo=startupinfo, text=True
            ).strip()

        def change(text):
            path.write_text(text + "\n")
            git("add", path.name)
            git("commit", "-qm", text)
            return git("rev-parse", "--short", "HEAD")

        path = Path(self._temp_dir, "investigation.txt")
        main = git("branch", "--show-current")
        change("A")
        b = change("B")
        git("switch", "-qc", "investigation")
        c = change("C")
        git("switch", "-q", main)

        self.window.run_command("gs_show_commit", {"commit_hash": c})
        patch = self.window.active_view()
        self.addCleanup(patch.close)
        patch.run_command("gs_show_commit_open_previous_commit")
        self.assertEqual(patch.settings().get("git_savvy.show_commit_view.commit"), b)
        hit = patch.find("+B", 0, sublime.LITERAL)
        self.assertFalse(hit.empty())
        patch.sel().clear()
        patch.sel().add(hit.begin())
        patch.run_command("gs_diff_open_hunk_at_target_revision")
        revision = self.window.active_view()
        self.addCleanup(revision.close)
        self.assertEqual(revision.settings().get("git_savvy.show_file_at_commit_view.commit"), b)
        self.window.run_command("gs_inline_diff")
        inline = self.window.active_view()
        self.addCleanup(inline.close)
        self.window.focus_view(revision)
        revision.run_command("gs_show_file_at_commit_open_blame")
        blame = self.window.active_view()
        self.addCleanup(blame.close)

        for view in (revision, inline, blame):
            self.assertIs(nav.navigation_for(view), nav.navigation_for(patch))
            self.assertEqual(nav.navigation_for(view).anchor, c)
        yield lambda: b in blame.name()
        patch.close()
        self.window.focus_view(inline)
        inline.run_command("gs_inline_diff_next_commit")
        self.assertEqual(inline.settings().get("git_savvy.inline_diff_view.target_commit"), c)
        self.assertEqual(blame.settings().get("git_savvy.commit_hash"), b)
        self.assertEqual(revision.settings().get("git_savvy.show_file_at_commit_view.commit"), b)

        git("switch", "-q", "investigation")
        d = change("D")
        git("switch", "-q", main)
        inline.run_command("gs_inline_diff_next_commit")
        self.assertEqual(inline.settings().get("git_savvy.inline_diff_view.target_commit"), d)
