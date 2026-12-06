"""Generate GitSavvy color scheme extensions."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import tempfile
import traceback
from xml.parsers.expat import ExpatError

import sublime
from sublime_plugin import ViewEventListener

from . import app_state
from .runtime import enqueue_on_ui
from .scheme_inputs import scheme_input_stamp
from .settings import ReadableSettings, app_settings, color_setting, default_colors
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
LEGACY_DOCUMENTATION_HEADER = (
    "// Auto-generated; do not edit manually.\n"
    "// Change the `colors` setting in GitSavvy.sublime-settings instead.\n"
)
OWN_HEADERS = (DOCUMENTATION_HEADER.encode(), LEGACY_DOCUMENTATION_HEADER.encode())
LEGACY_SCHEME_NAME = re.compile(
    r"GitSavvy\.[^./]+\.(?:light_|dark_)?color_scheme\."
    r"(?:hidden-color-scheme|hidden-tmTheme|sublime-color-scheme|tmTheme)"
)
RENDERER_VERSION = 3  # Bump when rendering changes independently of its inputs.
GENERATED_SCHEMES_KEY = "generated_color_scheme_extensions_v9"
STYLE_FINGERPRINT_KEY = GENERATED_SCHEMES_KEY + ".styles"
SCHEME_PROBE_PANEL = "git_savvy_scheme_probe"
OUTPUT_EXTENSION = ".sublime-color-scheme"
WATCHER_KEY = "GitSavvy.theme_generator"

_provided_styles: dict[str, tuple[ScopedStyle, ...]] = {}
_settings_watchers: dict[str, SettingsWatcher] = {}
_watchers_started = False
_used: dict[int, dict[str, str]] = {}  # Live view id -> sources seen this session
_last_requested: dict[str, str] = {}  # One shared output per basename, even for different sources.
_initialized = False
_ready: dict[str, str | None] = {}  # Output filename -> last sampled input stamp
_pending: dict[str, Future[None]] = {}  # A sampled output may still be queued for disk.
_settling: dict[str, tuple[str, str]] = {}  # Debounce external changes by output name.
_scheme_executor = ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="GitSavvyColorScheme"
)


def enqueue_scheme_task(
    fn: Callable[P, T],
    *args: P.args,
    **kwargs: P.kwargs
) -> Future[T]:
    future = _scheme_executor.submit(fn, *args, **kwargs)
    future.add_done_callback(report_scheme_task_error)
    return future


def report_scheme_task_error(future: Future[T]) -> None:
    error = future.exception()
    if error:
        enqueue_on_ui(_ready.clear)  # Retry failed writes on the next settings change.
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
        invalidate_styles()


def start_watchers() -> None:
    """Prewarm syntax defaults and restored views, and prune previous sessions' output."""
    global _watchers_started
    if _watchers_started:
        return

    _watchers_started = True
    watch_settings("Preferences.sublime-settings", COLOR_SCHEME_SETTINGS)
    watch_settings("GitSavvy.sublime-settings", ("colors",), invalidate_styles)
    for syntax_name in _provided_styles:
        watch_syntax_settings(syntax_name)
    enqueue_on_ui(initialize_schemes)


def initialize_schemes() -> None:
    global _initialized
    if not _watchers_started:
        return
    for window in sublime.windows():
        for view in window.views():
            if GsSchemeWatcher.is_applicable(view.settings()):
                watch_view(view)

    sources = cached_sources()
    if app_state.get(STYLE_FINGERPRINT_KEY) == style_fingerprint(_provided_styles):
        previous = app_state.get(GENERATED_SCHEMES_KEY, {})
        for name in sources:
            record = previous.get(name) if isinstance(previous, dict) else None
            if isinstance(record, dict):
                _ready[name] = record.get("inputs")

    prune_unused(sources)
    _initialized = True


def stop_watchers() -> None:
    global _watchers_started, _initialized
    for watcher in list(_settings_watchers.values()):
        watcher.stop()
    _settings_watchers.clear()
    for window in sublime.windows():
        for view in window.views():
            if view.id() in _used:
                view.settings().clear_on_change(WATCHER_KEY)
    _watchers_started = _initialized = False
    _used.clear()
    _last_requested.clear()
    _ready.clear()
    _pending.clear()
    _settling.clear()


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
            and scheme.startswith("Packages/User/GitSavvy/")
            and LEGACY_SCHEME_NAME.fullmatch(scheme[len("Packages/User/GitSavvy/"):])
        ):
            settings.erase(setting_name)


