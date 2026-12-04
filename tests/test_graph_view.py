import os
from types import SimpleNamespace

import sublime

from unittesting import DeferrableTestCase, expectedFailure
from GitSavvy.tests.parameterized import parameterized as p
from GitSavvy.tests.mockito import spy2, unstub, verify, when

from GitSavvy.core import app_state, store
from GitSavvy.core.interfaces.log_graph import (

    gs_log_graph_open_commit,
    navigate_to_symbol,
    GitCommand
)
from GitSavvy.core.interfaces.log_graph_colorize import colorize_fixups
from GitSavvy.core.interfaces.log_graph_helper import extract_commit_hash
from GitSavvy.core.interfaces.log_graph_walk import Char
from GitSavvy.core.interfaces.log_graph_renderer import branch_from_decoration, gs_log_graph_refresh
from GitSavvy.core.interfaces.show_commit_info import gs_show_commit_info
from GitSavvy.core.git_mixins.status import WorkingDirState
from GitSavvy.core.settings import app_settings


RUNNING_ON_LINUX = os.environ.get('RUNNER_OS') == 'Linux'
expectedFailureOnGithubLinux = expectedFailure if RUNNING_ON_LINUX else lambda f: f


if os.name == 'nt':
    # On Windows, `find_all_results` returns pseudo linux paths
    # E.g. `/C/not/here/README.md`
    def cleanup_fpath(fpath):
        return fpath[2:]
else:
    def cleanup_fpath(fpath):
        return fpath


THIS_DIRNAME = os.path.dirname(os.path.realpath(__file__))
COMMIT_1 = 'This is commit fec0aca'
COMMIT_2 = 'This is commit f461ea1'
CLEAN_WORKING_DIR = WorkingDirState([], [], [], [])


class TestGraphAutosquash(DeferrableTestCase):
    def test_amend_and_target_highlight_each_other(self):
        view = sublime.active_window().new_file()
        view.set_scratch(True)
        self.addCleanup(view.close)
        view.assign_syntax("Packages/GitSavvy/syntax/graph.sublime-syntax")
        view.run_command("append", {"characters": (
            "\n  REPO: test\n\n"
            "● 3333333 amend! Original sub..\n"
            "● 2222222 Unrelated\n"
            "● 1111111 Original subject\n"
        )})

        amend = view.text_point(3, 0)
        target = view.text_point(5, 0)
        for selected, matching in [(amend, target), (target, amend)]:
            view.sel().clear()
            view.sel().add(sublime.Region(selected))
            colorize_fixups(view)
            self.assertEqual(view.get_regions("gs_log_graph_follow_fixups"), [
                sublime.Region(matching, matching + 1)
            ])


