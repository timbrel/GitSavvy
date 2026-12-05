"""Generate GitSavvy color scheme extensions."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
import json
import os
import plistlib
import re
import tempfile
import traceback
from xml.parsers.expat import ExpatError

import sublime

from . import app_state
from .runtime import enqueue_on_ui
from .settings import color_setting
from .utils import FLASH_SCOPE

from typing import Callable, Mapping, NamedTuple, Sequence, TypeVar
from typing_extensions import ParamSpec

P = ParamSpec("P")
T = TypeVar("T")


COLOR_SCHEME_SETTINGS = (
    "color_scheme",
    "light_color_scheme",
    "dark_color_scheme",
)
DOCUMENTATION_HEADER = (
    "// Auto-generated; do not edit manually.\n"
    "// Customize your color scheme or `colors` in GitSavvy.sublime-settings instead.\n"
)
GENERATED_SCHEME_PREFIX = "GitSavvy."
# Bump for changes to how rules are rendered, not for changes to ScopedStyles.
GENERATED_SCHEMES_KEY = "generated_color_scheme_extensions_v7"
STYLE_FINGERPRINT_KEY = GENERATED_SCHEMES_KEY + ".styles"
SCHEME_PROBE_PANEL = "git_savvy_scheme_probe"
OUTPUT_EXTENSION = ".sublime-color-scheme"
WATCHER_KEY = "GitSavvy.theme_generator"

_provided_styles: dict[str, tuple[ScopedStyle, ...]] = {}
_settings_watchers: dict[str, SettingsWatcher] = {}
_watchers_started = False
_scheme_executor = ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="GitSavvyColorScheme"
)


def enqueue_scheme_task(
    fn: Callable[P, T],
    *args: P.args,
    **kwargs: P.kwargs
) -> None:
    future = _scheme_executor.submit(fn, *args, **kwargs)
    future.add_done_callback(report_scheme_task_error)


def report_scheme_task_error(future: Future[T]) -> None:
    error = future.exception()
    if error:
        traceback.print_exception(type(error), error, error.__traceback__)


class ScopedStyle(NamedTuple):
    name: str
    scope: str
    namespace: str
    role: str
    is_syntax: bool = False


FLASH_STYLE = ScopedStyle(
    "GitSavvy Region Flash",
    FLASH_SCOPE,
    namespace="*",
    role="flash"
)


def provide(syntax_name: str, styles: Sequence[ScopedStyle]) -> None:
    """Declare all color scheme rules used by a syntax."""
    declared_styles = tuple(styles)
    if _provided_styles.get(syntax_name) == declared_styles:
        return

    _provided_styles[syntax_name] = declared_styles
    if _watchers_started:
        watch_syntax_settings(syntax_name)
        schedule_refresh()


def start_watchers() -> None:
    """Sync if the renderer or its style declarations changed, then watch settings."""
    global _watchers_started
    if _watchers_started:
        return

    _watchers_started = True
    watch_settings("Preferences.sublime-settings", COLOR_SCHEME_SETTINGS)
    watch_settings("GitSavvy.sublime-settings", ("colors",))
    for syntax_name in _provided_styles:
        watch_syntax_settings(syntax_name)
    if app_state.get(STYLE_FINGERPRINT_KEY) != style_fingerprint(_provided_styles):
        schedule_refresh()


def stop_watchers() -> None:
    global _watchers_started
    for watcher in list(_settings_watchers.values()):
        watcher.stop()
    _settings_watchers.clear()
    _watchers_started = False


def shutdown_executor() -> None:
    _scheme_executor.shutdown(wait=False)


def migrate_color_scheme(view: sublime.View) -> None:
    """Remove persisted references to GitSavvy's legacy generated schemes."""
    syntax_name = syntax_name_for_view(view)
    if syntax_name not in _provided_styles:
        return

    settings = view.settings()
    for setting_name in COLOR_SCHEME_SETTINGS:
        scheme = settings.get(setting_name)
        if (
            isinstance(scheme, str)
            and scheme.rsplit("/", 1)[-1].startswith(GENERATED_SCHEME_PREFIX)
        ):
            settings.erase(setting_name)


def on_pre_save_color_scheme(path: str) -> None:
    name = normalize_scheme_name(os.path.basename(path))
    if not name or not _watchers_started:
        return
    if any(name in effective_color_schemes(syntax) for syntax in _provided_styles):
        # Sampling at save time can still see the old colors. Sublime signals
        # Preferences after reloading the resource, without changing its name.
        _settings_watchers["Preferences.sublime-settings"].invalidate()