class GsSchemeWatcher(ViewEventListener):
    @classmethod
    def is_applicable(cls, settings: sublime.Settings) -> bool:
        syntax = settings.get("syntax", "")
        return (
            isinstance(syntax, str) and syntax.startswith("Packages/GitSavvy/")
            and os.path.splitext(os.path.basename(syntax))[0] in _provided_styles
        )

    @classmethod
    def applies_to_primary_view_only(cls) -> bool:
        return False

    def __init__(self, view: sublime.View) -> None:
        super().__init__(view)
        if _watchers_started:
            watch_view(view)

    def on_activated(self) -> None:
        if _initialized:
            ensure_schemes(view_schemes(self.view.settings()))

    def on_close(self) -> None:
        forget_view(self.view)


def watch_view(view: sublime.View) -> None:
    settings = view.settings()
    sources = view_schemes(settings)
    history = _used.setdefault(view.id(), {})
    history.update(sources)

    def changed() -> None:
        nonlocal sources
        if not GsSchemeWatcher.is_applicable(settings):
            forget_view(view)
        elif (current := view_schemes(settings)) != sources:
            sources = current
            history.update(current)
            if _initialized:
                ensure_schemes(current)

    settings.clear_on_change(WATCHER_KEY)
    settings.add_on_change(WATCHER_KEY, changed)
    if _initialized:
        # A newly created view may already be active when it acquires our syntax.
        ensure_schemes(sources)


def forget_view(view: sublime.View) -> None:
    view.settings().clear_on_change(WATCHER_KEY)
    if _used.pop(view.id(), None) is not None and _initialized:
        prune_unused(cached_sources())


def on_post_save_color_scheme(path: str) -> None:
    name = normalize_scheme_name(os.path.basename(path))
    if not _watchers_started or not name or Path(path) == output_directory() / name:
        return
    if name in cached_sources():
        def resample() -> None:
            if _watchers_started:
                _ready.pop(name, None)
                sources = cached_sources()
                if name in sources:
                    confirm_scheme(name, sources[name])

        sublime.set_timeout(resample, 300)


def invalidate_styles() -> None:
    _ready.clear()
    schedule_refresh()


def refresh() -> None:
    if not _initialized:
        return
    ensure_schemes(cached_sources())


def cached_sources() -> dict[str, str]:
    sources: dict[str, str] = {}
    held = [effective_color_schemes(syntax_name) for syntax_name in _provided_styles]
    held.extend(_used.values())
    for group in held:
        for name, source in group.items():
            # A sweep or delayed confirmation must not override the last view's
            # choice just because another view was registered later.
            if name not in sources or sources[name] != _last_requested.get(name):
                sources[name] = source
    return sources


def prune_unused(sources: Mapping[str, str]) -> None:
    keep = ensure_schemes(sources)
    for name in _last_requested.keys() - sources.keys():
        del _last_requested[name]
    for name in _ready.keys() - keep:
        del _ready[name]
        _pending.pop(name, None)
        _settling.pop(name, None)
    enqueue_scheme_task(prune_outputs, keep)


def ensure_schemes(sources: Mapping[str, str], *, settled: str | None = None) -> set[str]:
    _last_requested.update(sources)
    keep = set()
    missing = {}
    stamps = {}
    directory = output_directory()
    for name, source in sources.items():
        stamp = scheme_input_stamp(source, "GitSavvy")
        previous = _ready.get(name)
        if stamp is not None:
            if stamp == previous and output_is_current(directory, name, stamp):
                _settling.pop(name, None)
                keep.add(name)
                continue
            if _initialized and previous is not None and previous != stamp and stamp != settled:
                recheck_after_reload(name, source, stamp)
                keep.add(name)
                continue
        _settling.pop(name, None)
        has_base, selectors = read_scheme_inputs(source)
        if has_base:
            keep.add(name)
            missing[name] = (source, selectors)
            stamps[name] = stamp
        else:
            _ready.pop(name, None)

    render_missing(missing, stamps)
    return keep


