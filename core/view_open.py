"""Keep work done before a view exists with the view that actually opens."""
from __future__ import annotations

from contextlib import closing, contextmanager
from typing import Callable, Generic, Iterator, TypeVar

import sublime

from .exceptions import AbortedGitCall
from .git_command import GitContext
from .git_future import run_as_abortable_future
from .history_navigation import PendingOpen


T = TypeVar("T")


class ViewPreparation(Generic[T]):
    def __init__(
        self, window: sublime.Window, origin: sublime.View | None,
        prepare: Callable[[GitContext, PendingOpen], T]
    ) -> None:
        self.context = GitContext(window, origin)
        self._pending = PendingOpen(self.context)
        try:
            self.future = run_as_abortable_future(prepare, self.context, self._pending)
        except BaseException:
            self._pending.close()
            raise

    @contextmanager
    def result(self) -> Iterator[T]:
        with closing(self._pending):
            if self._pending.closed:
                raise AbortedGitCall("Preparation already closed", show_panel=False)
            yield self.future.result()

    def attach(self, view: sublime.View, *, reused: bool = False) -> bool:
        return self._pending.attach(view, reused=reused)

    def abort(self) -> None:
        self._pending.close()
        self.future.abort()
