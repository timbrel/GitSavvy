from __future__ import annotations

import sublime
from unittesting import DeferrableTestCase

from GitSavvy.core.interfaces import blame
from GitSavvy.tests.mockito import unstub, when


class TestBlameNavigation(DeferrableTestCase):
    def setUp(self):
        self.addCleanup(unstub)
        self.view = sublime.active_window().new_file()
        self.addCleanup(self.view.close)
        self.addCleanup(blame._navigation_info_by_view_id.pop, self.view.id(), None)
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