def recheck_after_reload(name: str, source: str, stamp: str) -> None:
    # The filesystem can already have new bytes while style_for_scope still
    # sees the previous native palette. Don't certify that sample on this turn.
    ticket = (source, stamp)
    if _settling.get(name) == ticket:
        return
    _settling[name] = ticket

    def recheck() -> None:
        if _settling.get(name) is ticket:
            del _settling[name]
            if cached_sources().get(name) == source:
                confirm_scheme(name, source, settled=stamp)

    sublime.set_timeout(recheck, 300)


def confirm_scheme(name: str, source: str, *, settled: str | None = None) -> None:
    keep = ensure_schemes({name: source}, settled=settled)
    if name not in keep:
        # Another held spelling can still refer to the same output file.
        enqueue_scheme_task(prune_outputs, set(cached_sources()) - {name}, {name})


def output_is_current(directory: Path, name: str, stamp: str) -> bool:
    pending = _pending.get(name)
    if pending is not None and not pending.done():
        return True
    _pending.pop(name, None)
    records = app_state.get(GENERATED_SCHEMES_KEY, {})
    record = records.get(name) if isinstance(records, dict) else None
    if not isinstance(record, dict) or record.get("inputs") != stamp:
        return False
    output = output_stamp(directory / name)
    return output is not None and record.get("output") == output


def output_stamp(path: Path) -> str | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return f"{st.st_mtime_ns}:{st.st_size}"


def render_missing(
    missing: Mapping[str, tuple[str, set[str]]], stamps: Mapping[str, str | None]
) -> None:
    if not missing:
        return
    window = sublime.active_window()
    if not window:
        return

    styles = _provided_styles.copy()
    # style_for_scope belongs to a view. Never switch a user's view to
    # sample the other auto mode or a syntax-specific scheme.
    contents = {}
    probe = window.create_output_panel(SCHEME_PROBE_PANEL, unlisted=True)
    try:
        for filename, (source, selectors) in missing.items():
            probe.settings().set("color_scheme", source)
            contents[filename] = render_scheme(probe, source, styles, selectors)
    finally:
        window.destroy_output_panel(SCHEME_PROBE_PANEL)
    job = enqueue_scheme_task(synchronize_color_schemes, contents, style_fingerprint(styles), stamps)
    _pending.update(dict.fromkeys(stamps, job))
    _ready.update(stamps)


def style_fingerprint(styles: dict[str, tuple[ScopedStyle, ...]]) -> str:
    # Keep declaration order: it determines the order of the rendered rules.
    inputs = (RENDERER_VERSION, sublime.version(), styles, app_settings.get("colors", {}), default_colors())
    return hashlib.sha256(json.dumps(inputs).encode("utf-8")).hexdigest()


def synchronize_color_schemes(
    contents: Mapping[str, str], fingerprint: str, stamps: Mapping[str, str | None]
) -> None:
    directory = output_directory()
    directory.mkdir(parents=True, exist_ok=True)
    previous = app_state.get(GENERATED_SCHEMES_KEY, {})
    records = (
        previous.copy() if isinstance(previous, dict) and app_state.get(STYLE_FINGERPRINT_KEY) == fingerprint
        else {}
    )
    for filename, rendered in contents.items():
        path = directory / filename
        if LEGACY_SCHEME_NAME.fullmatch(filename):
            continue
        data = rendered.encode("utf-8")
        record = {"inputs": stamps[filename], "digest": hashlib.sha256(data).hexdigest()}
        before = output_stamp(path)
        if before is not None and records.get(filename) == dict(record, output=before):
            continue
        if path.exists():
            if not path.is_file():
                continue
            existing = path.read_bytes()
            if not existing.startswith(OWN_HEADERS):
                records.pop(filename, None)
                continue
            if existing != data:
                write_file(str(path), rendered)
        else:
            write_file(str(path), rendered)
        records[filename] = dict(record, output=output_stamp(path))

    if records != previous:
        app_state.set(GENERATED_SCHEMES_KEY, records)
    if app_state.get(STYLE_FINGERPRINT_KEY) != fingerprint:
        app_state.set(STYLE_FINGERPRINT_KEY, fingerprint)


