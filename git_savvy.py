import importlib.abc
import importlib.machinery
import sys
from contextlib import nullcontext
from types import ModuleType


# kiss-reloader
class InPlaceReloader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, modules):
        self.modules = modules
        self.loaders = {}

    def __enter__(self):
        return self.install()

    def __exit__(self, exc_type, exc_value, traceback):
        self.uninstall()

    def install(self):
        for name in self.modules:
            sys.modules.pop(name, None)

        self.clear_parent_module_attributes()
        sys.meta_path.insert(0, self)
        return self

    def uninstall(self):
        if self in sys.meta_path:
            sys.meta_path.remove(self)

    def find_spec(self, fullname, path=None, target=None):
        if fullname not in self.modules:
            return None

        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or spec.loader is None:
            return None

        self.loaders[fullname] = spec.loader
        spec.loader = self
        return spec

    def create_module(self, spec):
        return self.modules[spec.name]

    def exec_module(self, module):
        loader = self.loaders[module.__name__]
        if hasattr(loader, "exec_module"):
            loader.exec_module(module)
        else:
            loader.load_module(module.__name__)

    def clear_parent_module_attributes(self):
        for name, module in self.modules.items():
            parent_name, _, attr = name.rpartition(".")
            parent = self.modules.get(parent_name)
            if parent is None:
                parent = sys.modules.get(parent_name)
            if isinstance(parent, ModuleType) and getattr(parent, attr, None) is module:
                delattr(parent, attr)


def reloader(package_name=__spec__.parent, plugin_name=__name__):
    prefix = package_name + "."
    modules = {
        name: module
        for name, module in sys.modules.items()
        if name.startswith(prefix) and name != plugin_name
    }
    return InPlaceReloader(modules) if modules else nullcontext()


with reloader():
    import sublime

    from .core.global_events import *
    from .core.output_panel import *
    from .core.commands import *
    from .core.settings import _AppSettings, app_settings
    from .core.settings import *
    from .core.interfaces.all import *
    from .core.runtime import *
    from .core.caches import *
    from .github.commands import *
    from .gitlab.commands import *


UNUSED_APP_SETTINGS = (
    "graph_show_more_commit_info",
    "hide_help_menu",
    "show_remotes_in_branch_dashboard",
    "show_remotes_in_tags_dashboard",
)


def plugin_loaded() -> None:
    from .core import _history_pages, cat_file, git_activity, worker_occupancy
    from .core.theme_generator import start_watchers
    from .core.commands.context_menu import start_context_menu_watcher
    from .core.interfaces.multi_selector import reset_multiselections
    from .github import ci_status
    cat_file.start()
    _history_pages.start()
    reset_multiselections()
    git_activity.initialize()
    worker_occupancy.on_plugin_load()
    prepare_gitsavvy()
    start_watchers()
    start_context_menu_watcher()
    ci_status.start()


def plugin_unloaded() -> None:
    from contextlib import ExitStack
    from .core.history_navigation import shutdown_navigation
    from .core.theme_generator import shutdown_executor, stop_watchers
    from .core import _history_pages, app_state, cat_file, git_activity, worker_occupancy
    from .core.commands.context_menu import stop_context_menu_watcher
    from .github import ci_status
    try:
        with ExitStack() as cleanup:
            cleanup.callback(cat_file.shutdown)
            cleanup.callback(_history_pages.shutdown)
            shutdown_navigation()
    finally:
        worker_occupancy.on_plugin_unload()
        git_activity.shutdown()
        ci_status.stop()
        stop_context_menu_watcher()
        stop_watchers()
        shutdown_executor()
        app_state.save()


def prepare_gitsavvy() -> None:
    from .core import app_state, runtime, store
    from .core.interfaces import util as interface_util

    app_state.load()
    store.load_app_state()
    runtime.determine_thread_names()

    # Ensure all interfaces are ready.
    def prepare_views() -> None:
        interface_util.refresh_gitsavvy(sublime.active_window().active_view())

    sublime.set_timeout_async(prepare_views)

    warn_about_unused_app_settings(app_settings)
    if app_settings.get("load_additional_codecs"):
        sublime.set_timeout_async(reload_codecs)


def warn_about_unused_app_settings(settings: _AppSettings) -> None:
    for key in UNUSED_APP_SETTINGS:
        if settings.has(key):
            print(
                f'GitSavvy: The "{key}" setting is no longer used. '
                "GitSavvy now remembers this preference automatically; "
                "you may remove it from your settings file."
            )


def reload_codecs() -> None:
    fallback_encoding = app_settings.get("fallback_encoding")
    try:
        import imp, codecs, encodings
        imp.reload(encodings)
        imp.reload(codecs)
        codecs.getencoder(fallback_encoding)
    except (ImportError, LookupError):
        sublime.error_message(
            "You have enabled `load_additional_codecs` mode, but the "
            "`fallback_encoding` codec cannot load.  This probably means "
            "you don't have the Codecs33 package installed, or you've "
            "entered an unsupported encoding.")
