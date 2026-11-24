from unittesting import DeferrableTestCase

from GitSavvy.tests.mockito import mock, unstub, verify, when

from GitSavvy.core.interfaces import log_graph_main_actions as actions
from GitSavvy.core.interfaces.log_graph_helper import describe_graph_line


class TestGraphActionDiffTargets(DeferrableTestCase):
    def tearDown(self):
        unstub()

    def test_file_diff_uses_the_selected_hashes_not_the_menu_labels(self):
        view, window = mock(), mock()
        cmd = actions.gs_log_graph_action(window)
        when(cmd)._get_file_path(view).thenReturn("/repo/new")
        when(cmd).in_bisect().thenReturn(False)
        when(cmd).resolve_commitish(...).thenRaise(AssertionError("Already have the selected hashes"))
        when(cmd).check_path_from_head("/repo/new", "123abcd").thenReturn("/repo/old")
        when(cmd).check_path_from_head("/repo/new", "456abcd").thenReturn("/repo/old")
        when(window).run_command(...)

        menu = dict(cmd.actions_for_multiple_lines(view, [
            {"commit": "456abcd", "local_branches": ["topic"]},
            {"commit": "123abcd", "tags": ["v1"]},
        ]))
        menu["Diff file v1..topic"]()

        verify(window).run_command("gs_diff", {
            "in_cached_mode": False, "file_path": "/repo/old", "base_commit": "123abcd",
            "target_commit": "456abcd", "disable_stage": True
        })

    def test_next_diff_target_down_follows_dots_to_next_decoration(self):
        view = object()
        dot = mock({"pt": 0})
        next_dots = [mock({"pt": 1}), mock({"pt": 2})]
        branches = {
            "main": mock({"is_local": True}),
            "origin/main": mock({"is_local": False})
        }
        lines = {
            1: "● ac0ffee (■) Intermediate commit",
            2: "● baddad (origin/main, main ■) Branch commit"
        }
        self.assertEqual(
            {
                "commit": "baddad",
                "branches": ["origin/main", "main"],
                "local_branches": ["main"]
            },
            describe_graph_line(lines[2], branches)
        )
        when(actions).follow_dots(dot, forward=True).thenReturn(iter(next_dots))
        when(actions).line_from_pt(view, 1).thenReturn(mock({"text": lines[1]}))
        when(actions).line_from_pt(view, 2).thenReturn(mock({"text": lines[2]}))

        self.assertEqual(("main", "baddad"), actions.next_diff_target_down(view, dot, branches))

    def test_next_diff_target_down_stops_at_limit(self):
        view = object()
        dot = mock({"pt": 0})
        next_dots = [mock({"pt": 1}), mock({"pt": 2})]
        lines = {
            1: "● ac0ffee Intermediate commit",
            2: "● baddad (tag: too-far) Tagged commit"
        }
        when(actions).follow_dots(dot, forward=True).thenReturn(iter(next_dots))
        when(actions).line_from_pt(view, 1).thenReturn(mock({"text": lines[1]}))

        self.assertEqual(None, actions.next_diff_target_down(view, dot, {}, limit=1))