def prune_outputs(keep: set[str], candidates: set[str] | None = None) -> None:
    directory = output_directory()
    names = candidates if candidates is not None else {
        path.name for path in directory.glob("*" + OUTPUT_EXTENSION)
    }
    # On a case-insensitive macOS volume, PosixPath equality doesn't tell us
    # whether an unlisted spelling in the keep-set is the same file.
    aliases = [directory / name for name in keep - names if (directory / name).is_file()]
    for name in names - keep:
        path = directory / name
        if LEGACY_SCHEME_NAME.fullmatch(name) or not path.is_file():
            continue
        if not any(path.samefile(alias) for alias in aliases) and path.read_bytes().startswith(OWN_HEADERS):
            path.unlink()
    previous = app_state.get(GENERATED_SCHEMES_KEY, {})
    retained = {
        name: record for name, record in previous.items()
        if name in keep or (candidates is not None and name not in candidates)
    } if isinstance(previous, dict) else {}
    if retained != previous:
        app_state.set(GENERATED_SCHEMES_KEY, retained)


def output_directory() -> Path:
    return Path(sublime.packages_path()) / "User" / "GitSavvy"


def render_scheme(
    view: sublime.View,
    source: str,
    provided_styles: Mapping[str, Sequence[ScopedStyle]] | None = None,
    selectors: set[str] | None = None
) -> str:
    if provided_styles is None:
        provided_styles = _provided_styles.copy()

    styles: list[ScopedStyle] = []
    for syntax_name in provided_styles:
        for style in provided_styles[syntax_name]:
            if style not in styles:
                styles.append(style)

    scheme_name = os.path.splitext(os.path.basename(source))[0]
    if selectors is None:
        _, selectors = read_scheme_inputs(source)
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


def read_scheme_inputs(source: str) -> tuple[bool, set[str]]:
    """Check for a base and collect authored selectors in one pass."""
    name = Path(source).stem
    filename = name + OUTPUT_EXTENSION
    own = "Packages/User/GitSavvy/" + filename
    resources = [path for path in sublime.find_resources(filename) if path != own]
    legacy = source.lower().endswith(".tmtheme")
    resources.extend(sublime.find_resources(name + ".tmTheme"))

    has_base = False
    selectors: set[str] = set()
    for path in resources:
        try:
            if path.lower().endswith(".tmtheme"):
                # Other same-name tmThemes can establish base eligibility, but
                # only the selected legacy source contributes authored selectors.
                selected = legacy and (not source.startswith("Packages/") or path == source)
                if has_base and not selected:
                    continue
                scheme = plistlib.loads(sublime.load_binary_resource(path))
                rules = scheme.get("settings", [])
                has_base |= any(
                    isinstance(r, dict) and not r.get("scope")
                    and isinstance(r.get("settings"), dict) and r["settings"]
                    for r in rules
                )
                if not selected:
                    continue
            else:
                scheme = sublime.decode_value(sublime.load_resource(path))
                settings = scheme.get("globals")
                has_base |= isinstance(settings, dict) and bool(settings)
                rules = scheme.get("rules", [])
            selectors.update(
                r["scope"] for r in rules if isinstance(r, dict) and isinstance(r.get("scope"), str)
            )
        except (
            OSError, ValueError, AttributeError, TypeError, plistlib.InvalidFileException,
            ExpatError
        ) as e:
            print(f"GitSavvy: could not read color scheme {path}: {e}")
    return has_base, selectors


def style_properties(
    style: ScopedStyle, view: sublime.View, scheme_name: str, background: str
) -> dict[str, str]:
    properties: dict[str, str] = {}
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
        value = value.strip()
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

    return view_schemes({
        key: syntax_settings.get(key, preferences.get(key))
        for key in COLOR_SCHEME_SETTINGS
    })


def view_schemes(settings: ReadableSettings) -> dict[str, str]:
    color_scheme = settings.get("color_scheme")
    schemes: tuple[object, ...]
    if color_scheme == "auto":
        schemes = (
            settings.get("light_color_scheme"),
            settings.get("dark_color_scheme"),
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


def watch_settings(
    settings_name: str, keys: Sequence[str], on_change: Callable[[], None] | None = None
) -> None:
    if settings_name in _settings_watchers:
        return
    _settings_watchers[settings_name] = SettingsWatcher(
        sublime.load_settings(settings_name),
        keys,
        on_change or schedule_refresh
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
        self.values = self.current_values()
        settings.clear_on_change(WATCHER_KEY)
        settings.add_on_change(WATCHER_KEY, self.check_for_changes)

    def stop(self) -> None:
        self.settings.clear_on_change(WATCHER_KEY)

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


def resolve_style_value(value: str, view: sublime.View, background: str) -> str:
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
