from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import tempfile

import sublime
from unittesting import DeferrableTestCase

from GitSavvy.core import theme_generator
from GitSavvy.core.interfaces import log_graph_colorize
from GitSavvy.core.settings import app_settings
from GitSavvy.core.theme_generator import ScopedStyle
from GitSavvy.core.view import replace_view_content
from GitSavvy.tests.mockito import mock, unstub, when


class TestThemeGenerator(DeferrableTestCase):
    def setUp(self) -> None:
        theme_generator.stop_watchers()
        self.provided_styles = theme_generator._provided_styles.copy()
        theme_generator._provided_styles.clear()
        self.state = {}
        when(theme_generator.app_state).get(...).thenAnswer(self.state.get)
        when(theme_generator.app_state).set(...).thenAnswer(self.state.__setitem__)
        when(app_settings).get("colors", {}).thenReturn({})
        self.view = mock()
        when(self.view).style().thenReturn({"background": "#002130"})

    def tearDown(self) -> None:
        theme_generator.stop_watchers()
        theme_generator._provided_styles.clear()
        theme_generator._provided_styles.update(self.provided_styles)
        unstub()

    def test_region_scopes_avoid_sublimes_inline_diff_atoms(self) -> None:
        # Sublime stops matching such rules once a scheme has 253+ rules.
        inline_diff_atoms = {"diff", "inserted", "deleted", "char"}
        for syntax, styles in self.provided_styles.items():
            for style in styles:
                if style.is_syntax:
                    continue
                with self.subTest(syntax=syntax, scope=style.scope):
                    atoms = set(style.scope.split(".")[1:])
                    self.assertFalse(atoms & inline_diff_atoms)

    def test_graph_and_show_commit_share_one_flash_rule(self) -> None:
        when(app_settings).get("colors", {}).thenReturn({
            "Example": {"*": {"flash": {"foreground": "#fff", "background": "#369"}}}
        })
        styles = {}
        for syntax in ("graph", "show_commit"):
            flash, = (s for s in self.provided_styles[syntax] if s.role == "flash")
            styles[syntax] = [flash]

        rendered = theme_generator.render_scheme(self.view, "Example", styles)
        rule, = sublime.decode_value(rendered)["rules"]
        self.assertEqual(rule["scope"], "git_savvy - (git_savvy - git_savvy.flash)")
        self.assertEqual(rule["foreground"], "#fff")
        self.assertEqual(rule["background"], "#369")

    def test_graph_selected_item_style_uses_its_own_colors(self) -> None:
        style = next(
            style for style in self.provided_styles["graph"]
            if style.scope == "git_savvy.graph.selected_item"
        )
        when(app_settings).get("colors", {}).thenReturn({"log_graph": {
            "selected_item_foreground": "#1f11", "selected_item_background": "#1a1"
        }})

        rendered = theme_generator.render_scheme(self.view, "Example", {"graph": [style]})
        scheme = theme_generator.sublime.decode_value(rendered)

        self.assertEqual(scheme["rules"], [{
            "name": "GitSavvy Selected Graph Item",
            "scope": "git_savvy - (git_savvy - git_savvy.graph.selected_item)",
            "foreground": "#1f11",
            "background": "#1a1"
        }])

    def test_resolves_a_scope_stack_without_interpreting_native_colors(self) -> None:
        stack = "source.python meta.function.python entity.name.function"
        when(self.view).style_for_scope(stack).thenReturn({"foreground": "#abcdef"})
        native = "color(var(accent) l(+ 10%))"
        style = marker_style()
        when(app_settings).get("colors", {}).thenReturn({
            "test": {"marker": {"foreground": f"scope({stack})", "background": native}}
        })

        rendered = theme_generator.render_scheme(self.view, "Example", {"test": [style]})
        rule, = sublime.decode_value(rendered)["rules"]
        self.assertEqual(rule["foreground"], "#abcdef")
        self.assertEqual(rule["background"], native)

    def test_sublime_adjusts_sampled_graph_colors(self):
        graph = "git-savvy.graph meta.content.git_savvy.graph meta.graph.branch-art"
        dot = graph + " keyword.graph.commit.git-savvy"
        path = graph + " punctuation.other.git-savvy.graph.graph-line"
        when(app_settings).get("colors", {}).thenReturn({"log_graph": {
            "commit_dot": {"background": f"color(scope({dot}) s(+ 25%))"},
            "path": {"foreground": f"color(scope({path}) blend(background() 50%))"},
        }})
        window = sublime.active_window()
        panel = window.create_output_panel("gs_color_modifier_test", unlisted=True)
        self.addCleanup(window.destroy_output_panel, "gs_color_modifier_test")
        with tempfile.TemporaryDirectory(dir=os.path.join(sublime.packages_path(), "User")) as directory:
            base = os.path.basename(directory)
            filename = base + ".tmTheme"
            source = f"Packages/User/{base}/{filename}"
            with open(os.path.join(directory, filename), "wb") as file:
                plistlib.dump({"settings": [
                    {"settings": {"background": "#000000", "foreground": "#ffffff"}},
                    {"scope": dot, "settings": {"foreground": "#996666"}},
                    {"scope": path, "settings": {"foreground": "#4488cc"}},
                ]}, file)
            yield lambda: source in sublime.find_resources(filename)
            panel.settings().set("color_scheme", source)
            styles = [s for s in self.provided_styles["graph"] if s.role in ("commit_dot", "path")]
            rendered = theme_generator.render_scheme(panel, source, {"graph": styles})
            self.assertNotIn("scope(", rendered)
            with open(os.path.join(directory, base + theme_generator.OUTPUT_EXTENSION), "w", encoding="utf-8") as file:
                file.write(rendered)
            yield lambda: panel.style_for_scope(log_graph_colorize.PATH_SCOPE)["foreground"] == "#224466"
            # Increasing HSL saturation leaves the hue and lightness of the dot intact.
            self.assertEqual(panel.style_for_scope(log_graph_colorize.DOT_SCOPE)["background"], "#b94646")

    def test_omitted_region_background_uses_a_neighbor_of_the_palette_background(self) -> None:
        style = ScopedStyle("Marker", "git_savvy.marker", "log_graph", "selected_item")
        when(self.view).style_for_scope("constant.other.git.branch.special.git-savvy").thenReturn({
            "foreground": "#123"
        })

        rendered = theme_generator.render_scheme(self.view, "Example", {"graph": [style]})
        scheme = theme_generator.sublime.decode_value(rendered)

        self.assertEqual(scheme["rules"], [{
            "name": "Marker", "scope": "git_savvy - (git_savvy - git_savvy.marker)",
            "foreground": "#123", "background": "#002131"
        }])

    def test_padded_samples_use_the_same_region_ink_treatment(self) -> None:
        when(app_settings).get("colors", {}).thenReturn({"test": {"marker": {
            "foreground": "  scope(string) ", "background": " background() "
        }}})
        when(self.view).style_for_scope("string").thenReturn({"foreground": "#123456"})
        rendered = theme_generator.render_scheme(self.view, "Example", {"graph": [marker_style()]})
        rule, = sublime.decode_value(rendered)["rules"]
        self.assertEqual(rule["foreground"], "#123456")
        self.assertEqual(rule["background"], "#002131")

    def test_explicit_null_omits_the_region_background(self) -> None:
        when(app_settings).get("colors", {}).thenReturn({"log_graph": {
            "selected_item": {"foreground": "#123", "background": None}
        }})
        style = ScopedStyle("Marker", "git_savvy.marker", "log_graph", "selected_item")

        rendered = theme_generator.render_scheme(self.view, "Example", {"graph": [style]})
        rule, = sublime.decode_value(rendered)["rules"]
        self.assertEqual(rule["foreground"], "#123")
        self.assertNotIn("background", rule)

    def test_null_role_omits_syntax_and_region_rules(self) -> None:
        hint, = (s for s in self.provided_styles["graph"] if s.role == "autosquash_hint")
        marker = marker_style()
        when(app_settings).get("colors", {}).thenReturn({
            "*": {"log_graph": {"autosquash_hint": {"font_style": "bold"}}},
            "Example": {
                "log_graph": {"autosquash_hint": None, "autosquash_hint_background": "#fff"},
                "test": {"marker": None},
            }
        })

        rendered = theme_generator.render_scheme(self.view, "Example", {"graph": [hint, marker]})
        self.assertEqual(sublime.decode_value(rendered)["rules"], [])

    def test_watchers_schedule_refresh_only_after_relevant_changes(self) -> None:
        preferences = WatchableSettings({
            "color_scheme": "Packages/Example/Example.sublime-color-scheme"
        })
        syntax_settings = WatchableSettings({})
        app_settings = WatchableSettings({"colors": {}})
        settings = {
            "Preferences.sublime-settings": preferences,
            "GitSavvy.sublime-settings": app_settings,
            "graph.sublime-settings": syntax_settings,
        }
        queued = []
        when(theme_generator.sublime).load_settings(...).thenAnswer(
            lambda name: settings[name]
        )
        when(theme_generator).enqueue_on_ui(...).thenAnswer(
            lambda callback, *args: queued.append((callback, args))
        )
        theme_generator.provide("graph", [marker_style()])

        theme_generator.start_watchers()

        self.assertEqual(queued.pop(), (theme_generator.initialize_schemes, ()))
        self.assertEqual(len(theme_generator._settings_watchers), 3)
        self.assertEqual(queued, [])

        syntax_settings.set("font_size", 14)
        self.assertEqual(queued, [])

        preferences.set("font_size", 14)
        self.assertEqual(queued, [])

        preferences.set("color_scheme", "Packages/Example/Other.sublime-color-scheme")
        self.assertEqual(queued, [(theme_generator.refresh, ())])

    def test_startup_schedules_one_initial_sweep(self) -> None:
        # Upgrading from a version that only recorded file digests.
        self.state[theme_generator.GENERATED_SCHEMES_KEY] = {}
        when(theme_generator.sublime).load_settings(...).thenReturn(WatchableSettings({}))
        scheduled = []
        when(theme_generator).enqueue_on_ui(...).thenAnswer(scheduled.append)

        theme_generator.start_watchers()
        theme_generator.start_watchers()

        self.assertEqual(scheduled, [theme_generator.initialize_schemes])

    def test_startup_refreshes_only_when_style_declarations_change(self) -> None:
        filename = "Mariana.sublime-color-scheme"
        when(sublime).load_settings(...).thenReturn(WatchableSettings({"color_scheme": filename}))
        rendered = []
        checked = []

        def check(source):
            checked.append(source)
            return True, set()

        when(theme_generator).read_scheme_inputs(...).thenAnswer(check)
        when(theme_generator).render_scheme(...).thenAnswer(
            lambda *args: rendered.append(args[1]) or theme_generator.DOCUMENTATION_HEADER + "{}"
        )
        scheduled = []
        when(theme_generator).enqueue_on_ui(...).thenAnswer(scheduled.append)
        when(theme_generator).enqueue_scheme_task(...).thenAnswer(
            lambda fn, *args: fn(*args)
        )
        marker = marker_style()
        renamed = marker._replace(scope="git_savvy.renamed")
        with tempfile.TemporaryDirectory() as directory:
            when(sublime).packages_path().thenReturn(directory)
            for styles, expect_refresh in (
                ([marker], True),
                ([marker], False),
                ([renamed], True),
                ([renamed, marker], True),
                ([marker], True),
            ):
                with self.subTest(styles=styles, expect_refresh=expect_refresh):
                    theme_generator.provide("graph", styles)
                    theme_generator.start_watchers()
                    scheduled.pop()()
                    expected = [filename] if expect_refresh else []
                    self.assertEqual(checked, expected)
                    self.assertEqual(rendered, expected)
                    checked.clear()
                    rendered.clear()
                    theme_generator.stop_watchers()
                    theme_generator._provided_styles.clear()

    def test_style_fingerprint_includes_sublime_build_and_shipped_defaults(self) -> None:
        styles = {"graph": (marker_style(),)}
        defaults = {"test": {"marker": "#123"}}
        when(theme_generator).default_colors().thenReturn(defaults)
        when(sublime).version().thenReturn("4215")
        before = theme_generator.style_fingerprint(styles)

        when(sublime).version().thenReturn("4216")
        self.assertNotEqual(theme_generator.style_fingerprint(styles), before)
        when(sublime).version().thenReturn("4215")
        defaults["test"]["marker"] = "#456"
        self.assertNotEqual(theme_generator.style_fingerprint(styles), before)

    def test_provide_replaces_styles_and_schedules_refresh_after_start(self) -> None:
        settings = WatchableSettings({})
        when(theme_generator.sublime).load_settings(...).thenReturn(settings)
        queued = []
        when(theme_generator).enqueue_on_ui(...).thenAnswer(
            lambda callback, *args: queued.append((callback, args))
        )
        theme_generator.start_watchers()
        queued.clear()

        style = marker_style()
        theme_generator.provide("graph", [style])

        self.assertEqual(theme_generator._provided_styles["graph"], (style,))
        self.assertIn(
            "graph.sublime-settings",
            theme_generator._settings_watchers
        )
        self.assertEqual(len(queued), 1)

        theme_generator.provide("graph", [style])
        self.assertEqual(len(queued), 1)

    def test_source_scheme_comes_from_syntax_settings(self) -> None:
        when(theme_generator.sublime).load_settings(
            "Preferences.sublime-settings"
        ).thenReturn({
            "color_scheme": "Packages/Example/Global.sublime-color-scheme",
        })
        when(theme_generator.sublime).load_settings(
            "graph.sublime-settings"
        ).thenReturn({
            "color_scheme": "Packages/Example/Syntax.sublime-color-scheme",
        })

        schemes = theme_generator.effective_color_schemes("graph")

        self.assertEqual(schemes, {
            "Syntax.sublime-color-scheme": "Packages/Example/Syntax.sublime-color-scheme"
        })

    def test_auto_scheme_falls_back_to_preferences_for_each_mode(self) -> None:
        when(theme_generator.sublime).load_settings(
            "Preferences.sublime-settings"
        ).thenReturn({
            "color_scheme": "auto",
            "dark_color_scheme": "Packages/Example/Dark.sublime-color-scheme",
        })
        when(theme_generator.sublime).load_settings(
            "graph.sublime-settings"
        ).thenReturn({
            "light_color_scheme": "Packages/Example/Light.tmTheme",
        })

        schemes = theme_generator.effective_color_schemes("graph")

        self.assertEqual(schemes, {
            "Light.sublime-color-scheme": "Packages/Example/Light.tmTheme",
            "Dark.sublime-color-scheme": "Packages/Example/Dark.sublime-color-scheme",
        })

    def test_scheme_names_are_normalized_to_the_modern_extension(self) -> None:
        self.assertEqual(
            theme_generator.normalize_scheme_name(
                "Packages/Example/One Dark (SL).tmTheme"
            ),
            "One Dark (SL).sublime-color-scheme"
        )
        self.assertEqual(
            theme_generator.normalize_scheme_name(
                "Packages/Example/Selenized (black).sublime-color-scheme"
            ),
            "Selenized (black).sublime-color-scheme"
        )
        self.assertIsNone(
            theme_generator.normalize_scheme_name("Packages/Example/Selenized")
        )

    def test_rendered_scheme_contains_all_resolved_styles(self) -> None:
        dashboard_style = ScopedStyle(
            "Dashboard Marker",
            "git_savvy.dashboard.multiselect", "dashboard", "multiselect"
        )
        theme_generator.provide("status", [dashboard_style])
        theme_generator.provide("tags", [dashboard_style])
        theme_generator.provide("graph", [marker_style()])
        when(app_settings).get("colors", {}).thenReturn({
            "test": {"marker": {"foreground": "#abc", "background": "#222"}},
            "dashboard": {"multiselect_foreground": "#345", "multiselect_background": "#def"}
        })

        contents = theme_generator.render_scheme(self.view, "Example")
        scheme = theme_generator.sublime.decode_value(contents)

        self.assertTrue(contents.startswith(theme_generator.DOCUMENTATION_HEADER))
        self.assertEqual(scheme["variables"], {})
        self.assertEqual(scheme["globals"], {})
        self.assertEqual(scheme["rules"], [
            {
                "name": "Dashboard Marker",
                "scope": "git_savvy - (git_savvy - git_savvy.dashboard.multiselect)",
                "foreground": "#def",
                "background": "#345",
            },
            {
                "name": "Marker",
                "scope": "git_savvy - (git_savvy - git-savvy.graph git_savvy.marker)",
                "foreground": "#abc",
                "background": "#222",
            },
        ])

    def test_previews_accumulate_per_view_and_prune_on_close(self):
        default = "Mariana.sublime-color-scheme"
        light = "Celeste.sublime-color-scheme"
        dark = "Breakers.sublime-color-scheme"
        theme_generator.provide("graph", [marker_style()])
        when(theme_generator).effective_color_schemes("graph").thenReturn({default: default})
        renders = []
        when(theme_generator).render_scheme(...).thenAnswer(
            lambda probe, source, styles, selectors: (
                renders.append(source) or theme_generator.DOCUMENTATION_HEADER + "{}"
            )
        )
        when(theme_generator).enqueue_scheme_task(...).thenAnswer(lambda fn, *args: fn(*args))
        views = [sublime.active_window().new_file() for _ in range(2)]
        for view in views:
            self.addCleanup(lambda v=view: v.close() if v.is_valid() else None)
            view.settings().set("color_scheme", default)
            view.assign_syntax("Packages/GitSavvy/syntax/graph.sublime-syntax")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            when(theme_generator).output_directory().thenReturn(root)
            theme_generator.start_watchers()
            yield lambda: (root / default).exists() and len(theme_generator._used) == 2

            for view in views:
                view.settings().set("light_color_scheme", light)
                view.settings().set("dark_color_scheme", dark)
                view.settings().set("color_scheme", "auto")
            yield lambda: all(light in theme_generator._used[v.id()] for v in views)
            for view in views:
                view.settings().set("color_scheme", default)
            self.assertCountEqual(renders, [default, light, dark])
            views[0].close()
            self.assertEqual({p.name for p in root.iterdir()}, {default, light, dark})
            views[1].close()
            yield lambda: not (root / light).exists()
            self.assertEqual(list(root.iterdir()), [root / default])

    def test_last_requested_same_name_palette_wins_while_held(self):
        with tempfile.TemporaryDirectory(dir=Path(sublime.packages_path()) / "User") as sources, \
                tempfile.TemporaryDirectory() as output:
            root = Path(sources)
            filename = root.name + ".sublime-color-scheme"
            legacy = root.name + ".tmTheme"
            for folder, color in (("first", "#aa4411"), ("last", "#1199aa")):
                (root / folder).mkdir()
                (root / folder / legacy).write_bytes(plistlib.dumps({"settings": [
                    {"settings": {"foreground": color, "background": "#111111"}},
                ]}))
            yield lambda: len(sublime.find_resources(legacy)) == 2
            first, last = sorted(sublime.find_resources(legacy))
            theme_generator.provide("graph", [marker_style()])
            when(app_settings).get("colors", {}).thenReturn({"test": {"marker": "scope(string)"}})
            when(theme_generator).effective_color_schemes("graph").thenReturn({})
            when(theme_generator).output_directory().thenReturn(Path(output))
            when(theme_generator).enqueue_scheme_task(...).thenAnswer(lambda fn, *args: fn(*args))
            theme_generator._used.update({1: {filename: first}, 2: {filename: last}})
            theme_generator.start_watchers()
            generated = Path(output) / filename

            def color():
                return sublime.decode_value(generated.read_text())["rules"][0]["foreground"]

            yield lambda: generated.exists() and color() == "#1199aa"
            theme_generator.ensure_schemes({filename: first})
            theme_generator.refresh()  # A sweep must not cancel the activation.
            yield lambda: color() == "#aa4411"
            del theme_generator._used[1]
            theme_generator.prune_unused(theme_generator.cached_sources())
            yield lambda: color() == "#1199aa"

    def test_external_changes_resample_on_activation_and_after_restart(self):
        theme_generator.provide("graph", [marker_style()])
        when(theme_generator).effective_color_schemes("graph").thenReturn({})
        when(app_settings).get("colors", {}).thenReturn({
            "test": {"marker": {"foreground": "scope(string.other)"}}
        })
        when(theme_generator).enqueue_scheme_task(...).thenAnswer(lambda fn, *args: fn(*args))

        with tempfile.TemporaryDirectory(dir=Path(sublime.packages_path()) / "User") as sources, \
                tempfile.TemporaryDirectory() as output:
            filename = Path(sources).name + ".sublime-color-scheme"
            base = Path(sources) / filename
            extension = Path(output) / filename
            when(theme_generator).output_directory().thenReturn(extension.parent)

            def set_color(color):
                base.write_text(json.dumps({
                    "globals": {"foreground": "#eeeeee", "background": "#111111"},
                    "rules": [{"scope": "string.other", "foreground": color}]
                }))

            def sampled_color():
                return sublime.decode_value(extension.read_text())["rules"][0]["foreground"]

            set_color("#aa4411")
            yield lambda: bool(sublime.find_resources(filename))
            window = sublime.active_window()
            view = window.new_file()
            self.addCleanup(view.close)
            view.settings().set("color_scheme", filename)
            theme_generator.start_watchers()
            yield lambda: theme_generator._initialized
            # This view is already active. Assigning the syntax must also check the source.
            view.assign_syntax("Packages/GitSavvy/syntax/graph.sublime-syntax")
            yield extension.is_file
            self.assertEqual(sampled_color(), "#aa4411")

            other = window.new_file()
            self.addCleanup(other.close)
            set_color("#1199aa")
            # Activate in the write turn, before Sublime reloads its native palette.
            window.focus_view(view)
            yield lambda: sampled_color() == "#1199aa"

            # A second edit during the debounce supersedes the first ticket.
            set_color("#334455")
            theme_generator.ensure_schemes({filename: filename})
            set_color("#445566")
            theme_generator.ensure_schemes({filename: filename})
            self.assertEqual(sampled_color(), "#1199aa")
            yield lambda: sampled_color() == "#445566"

            theme_generator.stop_watchers()
            set_color("#abcdef")
            yield lambda: view.style_for_scope("string.other")["foreground"] == "#abcdef"
            theme_generator.start_watchers()
            yield lambda: sampled_color() == "#abcdef"
            theme_generator.stop_watchers()

    def test_rules_only_extension_cannot_keep_a_removed_base_alive(self):
        with tempfile.TemporaryDirectory(dir=Path(sublime.packages_path()) / "User") as sources, \
                tempfile.TemporaryDirectory() as output:
            name = Path(sources).name
            filename = name + ".sublime-color-scheme"
            base = Path(sources) / (name + ".tmTheme")
            base.write_bytes(plistlib.dumps({"settings": [{"settings": {"foreground": "#fff"}}]}))
            override = Path(sources) / filename
            override.write_text('{"globals": {}, "variables": {"x": "#fff"}, "rules": []}')
            root = Path(output)
            when(theme_generator).output_directory().thenReturn(root)
            when(theme_generator).enqueue_scheme_task(...).thenAnswer(lambda fn, *args: fn(*args))
            yield lambda: bool(sublime.find_resources(base.name) and sublime.find_resources(filename))
            source, = sublime.find_resources(base.name)
            cache = {filename: source}
            reads = []

            def read_base(path):
                reads.append(path)
                return base.read_bytes()

            when(sublime).load_binary_resource(source).thenAnswer(read_base)
            theme_generator.ensure_schemes(cache)
            self.assertTrue((root / filename).exists())
            theme_generator.ensure_schemes(cache)
            self.assertEqual(reads, [source])
            generated = root / filename
            generated.unlink()
            theme_generator.ensure_schemes(cache)
            self.assertTrue(generated.is_file())
            generated.write_text("handwritten")
            theme_generator.ensure_schemes(cache)
            self.assertEqual(generated.read_text(), "handwritten")
            generated.unlink()
            theme_generator.ensure_schemes(cache)
            self.assertTrue(generated.read_text().startswith(theme_generator.DOCUMENTATION_HEADER))

            base.unlink()
            yield lambda: not sublime.find_resources(base.name)
            theme_generator.prune_unused(cache)
            theme_generator.ensure_schemes(cache)
            self.assertFalse((root / filename).exists())
            self.assertTrue(override.exists())

    def test_prune_respects_the_filesystems_case_for_held_names(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            when(theme_generator).output_directory().thenReturn(root)
            listed = root / "example.sublime-color-scheme"
            kept = root / "Example.sublime-color-scheme"
            listed.write_text(theme_generator.DOCUMENTATION_HEADER + "{}")
            aliases = kept.exists()
            if not aliases:
                kept.write_bytes(listed.read_bytes())

            theme_generator.prune_outputs({kept.name})
            self.assertTrue(kept.exists())
            self.assertEqual(listed.exists(), aliases)

            # Exercise file identity on a case-sensitive test volume too.
            if not aliases:
                os.link(kept, listed)
            theme_generator.prune_outputs({kept.name}, {listed.name})
            self.assertTrue(listed.samefile(kept))

    def test_sync_writes_changed_files_and_only_prune_removes_owned_files(self) -> None:
        header = theme_generator.DOCUMENTATION_HEADER
        contents = header + "first contents\n"
        updated_contents = header + "updated contents\n"
        key = theme_generator.GENERATED_SCHEMES_KEY
        state = self.state
        state[key] = {"version": "old shared digest", "filenames": []}
        with tempfile.TemporaryDirectory() as directory:
            when(theme_generator.sublime).packages_path().thenReturn(directory)
            output_dir = os.path.join(directory, "User", "GitSavvy")
            os.makedirs(output_dir)
            stale = os.path.join(output_dir, "Unused.sublime-color-scheme")
            legacy = os.path.join(
                output_dir,
                "GitSavvy.status.color_scheme.sublime-color-scheme"
            )
            unrelated = os.path.join(output_dir, "notes.txt")
            for path in (stale, legacy, unrelated):
                Path(path).write_bytes(contents.encode())
            custom = Path(output_dir) / "Custom.sublime-color-scheme"
            custom.write_text("handwritten")

            filename = "Selenized (black).sublime-color-scheme"
            files = {filename: contents}
            stamps = {filename: "source stamp"}
            theme_generator.synchronize_color_schemes(files, "styles", stamps)
            generated = os.path.join(output_dir, filename)
            initial_stat = os.stat(generated)

            self.assertTrue(os.path.exists(stale))
            theme_generator.synchronize_color_schemes({custom.name: contents}, "styles", {custom.name: "x"})
            theme_generator.prune_outputs({filename})
            self.assertEqual(custom.read_text(), "handwritten")
            self.assertFalse(os.path.exists(stale))
            self.assertTrue(os.path.exists(legacy))
            self.assertTrue(os.path.exists(unrelated))
            with open(generated, encoding="utf-8") as file:
                self.assertEqual(file.read(), contents)

            stamps[filename] = "changed source, unchanged rules"
            theme_generator.synchronize_color_schemes(files, "styles", stamps)
            self.assertEqual(os.stat(generated).st_mtime_ns, initial_stat.st_mtime_ns)
            self.assertEqual(state[key][filename]["inputs"], stamps[filename])

            second_filename = "GitSavvy.Personal.sublime-color-scheme"
            files[second_filename] = header + "other scheme"
            stamps[second_filename] = "other stamp"
            theme_generator.synchronize_color_schemes(files, "styles", stamps)
            self.assertEqual(os.stat(generated).st_mtime_ns, initial_stat.st_mtime_ns)
            with open(os.path.join(output_dir, second_filename), encoding="utf-8") as file:
                self.assertEqual(file.read(), files[second_filename])

            previous = state[key].copy()
            self.assertEqual(previous.keys(), files.keys())
            files[filename] = updated_contents
            theme_generator.synchronize_color_schemes(files, "styles", stamps)
            self.assertNotEqual(state[key][filename], previous[filename])
            self.assertEqual(state[key][second_filename], previous[second_filename])
            with open(generated, encoding="utf-8") as file:
                self.assertEqual(file.read(), updated_contents)

            os.remove(generated)
            theme_generator.synchronize_color_schemes(files, "styles", stamps)
            self.assertTrue(os.path.isfile(generated))

    def test_refresh_renders_inverted_dot_and_opaque_paths_per_scheme(self) -> None:
        theme_generator.provide("graph", self.provided_styles["graph"])
        light = "Breakers.sublime-color-scheme"
        dark = "Mariana.sublime-color-scheme"
        when(theme_generator).effective_color_schemes("graph").thenReturn({
            light: light,
            dark: "Packages/Color Scheme - Default/" + dark,
        })
        when(theme_generator).enqueue_on_ui(...).thenReturn(None)
        files = capture_rendered_schemes()
        theme_generator.start_watchers()
        theme_generator.initialize_schemes()

        dots = []
        for filename in (light, dark):
            scheme = theme_generator.sublime.decode_value(files[filename])
            rules = {rule["name"]: rule for rule in scheme["rules"]}
            dot = rules["GitSavvy Highlighted Commit Dot"]
            path = rules["GitSavvy Highlighted Path Char"]
            self.assertEqual(dot["background"], path["foreground"])
            self.assertNotEqual(dot["background"], dot["foreground"])
            self.assertEqual(theme_generator.adjacent_background(dot["foreground"]), path["background"])
            for rule in rules.values():
                if "foreground" in rule:
                    self.assertRegex(rule["foreground"], r"^#[0-9a-fA-F]{6}$")
            dots.append(dot["foreground"])
        self.assertNotEqual(*dots)

    def test_refresh_layers_named_shared_and_legacy_colors_per_property(self) -> None:
        dot = next(style for style in self.provided_styles["graph"] if style.scope == log_graph_colorize.DOT_SCOPE)
        theme_generator.provide("graph", [dot])
        when(app_settings).get("colors", {}).thenReturn({
            "log_graph": {"commit_dot_background": "#111", "commit_dot_foreground": "#222"},
            "*": {"log_graph": {"commit_dot_background": "#333"}},
            "Mariana": {"log_graph": {"commit_dot_foreground": None}},
        })
        schemes = {
            filename: "Packages/Color Scheme - Default/" + filename
            for filename in ("Breakers.sublime-color-scheme", "Mariana.sublime-color-scheme")
        }
        when(theme_generator).effective_color_schemes("graph").thenReturn(schemes)
        files = capture_rendered_schemes()
        theme_generator.start_watchers()
        theme_generator.initialize_schemes()

        for filename, contents in files.items():
            rule, = sublime.decode_value(contents)["rules"]
            self.assertEqual(rule["scope"], "git_savvy - (git_savvy - git_savvy.graph.dot)")
            self.assertEqual(rule["background"], "#333")
            if filename.startswith("Mariana."):
                self.assertNotIn("foreground", rule)
            else:
                self.assertEqual(rule["foreground"], "#222")
        self.assertEqual(files.keys(), schemes.keys())

    def test_tmtheme_beats_explicit_settings_and_inherits_missing_syntax_properties(self):
        when(app_settings).get("colors", {}).thenReturn({"log_graph": {
            "path_background": "background()",
            "autosquash_hint": {"foreground": "#f77", "font_style": "bold"}
        }})
        window = sublime.active_window()
        panel = window.create_output_panel("gs_dot_test", unlisted=True)
        self.addCleanup(window.destroy_output_panel, "gs_dot_test")
        with tempfile.TemporaryDirectory(dir=os.path.join(sublime.packages_path(), "User")) as directory:
            base = "GraphDotTest"
            source = f"Packages/User/{os.path.basename(directory)}/{base}.tmTheme"
            with open(os.path.join(directory, base + ".tmTheme"), "wb") as file:
                plistlib.dump({"settings": [
                    {"settings": {"background": "#002130", "foreground": "#abcdef"}},
                    {"scope": "git_savvy.graph.dot", "settings": {"background": "#fff"}},
                    {"scope": "git_savvy.graph.path_char.above", "settings": {"foreground": "#1199dd"}},
                    {"scope": "string.other.rebase-hint.git-savvy",
                     "settings": {"foreground": "#111", "background": "#ff08"}},
                ]}, file)
            yield lambda: source in sublime.find_resources(base + ".tmTheme")
            panel.settings().set("color_scheme", source)
            style = panel.style_for_scope
            expected = style(log_graph_colorize.DOT_SCOPE)
            self.assertEqual(expected["background"], "#ffffff")
            filename = base + theme_generator.OUTPUT_EXTENSION
            with open(os.path.join(directory, filename), "w", encoding="utf-8") as file:
                file.write(theme_generator.render_scheme(panel, source, self.provided_styles))
            yield lambda: style("string.other.rebase-hint.git-savvy")["bold"]
            self.assertEqual(style(log_graph_colorize.PATH_SCOPE)["background"], "#002131")
            self.assertNotIn("background", style(log_graph_colorize.PATH_ABOVE_SCOPE))
            dot = style(log_graph_colorize.DOT_SCOPE)
            self.assertEqual(dot["background"], expected["background"])
            self.assertEqual(dot["foreground"], expected["foreground"])
            self.assertEqual(style(log_graph_colorize.PATH_ABOVE_SCOPE)["foreground"], "#1199dd")
            above = style(log_graph_colorize.DOT_ABOVE_SCOPE)
            self.assertEqual(above["background"], expected["background"])
            self.assertEqual(above["foreground"], expected["foreground"])
            self.assertNotIn("background", style("git_savvy.graph.unrelated"))
            hint = style("string.other.rebase-hint.git-savvy")
            self.assertEqual(hint["foreground"], "#111111")
            self.assertTrue(hint["bold"])

    def test_user_scheme_extension_owns_regions_but_our_last_extension_does_not(self):
        filename = "Example.sublime-color-scheme"
        base = "Packages/Example/" + filename
        user = "Packages/User/" + filename
        generated = "Packages/User/GitSavvy/" + filename
        when(sublime).find_resources(filename).thenReturn([base, user, generated])
        when(sublime).find_resources("Example.tmTheme").thenReturn([])
        when(sublime).load_resource(base).thenReturn("{}")
        when(sublime).load_resource(user).thenReturn(
            '{"rules": [{"scope": "other, git_savvy.flash", "foreground": "#f80"}]}'
        )
        when(app_settings).get("colors", {}).thenReturn({
            "test": {"marker": {"background": "#123"}}
        })
        styles = {"test": [theme_generator.FLASH_STYLE, marker_style()]}

        rendered = theme_generator.render_scheme(self.view, base, styles)
        rule, = sublime.decode_value(rendered)["rules"]
        self.assertEqual(rule["name"], "Marker")
        self.assertEqual(rule["background"], "#123")

    def test_autosquash_styles_the_words_but_not_the_exclamation_marks(self):
        hint, = (s for s in self.provided_styles["graph"] if s.role == "autosquash_hint")
        when(app_settings).get("colors", {}).thenReturn({
            "Example": {"log_graph": {
                "autosquash_hint": {
                    "foreground": "#123456", "background": None, "font_style": "bold glow"
                }
            }}
        })
        rendered = theme_generator.render_scheme(self.view, "Example", {"graph": [hint]})
        rule, = sublime.decode_value(rendered)["rules"]
        self.assertNotIn("background", rule)
        self.assertEqual(rule["font_style"], "bold glow")

        window = sublime.active_window()
        view = window.new_file()
        view.set_scratch(True)
        self.addCleanup(view.close)
        view.assign_syntax("Packages/GitSavvy/syntax/graph.sublime-syntax")
        graph = (
            "\n  REPO: test\n\n"
            "* abc1234 fixup! first\n"
            "* def5678 squash! second\n"
            "* abc5678 amend! third\n"
        )
        view.run_command("append", {"characters": graph})
        user_dir = os.path.join(sublime.packages_path(), "User")
        with tempfile.TemporaryDirectory(dir=user_dir) as directory:
            filename = "AutosquashTest.hidden-color-scheme"
            resource = f"Packages/User/{os.path.basename(directory)}/{filename}"
            with open(os.path.join(directory, filename), "w", encoding="utf-8") as file:
                file.write(rendered)
            yield lambda: resource in sublime.find_resources(filename)
            view.settings().set("color_scheme", resource)
            for word in ("fixup", "squash", "amend"):
                token = view.find(word, 0)
                for pt in range(token.a, token.b):
                    style = view.style_for_scope(view.scope_name(pt))
                    self.assertEqual(style["foreground"], "#123456")
                    self.assertTrue(style["bold"])
                self.assertTrue(view.match_selector(token.b, "punctuation.string.end.git-savvy"))
                bang = view.style_for_scope(view.scope_name(token.b))
                self.assertNotEqual(bang["foreground"], "#123456")

    def test_editing_the_source_in_place_updates_a_scope_color(self):
        theme_generator.provide("graph", [marker_style()])
        when(app_settings).get("colors", {}).thenReturn({
            "test": {"marker": {"background": "scope(string.other)"}}
        })
        sampled = []
        prunes = []
        with tempfile.TemporaryDirectory(dir=os.path.join(sublime.packages_path(), "User")) as directory:
            filename = "GraphRefreshTest.sublime-color-scheme"
            resource = f"Packages/User/{os.path.basename(directory)}/{filename}"

            def capture(fn, contents, *args):
                if fn is theme_generator.prune_outputs:
                    prunes.append((contents, args))
                    return
                rule, = sublime.decode_value(contents[filename])["rules"]
                sampled.append(rule["background"])

            path = os.path.join(directory, filename)
            with open(path, "w", encoding="utf-8") as file:
                json.dump({"globals": {"background": "#111"},
                           "rules": [{"scope": "string", "foreground": "#123456"}]}, file)
            yield lambda: resource in sublime.find_resources(filename)
            when(theme_generator).effective_color_schemes("graph").thenReturn({filename: resource})
            when(theme_generator).enqueue_scheme_task(...).thenAnswer(capture)
            theme_generator.start_watchers()
            yield lambda: "#123456" in sampled

            view = sublime.active_window().open_file(path)
            self.addCleanup(view.close)
            yield lambda: not view.is_loading()
            replace_view_content(view, json.dumps({
                "globals": {"background": "#111"},
                "rules": [{"scope": "string", "foreground": "#abcdef"}]
            }))
            view.run_command("save")
            yield lambda: "#abcdef" in sampled

            replace_view_content(view, '{"rules":[]}')
            view.run_command("save")
            yield lambda: (set(), ({filename},)) in prunes
            theme_generator.stop_watchers()

    def test_generated_rules_leave_mariana_with_an_opaque_modified_line_color(self):
        # Test the palette Sublime actually infers from the combined rules, not
        # just the graph regions. Do not extend the user's real Mariana.
        source = "Packages/Color Scheme - Default/Mariana.sublime-color-scheme"
        scheme = sublime.decode_value(sublime.load_resource(source))
        panel_name = "git_savvy_theme_test"
        window = sublime.active_window()
        panel = window.create_output_panel(panel_name, unlisted=True)
        self.addCleanup(window.destroy_output_panel, panel_name)
        panel.settings().set("color_scheme", source)
        rendered = theme_generator.render_scheme(panel, source, self.provided_styles)
        scheme["rules"].extend(sublime.decode_value(rendered)["rules"])

        with tempfile.TemporaryDirectory(dir=os.path.join(sublime.packages_path(), "User")) as directory:
            filename = "GraphPaletteTest.hidden-color-scheme"
            resource = f"Packages/User/{os.path.basename(directory)}/{filename}"
            with open(os.path.join(directory, filename), "w", encoding="utf-8") as file:
                json.dump(scheme, file)
            yield lambda: resource in sublime.find_resources(filename)
            panel.settings().set("color_scheme", resource)
            self.assertRegex(panel.style()["yellowish"], r"^#[0-9a-fA-F]{6}(?:ff)?$")

    def test_migrates_legacy_overrides_only_for_provided_syntaxes(self) -> None:
        theme_generator.provide("graph", [marker_style()])
        view = FakeView({
            "syntax": "Packages/GitSavvy/syntax/graph.sublime-syntax",
            "color_scheme": (
                "Packages/User/GitSavvy/"
                "GitSavvy.graph.color_scheme.hidden-color-scheme"
            ),
            "dark_color_scheme": "Packages/User/GitSavvy/GitSavvy.graph.dark_color_scheme.hidden-tmTheme",
            "light_color_scheme": "Packages/Example/Light.sublime-color-scheme",
        })

        theme_generator.migrate_color_scheme(view)

        self.assertNotIn("color_scheme", view.settings())
        self.assertNotIn("dark_color_scheme", view.settings())
        self.assertEqual(
            view.settings()["light_color_scheme"],
            "Packages/Example/Light.sublime-color-scheme"
        )

        for personal_scheme in (
            "Packages/User/GitSavvy/GitSavvy.Personal.sublime-color-scheme",
            "Packages/Example/GitSavvy.graph.color_scheme.hidden-color-scheme",
            "Packages/User/GitSavvy/subdir/GitSavvy.graph.color_scheme.hidden-color-scheme",
        ):
            view.settings()["color_scheme"] = personal_scheme
            theme_generator.migrate_color_scheme(view)
            self.assertEqual(view.settings()["color_scheme"], personal_scheme)

        ordinary_view = FakeView({
            "syntax": "Packages/Python/Python.sublime-syntax",
            "color_scheme": "GitSavvy.custom.sublime-color-scheme",
        })
        theme_generator.migrate_color_scheme(ordinary_view)
        self.assertIn("color_scheme", ordinary_view.settings())


class FakeView:
    def __init__(self, settings: dict) -> None:
        self._settings = FakeViewSettings(settings)

    def settings(self) -> "FakeViewSettings":
        return self._settings


class FakeViewSettings(dict):
    def erase(self, key: str) -> None:
        self.pop(key, None)


class WatchableSettings(dict):
    def __init__(self, values: dict) -> None:
        super().__init__(values)
        self.callbacks = {}

    def add_on_change(self, key: str, callback) -> None:
        self.callbacks[key] = callback

    def clear_on_change(self, key: str) -> None:
        self.callbacks.pop(key, None)

    def set(self, key: str, value: object) -> None:
        self[key] = value
        for callback in list(self.callbacks.values()):
            callback()


def capture_rendered_schemes() -> dict[str, str]:
    files: dict[str, str] = {}

    def capture(fn, contents, *args):
        if fn is theme_generator.synchronize_color_schemes:
            files.update(contents)

    when(theme_generator).enqueue_scheme_task(...).thenAnswer(capture)
    return files


def marker_style() -> ScopedStyle:
    return ScopedStyle("Marker", "git-savvy.graph git_savvy.marker", "test", "marker")
