from __future__ import annotations
from contextlib import contextmanager
from functools import wraps
from glob import glob
from itertools import count
import os
import signal
import subprocess
import sys
import time
import threading
import traceback
from types import SimpleNamespace

import sublime

from . import runtime
from .settings import app_settings
from .types import FullPath


from typing import Callable, Iterator, Optional, Sequence, Type, TypeVar, TYPE_CHECKING
T = TypeVar("T")

super_key = "super" if sys.platform == "darwin" else "ctrl"

if TYPE_CHECKING:
    from typing_extensions import ParamSpec
    P = ParamSpec("P")


@contextmanager
def print_runtime(message):
    # type: (str) -> Iterator[None]
    start_time = time.perf_counter()
    yield
    end_time = time.perf_counter()
    duration = round((end_time - start_time) * 1000)
    thread_name = threading.current_thread().name[0]
    print('{} took {}ms [{}]'.format(message, duration, thread_name))


@contextmanager
def measure_runtime():
    start_time = time.perf_counter()
    ms = SimpleNamespace()
    yield ms
    end_time = time.perf_counter()
    duration = round((end_time - start_time) * 1000)
    ms.get = lambda: duration


def print_runtime_marks():
    # type: () -> Callable[[str], None]
    start_time = time.perf_counter()

    def print_mark(message):
        # type: (str) -> None
        end_time = time.perf_counter()
        duration = round((end_time - start_time) * 1000)
        thread_name = threading.current_thread().name[0]
        print('{} after {}ms [{}]'.format(message, duration, thread_name))

    return print_mark


class timer:
    def __init__(self):
        self._start_time = time.perf_counter()

    def passed(self, ms):
        # type: (int) -> bool
        cur_time = time.perf_counter()
        duration = (cur_time - self._start_time) * 1000
        return duration > ms


@contextmanager
def eat_but_log_errors(exception=Exception):
    # type: (Type[Exception]) -> Iterator[None]
    try:
        yield
    except exception:
        traceback.print_exc()


def hprint(msg):
    # type: (str) -> None
    """Print help message for e.g. a failed action"""
    # Note this does a plain and boring print. We use it to
    # mark some usages of print throughout the code-base.
    # We later might find better ways to show these help
    # messages to the user.
    print(msg)


def uprint(msg):
    # type: (str) -> None
    """Print help message for undoing actions"""
    # Note this does a plain and boring print. We use it to
    # mark some usages of print throughout the code-base.
    # We later might find better ways to show these help
    # messages to the user.
    print(msg)


@contextmanager
def safe_open(filename, mode, *args, **kwargs):
    try:
        with open(filename, mode, *args, **kwargs) as file:
            yield file
    except PermissionError as e:
        sublime.ok_cancel_dialog("GitSavvy could not access file: \n{}".format(e))
        raise e
    except OSError as e:
        sublime.ok_cancel_dialog("GitSavvy encountered an OS error: \n{}".format(e))
        raise e


def destructive(description: str) -> "Callable[[Callable[P, T]], Callable[P, Optional[T]]]":
    def decorator(fn: "Callable[P, T]") -> "Callable[P, Optional[T]]":
        @wraps(fn)
        def wrapped_fn(*args: "P.args", **kwargs: "P.kwargs") -> Optional[T]:
            if app_settings.get("prompt_before_destructive_action"):
                message = (
                    "You are about to {desc}.  "
                    "This is a destructive action.  \n\n"
                    "Are you SURE you want to do this?  \n\n"
                    "(you can disable this prompt in "
                    "GitSavvy settings)").format(desc=description)
                if not sublime.ok_cancel_dialog(message):
                    return None

            return fn(*args, **kwargs)
        return wrapped_fn
    return decorator


def flash(view, message):
    # type: (sublime.View, str) -> None
    """ Flash status message on view's window. """
    window = view.window()
    if window:
        window.status_message(message)


HIGHLIGHT_REGION_KEY = "GS.flashs.{}"
DURATION = 0.4
STYLE = {"scope": "git_savvy.graph.dot", "flags": sublime.RegionFlags.NO_UNDO}


def flash_regions(view, regions, key="default"):
    # type: (sublime.View, Sequence[sublime.Region], str) -> None
    region_key = HIGHLIGHT_REGION_KEY.format(key)
    view.add_regions(region_key, regions, **STYLE)  # type: ignore[arg-type]

    sublime.set_timeout(
        runtime.throttled_by_key((view.id(), region_key), erase_regions, view, region_key),
        int(DURATION * 1000)
    )


def erase_regions(view, region_key):
    # type: (sublime.View, str) -> None
    view.erase_regions(region_key)


def yes_no_switch(name, value):
    # type: (str, Optional[bool]) -> Optional[str]
    assert name.startswith("--")
    if value is None:
        return None
    if value:
        return name
    return "--no-{}".format(name[2:])