class TestGraphBranchHint(DeferrableTestCase):
    def test_git_decorations_supply_branch_tips_or_head_but_not_tags(self):
        self.assertEqual(branch_from_decoration("origin/pr, pr"), "pr")
        self.assertEqual(branch_from_decoration("HEAD -> topic, tag: release"), "topic")
        self.assertEqual(branch_from_decoration("HEAD, tag: release"), "HEAD")
        self.assertIsNone(branch_from_decoration("tag: release, refs/stash"))

    def test_follow_stacked_branches_to_the_last_tip_without_crossing_a_fork(self):
        view = sublime.active_window().new_file()
        view.set_scratch(True)
        self.addCleanup(view.close)
        self.addCleanup(unstub)
        view.run_command("append", {"characters": (
            "● ecc60077 (other) Another branch\n"
            "| ● 7b027bd1 (pr) PR tip\n"
            "● | e5837527 Unrelated but closer in the view\n"
            "| ● 0ce22410 (pr-base) First branch in the stack\n"
            "| ● 5bbc6f7a Selected\n"
            "|/\n"
            "● b8dd17c6 (base) Decorated fork\n"
        )})
        view.settings().set("git_savvy.log_graph_view.all_branches", True)
        cmd = gs_log_graph_open_commit(view)
        view.settings().set("git_savvy.log_graph_view.drawn_branch_tips", {
            "ecc60077": "other", "7b027bd1": "pr", "0ce22410": "pr-base", "b8dd17c6": "base",
        })
        when(cmd).current_state().thenReturn({})  # No branch listing needed, even on a cold open.
        self.assertEqual(cmd.branch_hint(Char(view, view.text_point(4, 2))), "pr")
        self.assertEqual(cmd.branch_hint(Char(view, view.text_point(3, 2))), "pr")
        self.assertEqual(cmd.branch_hint(Char(view, view.text_point(1, 2))), "pr")
        self.assertIsNone(cmd.branch_hint(Char(view, view.text_point(6, 0))))

    def test_collapsed_lanes_do_not_connect_unrelated_dots_in_the_same_column(self):
        view = sublime.active_window().new_file()
        view.set_scratch(True)
        self.addCleanup(view.close)
        self.addCleanup(unstub)
        view.run_command("append", {"characters": (
            ".. ● 1bd90415de Other commit\n"
            ".. ● bc5a5b0a76 (HEAD -> graph-indent-right-lanes) Selected\n"
            ".. ● e9b5720bef Another commit\n"
        )})
        view.settings().set("git_savvy.log_graph_view.drawn_branch_tips", {"bc5a5b0a76": "graph-indent-right-lanes"})
        cmd = gs_log_graph_open_commit(view)
        when(cmd).current_state().thenReturn({})
        self.assertEqual(cmd.branch_hint(Char(view, view.text_point(1, 3))), "graph-indent-right-lanes")
        self.assertIsNone(cmd.branch_hint(Char(view, view.text_point(2, 3))))

    def test_long_lane_only_uses_its_endpoint(self):
        view = sublime.active_window().new_file()
        view.set_scratch(True)
        self.addCleanup(view.close)
        self.addCleanup(unstub)
        view.run_command("append", {"characters": "".join(f"● {i:08x} commit\n" for i in range(101))})
        cmd = gs_log_graph_open_commit(view)
        when(cmd).current_state().thenReturn({})
        start = Char(view, view.text_point(99, 0))
        key = "git_savvy.log_graph_view.drawn_branch_tips"
        view.settings().set(key, {"00000001": "mid-stack"})
        self.assertIsNone(cmd.branch_hint(start))
        view.settings().set(key, {"00000000": "HEAD", "00000001": "mid-stack"})
        self.assertEqual(cmd.branch_hint(start), "HEAD")
        self.assertIsNone(cmd.branch_hint(Char(view, view.text_point(100, 0))))

    def test_scoped_pr_graph_supplies_hint_without_walking(self):
        view = sublime.active_window().new_file()
        self.addCleanup(view.close)
        self.addCleanup(unstub)
        cmd = gs_log_graph_open_commit(view)
        pr = SimpleNamespace(canonical_name="origin/pr", is_remote=True, active=False)
        when(cmd).current_state().thenReturn({"branches": [pr]})
        settings = view.settings()
        settings.set("git_savvy.log_graph_view.branches", ["origin/pr"])
        self.assertEqual(cmd.branch_hint(None), "refs/remotes/origin/pr")
        settings.set("git_savvy.log_graph_view.branch_upstreams", ["main"])
        self.assertIsNone(cmd.branch_hint(None))
        settings.erase("git_savvy.log_graph_view.branch_upstreams")
        settings.set("git_savvy.log_graph_view.all_branches", True)
        self.assertIsNone(cmd.branch_hint(None))


def fixture(name):
    with open(os.path.join(THIS_DIRNAME, 'fixtures', name)) as f:
        return f.read()


