"""Select the navigation cursor for a Git operation, including work done before opening a view."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator, TYPE_CHECKING

import sublime

from .history_navigation import navigation_for
from .history_pages import HistoryCursor, HistoryPages

if TYPE_CHECKING:
    from .git_command import GitContext, _GitCommand


_opening: ContextVar[tuple[_GitCommand, HistoryCursor] | None] = ContextVar("opening_history", default=None)


def history_for(cmd: _GitCommand) -> HistoryCursor | None:
    # Opening may run on a worker before there is a destination view. Limit
    # this binding to the callback; unrelated/reentrant commands use their view.
    opening = _opening.get()
    if opening and opening[0] is cmd:
        return opening[1]
    view = getattr(cmd, "view", None)
    return cursor_for(view) if view is not None else None


def cursor_for(view: sublime.View) -> HistoryCursor:
    return navigation_for(view).pages.cursor(view)


class OpeningHistory:
    """Keep this open independently cancellable until its destination is known."""

    def __init__(self, cmd: GitContext) -> None:
        source = history_for(cmd)
        self.cursor = source.fork() if source else HistoryCursor(HistoryPages())

    @contextmanager
    def during(self, cmd: GitContext) -> Iterator[None]:
        token = _opening.set((cmd, self.cursor))
        try:
            yield
        finally:
            _opening.reset(token)

    def attach(self, view: sublime.View) -> None:
        cursor_for(view).follow(self.cursor)

    def close(self) -> None:
        self.cursor.close()
