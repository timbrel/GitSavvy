from unittesting import DeferrableTestCase

from GitSavvy.core.commands.next_hunk import previous_file_version
from GitSavvy.core.git_command import GitCommand
from GitSavvy.tests.mockito import unstub, verify, when


class TestPreviousFileVersion(DeferrableTestCase):
    def setUp(self):
        self.addCleanup(unstub)
        self.cmd = GitCommand()
        self.path = "/repo/hunk-fallback.txt"
        when(self.cmd).git(...).thenRaise(AssertionError("Unexpected Git call"))
        self.log = when(self.cmd).git(
            "log", "-2", "--format=%h", "--topo-order", "--no-follow", "HEAD", "--", self.path,
            show_panel_on_error=False
        )

    def test_rechecks_head_but_reuses_unchanged_reference_content(self):
        self.log.thenReturn("aaaa111\nbbbb222\n")
        when(self.cmd).to_short_path(self.path).thenReturn("hunk-fallback.txt")
        when(self.cmd).git("show", "bbbb222:hunk-fallback.txt").thenReturn("before")

        self.assertEqual(previous_file_version(self.cmd, self.path), "before")
        # HEAD advances elsewhere: same last two changes at this path.
        self.assertEqual(previous_file_version(self.cmd, self.path), "before")
        verify(self.cmd, times=2).git("log", ...)
        verify(self.cmd, times=1).git("show", ...)

    def test_no_predecessor_at_this_path(self):
        self.log.thenReturn("").thenReturn("aaaa111\n")
        self.assertEqual(previous_file_version(self.cmd, self.path), "")
        self.assertEqual(previous_file_version(self.cmd, self.path), "")
        verify(self.cmd, times=0).git("show", ...)