EXTRACT_COMMIT_HASH_FIXTURE = r"""
* 1948764 (HEAD -> master) f
| *-.   3fe5938 (master_merge) Merge branches 'one' and 'two' into master_merge
| |\ \
|/ / /
| | * 0a8f459 (two) ccc
| | * 2084353 c
| | * 006bcdd c
* | | f8ceeb0 d
| |/
|/|
| | *   9b42732 (refs/stash) On one: a
| | |\
| |/ /
| | * c12cffd index on one: c3bba58 bb
| |/
| * c3bba58 (one) bb
| * 18fd299 aa
|/
* fe67af3 b
* 5e42cd1 a
● | |   3c2e064 (tag: 2.17.4) Merge pull request #983 from divmain/release/2.17.4          (6 months ago) <Randy Lai>
|\ \ \
| ● \ \   b0d95ed Merge pull request #988 from divmain/help_text               (6 months ago) <Simon>
| |\ \ \
| | ● | | f950461 Fix: help_text will be stripped                              (6 months ago) <Randy Lai>
| | | ● 6df205d (fork/diff-view-refreshes, diff-view-refreshes) Expect failures on Linux Travis
""".strip().split('\n')
HASHES = r"""
1948764
3fe5938


0a8f459
2084353
006bcdd
f8ceeb0


9b42732


c12cffd

c3bba58
18fd299

fe67af3
5e42cd1
3c2e064

b0d95ed

f950461
6df205d
""".strip().split('\n')


class TestGraphViewCommitHashExtraction(DeferrableTestCase):
    @p.expand(list(zip(EXTRACT_COMMIT_HASH_FIXTURE, HASHES)))
    def test_extract_commit_hash_from_line(self, line, expected):
        actual = extract_commit_hash(line)
        self.assertEqual(actual, expected)