def refresh() -> None:
    if not _watchers_started:
        return
    window = sublime.active_window()
    if not window:
        return

    styles = _provided_styles.copy()
    sources: dict[str, str] = {}
    for syntax_name in styles:
        sources.update(effective_color_schemes(syntax_name))

    # style_for_scope belongs to a view. Never switch a user's view to
    # sample the other auto mode or a syntax-specific scheme.
    contents = {}
    probe = window.create_output_panel(SCHEME_PROBE_PANEL, unlisted=True)
    try:
        for filename, source in sources.items():
            probe.settings().set("color_scheme", source)
            contents[filename] = render_scheme(probe, source, styles)
    finally:
        window.destroy_output_panel(SCHEME_PROBE_PANEL)
    enqueue_scheme_task(synchronize_color_schemes, contents, style_fingerprint(styles))


def style_fingerprint(styles: dict[str, tuple[ScopedStyle, ...]]) -> str:
    # Keep declaration order: it determines the order of the rendered rules.
    return hashlib.sha256(json.dumps(styles).encode("utf-8")).hexdigest()


def synchronize_color_schemes(contents: Mapping[str, str], fingerprint: str) -> None:
    output_dir = os.path.join(sublime.packages_path(), "User", "GitSavvy")
    existing = set(os.listdir(output_dir)) if os.path.isdir(output_dir) else set()
    previous = app_state.get(GENERATED_SCHEMES_KEY, {})
    digests = {
        filename: hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        for filename, rendered in contents.items()
    }
    to_write = [
        filename for filename, digest in digests.items()
        if filename not in existing or previous.get(filename) != digest
    ]
    if to_write:
        os.makedirs(output_dir, exist_ok=True)
        for filename in to_write:
            write_file(os.path.join(output_dir, filename), contents[filename])

    for filename in existing - contents.keys():
        if filename.endswith(OUTPUT_EXTENSION) and not filename.startswith(GENERATED_SCHEME_PREFIX):
            os.remove(os.path.join(output_dir, filename))

    if digests != previous:
        app_state.set(GENERATED_SCHEMES_KEY, digests)
    if app_state.get(STYLE_FINGERPRINT_KEY) != fingerprint:
        app_state.set(STYLE_FINGERPRINT_KEY, fingerprint)


def render_scheme(
    view: sublime.View,
    source: str,
    provided_styles: Mapping[str, Sequence[ScopedStyle]] | None = None
) -> str:
    if provided_styles is None:
        provided_styles = _provided_styles.copy()

    styles: list[ScopedStyle] = []
    for syntax_name in provided_styles:
        for style in provided_styles[syntax_name]:
            if style not in styles:
                styles.append(style)

    scheme_name = os.path.splitext(os.path.basename(source))[0]
    selectors = scheme_selectors(source, scheme_name)
    background = view.style()["background"]
    scopes = {style.scope for style in styles}
    rules = []
    for style in styles:
        # Even a fallback background changes a foreground-only region from fill to ink.
        if not style.is_syntax and any(
            sublime.score_selector(style.scope, selector) for selector in selectors
        ):
            continue
        colors = style_properties(style, view, scheme_name, background)
        if colors:
            selector = fallback_selector(style.scope, scopes)
            rules.append({"name": style.name, "scope": selector, **colors})
    scheme = {
        "variables": {},
        "globals": {},
        "rules": rules,
    }
    return DOCUMENTATION_HEADER + json.dumps(scheme, indent=4) + "\n"


def scheme_selectors(source: str, scheme_name: str) -> set[str]:
    """Read authored selectors without feeding our last extension back into the probe."""
    filename = scheme_name + OUTPUT_EXTENSION
    resources = [
        path for path in sublime.find_resources(filename)
        if path != "Packages/User/GitSavvy/" + filename
    ]
    if source.lower().endswith(".tmtheme"):
        if source.startswith("Packages/"):
            resources.append(source)
        else:
            resources.extend(sublime.find_resources(source))

    selectors: set[str] = set()
    for path in resources:
        try:
            if path.lower().endswith(".tmtheme"):
                scheme = plistlib.loads(sublime.load_binary_resource(path))
                rules = scheme.get("settings", [])
            else:
                scheme = sublime.decode_value(sublime.load_resource(path))
                rules = scheme.get("rules", [])
            selectors.update(
                r["scope"] for r in rules if isinstance(r.get("scope"), str)
            )
        except (
            OSError, ValueError, AttributeError, TypeError, plistlib.InvalidFileException,
            ExpatError
        ) as e:
            print(f"GitSavvy: could not read color scheme {path}: {e}")
    return selectors


