from collections import defaultdict
from contextlib import contextmanager

import sublime
from sublime_plugin import TextCommand

from . import diff
from ..debug import dprint
from .. import intra_line_colorizer
from ..fns import filter_, unique
from ..history_navigation import reset_navigation
from GitSavvy.core.base_commands import GsWindowCommand
from ..runtime import enqueue_on_worker, ensure_on_ui, throttled
from ..view import replace_view_content, scroll_to_pt, y_offset


__all__ = (
    "gs_show_commit_info",
    "gs_show_commit_info_maximize_panel",
    "gs_show_commit_info_minimize_view",
)

from typing import DefaultDict, Dict, Iterator, List, Tuple
ViewportPosition = Tuple[float, float]
Selection = List[sublime.Region]


storage = defaultdict(dict)  # type: DefaultDict[sublime.View, Dict[str, Tuple[ViewportPosition, Selection]]]
PANEL_NAME = "show_commit_info"


def ensure_panel(window, name=PANEL_NAME, syntax="Packages/GitSavvy/syntax/show_commit.sublime-syntax"):
    # type: (sublime.Window, str, str) -> sublime.View
    output_view = window.find_output_panel(name)
    if output_view:
        return output_view

    output_view = window.create_output_panel(name)
    output_view.set_read_only(True)
    if syntax:
        output_view.set_syntax_file(syntax)
    output_view.settings().set("git_savvy.show_commit_view", True)
    return output_view


def show_panel(window: sublime.Window, name: str = PANEL_NAME) -> None:
    window.run_command("show_panel", {"panel": "output.{}".format(PANEL_NAME)})


def panel_is_visible(window, name=PANEL_NAME):
    # type: (sublime.Window, str) -> bool
    return window.active_panel() == "output.{}".format(name)


def panel_belongs_to_graph(panel):
    # type: (sublime.View) -> bool
    return panel.settings().get("git_savvy.show_commit_view.belongs_to_a_graph", False)


def ensure_panel_is_visible(window, name=PANEL_NAME):
    # type: (sublime.Window, str) -> None
    if not panel_is_visible(window, name):
        window.run_command("show_panel", {"panel": "output.{}".format(name)})


class gs_show_commit_info(GsWindowCommand):
    def run(self, commit_hash, file_path=None, from_log_graph=False):
        commit_hash = self.to_short_hash(commit_hash) if commit_hash else ""

        # We're running either blocking or lazy, and currently choose
        # automatically.  Generally, we run blocking to reduce multiple
        # UI changes in short times.  Since this panel is a companion
        # of either the graph view or a log menu panel, we e.g. run
        # *initially*, on first draw, blocking so that Sublime renders the
        # main view and this panel at once.
        # On the other hand: if the panel is open and just need to update,
        # we usually run "on_selection" or "on_highlight" change events,
        # and thus we need to be off the UI thread so the user can navigate
        # faster than we can actually render.
        if (
            not panel_is_visible(self.window) or
            ensure_panel(self.window).size() == 0
        ):
            self.run_impl(commit_hash, file_path, from_log_graph)
        else:
            enqueue_on_worker(throttled(self.run_impl, commit_hash, file_path, from_log_graph))

    def run_impl(self, commit_hash, file_path=None, from_log_graph=False):
        output_view = ensure_panel(self.window)
        settings = output_view.settings()
        settings.set("git_savvy.repo_path", self.repo_path)
        settings.set("git_savvy.show_commit_view.belongs_to_a_graph", from_log_graph)

        settings.set("result_file_regex", diff.FILE_RE)
        settings.set("result_line_regex", diff.LINE_RE)
        settings.set("result_base_dir", self.repo_path)

        if commit_hash:
            show_patch = self.app_settings.get("show_full_commit_info")
            show_diffstat = self.app_settings.get("show_diffstat")
            text = (
                self._read_commit_for_file(commit_hash, file_path, show_diffstat, show_patch, settings)
                if file_path else
                self.read_commit(commit_hash, None, show_diffstat, show_patch)
            )
        else:
            text = ''

        ensure_on_ui(_draw, self.window, output_view, text, commit_hash, from_log_graph)

    def _read_commit_for_file(self, commit_hash, file_path, show_diffstat, show_patch, settings):
        """
        Read a file-scoped commit, optimizing for adjacent commits using the
        same path.

        The output panel is reused for different graph/log views and for
        unrestricted commit info.  Keep one cache entry with the requested
        working-tree path plus the last path that successfully produced a
        file-scoped commit patch.  Only reuse the cached path if the requested
        working-tree path matches.
        """
        storage_key = "git_savvy.show_commit_info.file_path_cache"
        _requested_file_path, _successful_file_path = settings.get(storage_key, (None, None))
        candidates = unique(filter_(
            get_candidate()
            for get_candidate in (
                lambda: (
                    _successful_file_path
                    if _successful_file_path and _requested_file_path == file_path else
                    None
                ),
                lambda: file_path,
                lambda: self.check_path_from_head(file_path, commit_hash)
            )
        ))

        for candidate in candidates:
            text = self.read_commit(commit_hash, candidate, show_diffstat, show_patch)
            if text:
                settings.set(storage_key, [file_path, candidate])
                return text

        return ""


