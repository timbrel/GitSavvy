from unittesting import DeferrableTestCase

from GitSavvy.core import settings
from GitSavvy.core.settings import (
    ProjectFileChanges,
    ProjectSettings,
    app_settings,
    color_setting,
    read_default_settings,
)
from GitSavvy.tests.mockito import mock, unstub, verify, when


class TestReadDefaultSettings(DeferrableTestCase):
    def test_reads_shipped_settings(self) -> None:
        settings = read_default_settings()

        self.assertEqual(
            settings["default_colors"]["log_graph"]["commit_dot"]["background"],
            "scope(string.other.issue.git-savvy)"
        )


class TestAppSettingsSnapshot(DeferrableTestCase):
    def test_bulk_read_populates_cache_until_invalidated(self):
        self.addCleanup(unstub)
        backing = mock()
        when(settings.sublime).load_settings(...).thenReturn(backing)
        app = settings._AppSettings()
        when(backing).get("first").thenReturn(1)
        when(backing).to_dict().thenReturn({"first": 1, "other": 2})

        self.assertEqual(app.get("first"), 1)
        snapshot = app.snapshot()
        self.assertEqual(app.get("other"), 2)
        self.assertEqual(app.get("absent", 3), 3)
        self.assertEqual(app.snapshot(), {"first": 1, "other": 2})
        verify(backing, times=1).to_dict()
        verify(backing, times=0).get("other")
        verify(backing, times=0).get("absent")

        app._on_update()
        when(backing).to_dict().thenReturn({"other": 4})
        self.assertEqual(app.snapshot(), {"other": 4})
        self.assertEqual(snapshot, {"first": 1, "other": 2})


class TestProjectSettings(DeferrableTestCase):
    def tearDown(self) -> None:
        unstub()

    def test_returns_one_instance_per_window(self) -> None:
        window = Window({})

        self.assertIs(ProjectSettings(window), ProjectSettings(window))
        self.assertIsNot(ProjectSettings(window), ProjectSettings(Window({})))

    def test_prefers_project_value(self) -> None:
        window = Window({"settings": {"GitSavvy": {"git_path": "project-git"}}})

        self.assertEqual(ProjectSettings(window).get("git_path"), "project-git")

    def test_falls_back_to_app_value(self) -> None:
        window = Window({})
        when(app_settings).get("git_path", None).thenReturn("app-git")

        self.assertEqual(ProjectSettings(window).get("git_path"), "app-git")

    def test_forgets_instance_after_window_closes(self) -> None:
        window = Window({})
        project_settings = ProjectSettings(window)
        queued = []
        when(settings.sublime).set_timeout(...).thenAnswer(queued.append)

        ProjectFileChanges().on_pre_close_window(window)

        self.assertIs(ProjectSettings(window), project_settings)
        queued.pop()()
        self.assertIsNot(ProjectSettings(window), project_settings)


class TestColorSetting(DeferrableTestCase):
    def setUp(self) -> None:
        app_colors = {
            "log_graph": {
                "commit_dot_background": "#eee",
                "commit_dot_foreground": "",
            }
        }
        default_settings = {
            "log_graph": {
                "commit_dot": {"background": "#991", "foreground": "#9911"},
                "path": {"background": "#99991109"},
            }
        }

        when(app_settings).get("colors", {}).thenReturn(app_colors)
        when(settings).read_default_settings().thenReturn({"default_colors": default_settings})

    def tearDown(self) -> None:
        unstub()

    def test_named_property_wins_over_wildcard(self) -> None:
        when(app_settings).get("colors", {}).thenReturn({
            "*": {"log_graph": {"commit_dot_background": "#abc"}},
            "One Dark (SL)": {"log_graph": {"commit_dot_background": "#123"}},
        })

        self.assertEqual(
            color_setting("One Dark (SL)", "log_graph", "commit_dot", "background"),
            "#123"
        )
        self.assertEqual(
            color_setting("Other", "log_graph", "commit_dot", "background"),
            "#abc"
        )

    def test_shared_role_overrides_and_legacy_multiselect_keys(self) -> None:
        when(app_settings).get("colors", {}).thenReturn({
            "*": {
                "*": {"multiselect": {"foreground": "#111", "background": "#222"}},
                "diff": {"multiselect_foreground": "#abc"},
                "dashboard": {
                    "multiselect_background": "#ddd",
                    "multiselect": {"foreground": None},
                },
            },
            "Mariana": {"*": {"multiselect": {"background": "#fff"}}},
        })

        self.assertEqual(
            color_setting("Example", "diff", "multiselect", "foreground"),
            "#111"
        )
        self.assertEqual(
            color_setting("Example", "diff", "multiselect", "background"),
            "#abc"
        )
        self.assertEqual(
            color_setting("Example", "dashboard", "multiselect", "foreground"),
            None
        )
        self.assertEqual(
            color_setting("Mariana", "diff", "multiselect", "background"),
            "#fff"
        )

    def test_foreground_shorthand_over_a_null_or_inherited_role(self) -> None:
        when(app_settings).get("colors", {}).thenReturn({
            "*": {"log_graph": {"commit_dot": None}},
            "Example": {"log_graph": {"commit_dot": "#abc", "path": "#def"}},
        })

        self.assertEqual(color_setting("Example", "log_graph", "commit_dot", "foreground"), "#abc")
        self.assertIsNone(color_setting("Example", "log_graph", "commit_dot", "background"))
        self.assertEqual(color_setting("Example", "log_graph", "path", "foreground"), "#def")
        self.assertEqual(color_setting("Example", "log_graph", "path", "background"), "#99991109")

    def test_malformed_style_values_fall_through_to_valid_properties(self) -> None:
        when(app_settings).get("colors", {}).thenReturn({
            "Example": {"log_graph": {
                "path": {"foreground": ["#fff"], "background": False, "font_style": {}},
                "path_foreground": 123,
            }},
            "*": {"log_graph": {"path": {"foreground": "#abc"}}},
        })
        self.assertEqual(color_setting("Example", "log_graph", "path", "foreground"), "#abc")
        self.assertEqual(color_setting("Example", "log_graph", "path", "background"), "#99991109")
        self.assertIsNone(color_setting("Example", "log_graph", "path", "font_style"))

    def test_prefers_app_value(self) -> None:
        self.assertEqual(
            color_setting("Example", "log_graph", "commit_dot", "background"),
            "#eee"
        )

    def test_falls_back_to_default_value(self) -> None:
        self.assertEqual(
            color_setting("Example", "log_graph", "path", "background"),
            "#99991109"
        )

    def test_preserves_explicit_falsey_app_value(self) -> None:
        self.assertEqual(
            color_setting("Example", "log_graph", "commit_dot", "foreground"),
            ""
        )


class Window:
    # Stay clear of the ids of real windows, `ProjectSettings` caches by id.
    next_id = 1_000_000

    def __init__(self, project_data: dict) -> None:
        self._project_data = project_data
        self._id = self.next_id
        Window.next_id += 1

    def id(self) -> int:
        return self._id

    def project_data(self) -> dict:
        return self._project_data