def style_properties(
    style: ScopedStyle, view: sublime.View, scheme_name: str, background: str
) -> dict[str, object]:
    properties: dict[str, object] = {}
    keys = ["foreground", "background"]
    if style.is_syntax:
        keys.append("font_style")
    for key in keys:
        region_background = key == "background" and not style.is_syntax
        value = color_setting(
            scheme_name, style.namespace, style.role, key,
            default="background()" if region_background else None
        )
        if value is None:
            continue
        if region_background and value == "background()":
            # add_regions paints the foreground as a fill without a distinct background.
            properties[key] = adjacent_background(background)
        elif key == "font_style":
            properties[key] = value
        else:
            properties[key] = resolve_style_value(value, view, background)

    return properties


def fallback_selector(scope: str, scopes: set[str]) -> str:
    # FileBrowser's trick: A - (A - B) matches B but only scores as A.
    base = scope.split()[-1].split(".")[0]
    selector = f"{base} - ({base} - {scope})"
    # A dot fallback must not supply a background to a scheme's dot.above fill.
    for child in sorted(s for s in scopes if s.startswith(scope + ".")):
        selector += " - " + child
    return selector


def adjacent_background(background: str) -> str:
    # Flip the low bit of blue: one RGB step, even for black and white.
    blue = int(background[5:7], 16) ^ 1
    return f"{background[:5]}{blue:02x}{background[7:]}"


def effective_color_schemes(syntax_name: str) -> dict[str, str]:
    """Map extension filenames to their source scheme settings."""
    preferences = sublime.load_settings("Preferences.sublime-settings")
    syntax_settings = sublime.load_settings(syntax_name + ".sublime-settings")

    def preference(name: str) -> object:
        return syntax_settings.get(name, preferences.get(name))

    color_scheme = preference("color_scheme")
    schemes: tuple[object, ...]
    if color_scheme == "auto":
        schemes = (
            preference("light_color_scheme"),
            preference("dark_color_scheme"),
        )
    else:
        schemes = (color_scheme,)

    return {
        normalized: scheme
        for scheme in schemes
        if isinstance(scheme, str)
        if (normalized := normalize_scheme_name(scheme))
    }


def normalize_scheme_name(color_scheme: str) -> str | None:
    filename = color_scheme.rsplit("/", 1)[-1]
    lowercase = filename.lower()
    for extension in (OUTPUT_EXTENSION, ".tmtheme"):
        if lowercase.endswith(extension):
            return filename[:-len(extension)] + OUTPUT_EXTENSION
    return None


def watch_syntax_settings(syntax_name: str) -> None:
    watch_settings(syntax_name + ".sublime-settings", COLOR_SCHEME_SETTINGS)


def watch_settings(settings_name: str, keys: Sequence[str]) -> None:
    if settings_name in _settings_watchers:
        return
    _settings_watchers[settings_name] = SettingsWatcher(
        sublime.load_settings(settings_name),
        keys,
        schedule_refresh
    )


def schedule_refresh() -> None:
    # Defer once on the UI queue so all settings callbacks, including the
    # GitSavvy color cache invalidation, have completed before colors resolve.
    enqueue_on_ui(refresh)


class SettingsWatcher:
    def __init__(
        self,
        settings: sublime.Settings,
        keys: Sequence[str],
        on_change: Callable[[], None]
    ) -> None:
        self.settings = settings
        self.keys = keys
        self.on_change = on_change
        self.values: tuple[object, ...] | None = self.current_values()
        settings.clear_on_change(WATCHER_KEY)
        settings.add_on_change(WATCHER_KEY, self.check_for_changes)

    def stop(self) -> None:
        self.settings.clear_on_change(WATCHER_KEY)

    def invalidate(self) -> None:
        self.values = None

    def check_for_changes(self) -> None:
        values = self.current_values()
        if values == self.values:
            return
        self.values = values
        self.on_change()

    def current_values(self) -> tuple[object, ...]:
        return tuple(self.settings.get(key) for key in self.keys)


def syntax_name_for_view(view: sublime.View) -> str:
    syntax_path = view.settings().get("syntax")
    if not isinstance(syntax_path, str):
        return ""
    return os.path.splitext(syntax_path.rsplit("/", 1)[-1])[0]


SCHEME_SAMPLE = re.compile(r"(?<![\w.-])(?:scope\(([^()]*)\)|background\(\))")


def resolve_style_value(value: object, view: sublime.View, background: str) -> object:
    if not isinstance(value, str):
        return value

    def sample(match: re.Match[str]) -> str:
        scope = match[1]
        return background if scope is None else view.style_for_scope(scope.strip())["foreground"]

    # Substitute only our samples. Sublime resolves var() and evaluates the adjusters.
    return SCHEME_SAMPLE.sub(sample, value)


def write_file(path: str, contents: str) -> None:
    directory = os.path.dirname(path)
    fd, temporary_path = tempfile.mkstemp(dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
            file.write(contents)
        os.replace(temporary_path, path)
    except BaseException:
        try:
            os.remove(temporary_path)
        except FileNotFoundError:
            pass
        raise