def _draw(window, view, text, commit, from_log_graph):
    # type: (sublime.Window, sublime.View, str, str, bool) -> None
    # The graph/log selection is a new entry, not a step by the panel.
    reset_navigation(view)
    with restore_viewport_position(view, commit):
        replace_view_content(view, text)

    intra_line_colorizer.annotate_intra_line_differences(view)

    # In case we reuse a hidden panel, show the panel *after* updating
    # the content to reduce visual flicker.  This is only ever useful
    # if `show_commit_info` is used to enhance a quick panel.  For the
    # graph view `_draw` effectively runs as a by-product of calling
    # `show_panel`, thus `ensure_panel_is_visible` is not needed in
    # that case.
    if not from_log_graph:
        ensure_panel_is_visible(window)


@contextmanager
def restore_viewport_position(view, next_commit):
    # type: (sublime.View, str) -> Iterator
    remember_view_state(view)
    view.settings().set("git_savvy.show_commit_view.commit", next_commit)
    yield
    restore_view_state(view, next_commit)


def remember_view_state(view):
    # type: (sublime.View) -> None
    prev_commit = view.settings().get("git_savvy.show_commit_view.commit")
    if prev_commit:
        storage[view][prev_commit] = (view.viewport_position(), [r for r in view.sel()])


def restore_view_state(view, next_commit):
    # type: (sublime.View, str) -> None
    prev_position, prev_sel = storage[view].get(next_commit, ((0, 0), [sublime.Region(0)]))
    view.set_viewport_position(prev_position, animate=False)
    view.sel().clear()
    view.sel().add_all(prev_sel)


class gs_show_commit_info_maximize_panel(TextCommand):
    def run(self, edit) -> None:
        view = self.view
        window = view.window()
        assert window

        settings = view.settings()
        commit_hash = settings.get("git_savvy.show_commit_view.commit")

        frozen_sel = [s for s in view.sel()]
        cursor = frozen_sel[0].b
        offset = y_offset(view, cursor)

        window.run_command("gs_show_commit", {"commit_hash": commit_hash})

        av = window.active_view()
        if av and av.settings().get("show_commit_view"):
            av.sel().clear()
            av.sel().add_all(frozen_sel)
            scroll_to_pt(av, cursor, offset)
        else:
            dprint(
                f"`gs_show_commit_info_maximize_panel`: active view ({av}) is not the "
                f"expected 'show_commit_info'-view.  Skip setting the selection.")


class gs_show_commit_info_minimize_view(TextCommand):
    def run(self, edit) -> None:
        view = self.view
        window = view.window()
        assert window

        settings = view.settings()
        commit_hash = settings.get("git_savvy.show_commit_view.commit")

        view.close()
        # If the view that receives the focus is a graph view, it may
        # open the panel automatically.  Hence we must check.
        if not panel_is_visible(window):
            av = window.active_view()
            is_graph_view = av and av.settings().get("git_savvy.log_graph_view")
            window.run_command("gs_show_commit_info", {
                "commit_hash": commit_hash,
                "from_log_graph": is_graph_view,
            })
            panel_view = ensure_panel(window)
            ensure_panel_is_visible(window)
            window.focus_view(panel_view)
