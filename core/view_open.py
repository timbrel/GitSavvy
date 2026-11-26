"""Keep work done before a view exists with the view that actually opens."""
from __future__ import annotations

from contextlib import closing
from typing import Callable, Generic, TypeVar

import sublime

from .git_command import GitContext
from .git_future import run_as_abortable_future
from .history_reads import OpeningHistory


T = TypeVar("T")


def open_view(
    window: sublime.Window, origin: sublime.View | None, display: Callable[[GitContext], sublime.View]
) -> sublime.View:
    cmd = GitContext(window, origin)
    with closing(OpeningHistory(cmd)) as history:
        with history.during(cmd):
            view = display(cmd)
        history.attach(view)
        return view


class ViewPreparation(Generic[T]):
    def __init__(
        self, window: sublime.Window, origin: sublime.View | None, prepare: Callable[[GitContext], T]
    ) -> None:
        self.context = GitContext(window, origin)
        self._history = OpeningHistory(self.context)

        def load() -> T:
            with self._history.during(self.context):
                return prepare(self.context)

        self.future = run_as_abortable_future(load)

    def display(self, show: Callable[[GitContext, T], sublime.View | None]) -> sublime.View | None:
        """Return the populated view, or None if the result wasn't needed."""
        with closing(self._history):
            view = show(self.context, self.future.result())
            if view is not None:
                self._history.attach(view)
            return view

    def abort(self) -> None:
        self._history.close()
        self.future.abort()
