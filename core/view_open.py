"""Keep work done before a view exists with the view that actually opens."""
from __future__ import annotations

from contextlib import closing, contextmanager, ExitStack
from typing import Callable, Generic, Iterator, TypeVar

import sublime

from .exceptions import AbortedGitCall
from .git_command import GitContext
from .git_future import run_as_abortable_future
from .history_navigation import HistoryTrail, PendingNavigation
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
        self, window: sublime.Window, origin: sublime.View | None,
        prepare: Callable[[GitContext, HistoryTrail | None], T]
    ) -> None:
        self.context = GitContext(window, origin)
        with ExitStack() as opening:
            self._navigation = opening.enter_context(closing(PendingNavigation(origin)))
            self._history = opening.enter_context(closing(OpeningHistory(self.context)))

            def load() -> T:
                with self._history.during(self.context):
                    return prepare(self.context, self._navigation.trail)

            self.future = run_as_abortable_future(load)
            self._opening = opening.pop_all()

    @contextmanager
    def result(self) -> Iterator[T]:
        with self._opening:
            if self._history.cursor.closed:
                raise AbortedGitCall("Preparation already closed", show_panel=False)
            yield self.future.result()

    def attach(self, view: sublime.View, *, reused: bool = False) -> bool:
        """Keep an existing view's walk if this open had no historical origin."""
        inherited = self._navigation.attach(view)
        if reused and not inherited:
            return False
        self._history.attach(view)
        return True

    def abort(self) -> None:
        self._opening.close()
        self.future.abort()