def just(value: T) -> Callable[..., T]:
    return lambda: value


def focus_view(view):
    # type: (sublime.View) -> None
    window = view.window()
    if not window:
        return

    group, _ = window.get_view_index(view)
    window.focus_group(group)
    window.focus_view(view)


if int(sublime.version()) < 4000:
    from Default import history_list  # type: ignore

    def add_selection_to_jump_history(view):
        history_list.get_jump_history_for_view(view).push_selection(view)

else:
    def add_selection_to_jump_history(view):
        view.run_command("add_jump_record", {
            "selection": [(r.a, r.b) for r in view.sel()]
        })


def line_indentation(line):
    # type: (str) -> int
    return len(line) - len(line.lstrip())


STARTUPINFO = None
if sys.platform == "win32":
    # Git uses pipes; avoid allocating a hidden Windows console for every call.
    GIT_CREATIONFLAGS = subprocess.CREATE_NO_WINDOW
    STARTUPINFO = subprocess.STARTUPINFO()
    STARTUPINFO.dwFlags |= subprocess.STARTF_USESHOWWINDOW
else:
    GIT_CREATIONFLAGS = 0


def open_worktree_in_new_window(
    path: str, *, then: Callable[[sublime.Window], None] | None = None
) -> None:
    project_files = glob(os.path.join(path, "*.sublime-project"))
    if len(project_files) != 1:
        open_folder_in_new_window(path, then=then)
        return

    project_file = project_files[0]
    current_windows = set(sublime.windows())
    sublime.active_window().run_command("open_project_or_workspace", {
        "file": project_file,
        "new_window": True
    })
    if then:
        def is_project_window(window: sublime.Window) -> bool:
            return bool(
                (candidate := window.project_file_name())
                and os.path.normcase(candidate) == os.path.normcase(project_file)
            )

        wait_for_new_window(current_windows, is_project_window, then)


def open_folder_in_new_window(
    path: str, *, then: Callable[[sublime.Window], None] | None = None
) -> None:
    current_windows = set(sublime.windows())
    bin = get_sublime_executable()
    cmd = [bin, path]
    subprocess.Popen(cmd, startupinfo=STARTUPINFO)

    if then:
        wait_for_new_window(
            current_windows,
            lambda window: path in window.folders(),
            then
        )


def wait_for_new_window(
    current_windows: set[sublime.Window],
    predicate: Callable[[sublime.Window], bool],
    kont: Callable[[sublime.Window], None]
) -> None:
    @runtime.on_worker
    def search(tries=5):
        for window in set(sublime.windows()) - current_windows:
            if predicate(window):
                kont(window)
                return

        if tries:
            sublime.set_timeout(lambda: search(tries - 1), 10)

    search()


def get_sublime_executable() -> str:
    executable_path = sublime.executable_path()
    if sublime.platform() == "osx":
        app_path = executable_path[: executable_path.rfind(".app/") + 5]
        executable_path = app_path + "Contents/SharedSupport/bin/subl"

    return executable_path


def kill_proc(proc: subprocess.Popen) -> None:
    if sys.platform == "win32":
        # terminate would not kill process opened by the shell cmd.exe,
        # it will only kill cmd.exe leaving the child running
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        subprocess.Popen(
            "taskkill /PID %d /T /F" % proc.pid,
            startupinfo=startupinfo)
    else:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.terminate()


def abort_proc(proc: Optional[subprocess.Popen]) -> None:
    if proc:
        proc.aborted_by_user = True  # type: ignore[attr-defined]
    try_kill_proc(proc)


def try_kill_proc(proc: Optional[subprocess.Popen]) -> None:
    if proc:
        try:
            kill_proc(proc)
        except ProcessLookupError:
            pass
        proc.got_killed = True  # type: ignore[attr-defined]


def proc_has_been_killed(proc: subprocess.Popen) -> bool:
    return getattr(proc, "got_killed", False)


def proc_has_been_aborted_by_user(proc: subprocess.Popen) -> bool:
    return getattr(proc, "aborted_by_user", False)


# `realpath` also supports `bytes` and we don't, hence the indirection
def resolve_path(path: str) -> FullPath:
    return FullPath(os.path.realpath(path))


def paths_upwards(path: FullPath) -> Iterator[FullPath]:
    while True:
        yield path
        path, name = os.path.split(path)  # type: ignore[assignment]
        if not name or path == "/":
            break


class Counter:
    """Thread-safe, lockless counter.

    Implementation idea from @grantjenks
    https://github.com/jd/fastcounter/issues/2#issue-548504668
    """
    def __init__(self):
        self._incs = count()
        self._decs = count()

    def inc(self):
        next(self._incs)

    def dec(self):
        next(self._decs)

    def count(self) -> int:
        return next(self._incs) - next(self._decs)