class TestGraphViewInteractionWithCommitInfoPanel(DeferrableTestCase):
    @classmethod
    def setUpClass(cls):
        s = sublime.load_settings("Preferences.sublime-settings")
        s.set("close_windows_when_empty", False)

    def setUp(self):
        self.window = window = self.create_new_window()
        self.create_new_view(window)

    def tearDown(self):
        unstub()

    def await_string_in_view(self, view, needle):
        yield lambda: view.find(needle, 0, sublime.LITERAL)

    def await_active_panel_to_be(self, name):
        yield lambda: self.window.active_panel() == name

    def create_new_window(self):
        sublime.run_command("new_window")
        window = sublime.active_window()
        self.addCleanup(lambda: window.run_command('close_window'))
        return window

    def create_new_view(self, window):
        view = window.new_file()
        self.addCleanup(self.close_view, view)
        return view

    def close_view(self, view):
        view.set_scratch(True)
        view.close()

    def set_app_setting(self, key, value):
        original_value = app_settings.get(key)
        app_settings.set(key, value)
        self.addCleanup(app_settings.set, key, original_value)

    def set_app_state(self, key, value, default):
        original_value = app_state.get(key, default)
        app_state.set(key, value)
        self.addCleanup(app_state.set, key, original_value)

    def register_commit_info(self, info):
        for sha1, info in info.items():
            when(gs_show_commit_info).read_commit(sha1, ...).thenReturn(info)
            when(gs_show_commit_info).to_short_hash(sha1).thenReturn(sha1)

    def create_graph_view_async(self, repo_path, log, wait_for, markers=None):
        when(gs_log_graph_refresh).read_graph(...).thenAnswer(
            lambda **kwargs: (line.replace("|", "%00") for line in log.splitlines(keepends=True))
        )
        # `GitCommand.get_repo_path` "validates" a given repo using
        # `os.path.exists`.
        spy2('os.path.exists')
        when(os.path).exists(repo_path).thenReturn(True)
        when(GitCommand).get_working_dir_status().thenReturn(CLEAN_WORKING_DIR)
        when(gs_log_graph_refresh).get_worktrees().thenRaise(AssertionError("Unexpected Git query"))
        when(gs_log_graph_refresh).get_worktree_locations().thenReturn([])
        when(gs_log_graph_refresh).get_branches().thenRaise(AssertionError("Unexpected branch query"))
        if markers is not None:
            when(gs_log_graph_refresh).get_worktree_markers().thenReturn(markers)
        self.window.run_command('gs_graph', {'repo_path': repo_path})
        yield lambda: self.window.active_view().settings().get('git_savvy.log_graph_view') is True
        log_view = self.window.active_view()
        yield from self.await_string_in_view(log_view, wait_for)

        return log_view

    def setup_graph_view_async(self, show_commit_info_setting=True):
        REPO_PATH = '/not/there'
        LOG = fixture('log_graph_1.txt')

        self.set_app_state(
            'graph_show_more_commit_info',
            show_commit_info_setting,
            default=True
        )
        self.set_app_setting('git_status_in_status_bar', False)
        self.register_commit_info({
            'fec0aca': COMMIT_1,
            'f461ea1': COMMIT_2
        })

        log_view = yield from self.create_graph_view_async(
            REPO_PATH, LOG, wait_for='57b00b1'
        )
        if show_commit_info_setting:
            yield from self.await_active_panel_to_be('output.show_commit_info')

        return log_view

    def test_all_highlight_updates_when_header_text_does_not_change(self):
        view = yield from self.setup_graph_view_async(show_commit_info_setting=False)
        prelude_region = view.find_by_selector("meta.prelude.git_savvy.graph")[0]
        header = view.substr(prelude_region)
        self.assertEqual(view.get_regions("gs_log_graph.all"), [])

        view.run_command("gs_log_graph_toggle_all_setting")
        yield lambda: bool(view.get_regions("gs_log_graph.all"))
        self.assertEqual([view.substr(r) for r in view.get_regions("gs_log_graph.all")], ["all"])
        self.assertEqual(view.substr(prelude_region), header)

        view.run_command("gs_log_graph_toggle_all_setting")
        yield lambda: not view.get_regions("gs_log_graph.all")
        self.assertEqual(view.substr(prelude_region), header)

    def test_all_graph_reuse_remembers_suspended_subset(self):
        view = yield from self.setup_graph_view_async(show_commit_info_setting=False)
        settings = view.settings()
        ref = 'refs/heads/worker-profiler'
        upstream = 'refs/remotes/origin/worker-profiler'
        settings.set('git_savvy.log_graph_view.branches', [ref])
        settings.set('git_savvy.log_graph_view.branch_upstreams', [upstream])
        view.run_command('gs_log_graph_toggle_all_setting')
        yield lambda: bool(view.get_regions('gs_log_graph.all'))
        self.window.run_command('gs_graph', {'repo_path': '/not/there', 'all': True})
        self.assertEqual(self.window.active_view(), view)
        view.run_command('gs_log_graph_toggle_all_setting')
        yield lambda: not view.get_regions('gs_log_graph.all')
        self.assertIn('all  worker-profiler', view.substr(sublime.Region(0, view.size())))
        self.assertEqual(settings.get('git_savvy.log_graph_view.branches'), [ref])
        self.assertEqual(settings.get('git_savvy.log_graph_view.branch_upstreams'), [upstream])

    def test_graph_without_linked_worktrees_avoids_query(self):
        yield from self.setup_graph_view_async(show_commit_info_setting=False)
        verify(gs_log_graph_refresh, times=0).get_worktrees()

    def test_graph_marks_other_worktrees(self):
        self.set_app_state('graph_show_more_commit_info', False, default=True)
        self.set_app_setting('git_status_in_status_bar', False)
        log = (
            "* fec0aca|HEAD -> main, feature, bookmark|Subject|Today, Author|parent\n"
            "* abcd123||Unrelated commit|Today, Author|parent\n"
            "* f461ea1|bookmark2|Subject|Today, Author|parent\n"
            "* 57b00b1||Subject|Today, Author|parent\n"
        )
        markers = ({"feature"}, {"f461ea1" + "0" * 33, "57b00b1" + "0" * 33})
        view = yield from self.create_graph_view_async(
            "/not/there", log, wait_for="57b00b1", markers=markers
        )
        text = view.substr(sublime.Region(0, view.size()))
        self.assertIn("(HEAD -> main, feature ■, bookmark)", text)
        self.assertIn("(bookmark2, ■)", text)
        self.assertIn("57b00b1 (■)", text)
        self.assertIn("abcd123 Unrelated commit", text)
        verify(gs_log_graph_refresh, times=0).get_worktrees()

    def test_multiple_detached_worktrees_each_get_a_marker(self):
        self.set_app_state('graph_show_more_commit_info', False, default=True)
        self.set_app_setting('git_status_in_status_bar', False)
        log = (
            "* fec0aca|HEAD -> main|Current|Today, Author|parent\n"
            "* f461ea1||Detached|Today, Author|\n"
        )
        view = yield from self.create_graph_view_async(
            "/not/there", log, wait_for="f461ea1",
            markers=(set(), ["f461ea1" + "0" * 33] * 2)
        )
        self.assertIn("f461ea1 (■, ■)", view.substr(sublime.Region(0, view.size())))

    @p.expand(["123456", "123456789abc", "123456789abc" + "0" * 28])
    def test_detached_markers_use_the_displayed_hash_length(self, short_hash):
        self.set_app_state('graph_show_more_commit_info', False, default=True)
        self.set_app_setting('git_status_in_status_bar', False)
        log = (
            "* fec0aca|HEAD -> main|Current|Today, Author|parent\n"
            "* {}||Detached|Today, Author|\n".format(short_hash)
        )
        view = yield from self.create_graph_view_async(
            "/not/there", log, wait_for=short_hash,
            markers=(set(), {"123456789abc" + "0" * 28})
        )
        text = view.substr(sublime.Region(0, view.size()))
        self.assertIn("{} (■)".format(short_hash), text)
        self.assertIn("⌂", text)

    def test_detached_markers_support_mixed_hash_lengths(self):
        self.set_app_state('graph_show_more_commit_info', False, default=True)
        self.set_app_setting('git_status_in_status_bar', False)
        log = (
            "* fec0aca|HEAD -> main|Current|Today, Author|parent\n"
            "* 1234567||Detached short|Today, Author|parent\n"
            "* abcdef123456||Detached long|Today, Author|parent\n"
            "* 1234568||Unrelated|Today, Author|parent\n"
            "* 8765432||Detached short again|Today, Author|parent\n"
        )
        view = yield from self.create_graph_view_async(
            "/not/there", log, wait_for="8765432",
            markers=(set(), {"1234567" + "0" * 33, "abcdef123456" + "0" * 28, "8765432" + "0" * 33})
        )
        text = view.substr(sublime.Region(0, view.size()))
        for commit in ("1234567", "abcdef123456", "8765432"):
            self.assertIn("{} (■)".format(commit), text)
        self.assertIn("1234568 Unrelated", text)

    @p.expand([(0, False, 0), (8, False, 8), (8, True, 10), (12, True, 12)])
    def test_graph_learns_lengths_when_extracting_hashes(self, cached, wide_graph, expected):
        self.set_app_state('graph_show_more_commit_info', False, default=True)
        self.set_app_setting('git_status_in_status_bar', False)
        repo_path = '/not/there'
        state = store.current_state(repo_path)
        previous = state.get('short_hash_length')
        self.addCleanup(lambda: (
            state.pop('short_hash_length', None) if previous is None
            else state.update({'short_hash_length': previous})
        ))
        state['short_hash_length'] = cached
        graph_art = '/ ' * 24 if wide_graph else ''
        log = (
            "* fec0aca|HEAD -> main|Current|Today, Author|parent\n"
            f"{graph_art}* abcdef1234||Longer hash|Today, Author|parent\n"
            "* 57b00b1||Shorter again|Today, Author|parent\n"
        )
        yield from self.create_graph_view_async(repo_path, log, wait_for='57b00b1')
        self.assertEqual(expected, state['short_hash_length'])

    def test_hidden_info_panel_after_create(self):
        yield from self.setup_graph_view_async(show_commit_info_setting=False)

        actual = self.window.active_panel()
        expected = None
        self.assertEqual(actual, expected)

    def test_if_the_user_issues_our_toggle_command_open_the_panel(self):
        yield from self.setup_graph_view_async(show_commit_info_setting=False)

        self.window.run_command('gs_log_graph_toggle_commit_info_panel')
        yield from self.await_active_panel_to_be('output.show_commit_info')

        actual = self.window.active_panel()
        expected = 'output.show_commit_info'
        self.assertEqual(actual, expected)

    def test_open_info_panel_after_create(self):
        yield from self.setup_graph_view_async()

        actual = self.window.active_panel()
        expected = 'output.show_commit_info'
        self.assertEqual(actual, expected)

    def test_info_panel_shows_first_commit_initially(self):
        yield from self.setup_graph_view_async()
        panel = self.window.find_output_panel('show_commit_info')

        yield from self.await_string_in_view(panel, COMMIT_1)

    def test_info_panel_shows_second_commit_after_navigate(self):
        log_view = yield from self.setup_graph_view_async()
        panel = self.window.find_output_panel('show_commit_info')

        log_view.run_command('gs_log_graph_navigate')
        yield from self.await_string_in_view(panel, COMMIT_2)

    def test_info_panel_shows_second_commit_after_cursor_moves(self):
        log_view = yield from self.setup_graph_view_async()
        panel = self.window.find_output_panel('show_commit_info')

        navigate_to_symbol(log_view, 'f461ea1')
        yield from self.await_string_in_view(panel, COMMIT_2)

    def test_if_the_user_issues_our_toggle_command_close_the_panel_and_keep_it(self):
        log_view = yield from self.setup_graph_view_async()

        self.window.run_command('gs_log_graph_toggle_commit_info_panel')
        actual = self.window.active_panel()
        expected = None
        self.assertEqual(actual, expected)

        # Ensure it doesn't open on navigate
        log_view.run_command('gs_log_graph_navigate')

        yield 500  # ?

        actual = self.window.active_panel()
        expected = None
        self.assertEqual(actual, expected)

    def test_if_the_user_opens_another_panel_dont_fight(self):
        window = self.window
        log_view = yield from self.setup_graph_view_async()
        active_group = window.active_group()

        window.run_command('show_panel', {'panel': 'console'})
        # We need both to get the cursor back
        window.focus_group(active_group)
        window.focus_view(log_view)
        log_view.run_command('gs_log_graph_navigate')

        yield 500  # ?

        actual = self.window.active_panel()
        expected = 'console'
        self.assertEqual(actual, expected)

    def test_if_the_user_closes_the_panel_accept_it(self):
        log_view = yield from self.setup_graph_view_async()

        self.window.run_command('hide_panel')
        log_view.run_command('gs_log_graph_navigate')

        yield 500  # ?

        actual = self.window.active_panel()
        expected = None
        self.assertEqual(actual, expected)

    def test_show_correct_info_if_user_moves_around_and_then_toggles_panel(self):
        log_view = yield from self.setup_graph_view_async()
        panel = self.window.find_output_panel('show_commit_info')
        # close panel
        self.window.run_command('gs_log_graph_toggle_commit_info_panel')

        # move around
        navigate_to_symbol(log_view, 'f461ea1')

        # show panel
        self.window.run_command('gs_log_graph_toggle_commit_info_panel')

        yield from self.await_string_in_view(panel, COMMIT_2)

    def test_show_correct_info_if_user_moves_around_and_then_opens_panel(self):
        log_view = yield from self.setup_graph_view_async()
        panel = self.window.find_output_panel('show_commit_info')
        # close panel
        self.window.run_command('gs_log_graph_toggle_commit_info_panel')

        # move around
        navigate_to_symbol(log_view, 'f461ea1')

        # show panel e.g. via mouse
        self.window.run_command('show_panel', {'panel': 'output.show_commit_info'})

        yield from self.await_string_in_view(panel, COMMIT_2)

    @expectedFailureOnGithubLinux
    def test_auto_close_panel_if_user_moves_away(self):
        view = self.create_new_view(self.window)
        yield from self.setup_graph_view_async()

        self.window.focus_view(view)

        self.assertTrue(self.window.active_panel() is None)

    def test_auto_show_panel_if_log_view_gains_focus_again(self):
        view = self.create_new_view(self.window)
        log_view = yield from self.setup_graph_view_async()

        self.window.focus_view(view)
        self.window.focus_view(log_view)

        self.assertEqual(self.window.active_panel(), 'output.show_commit_info')

    def test_do_not_hide_panel_if_it_gains_focus(self):
        yield from self.setup_graph_view_async()
        panel = self.window.find_output_panel('show_commit_info')

        self.window.focus_view(panel)

        self.assertEqual(self.window.active_panel(), 'output.show_commit_info')
