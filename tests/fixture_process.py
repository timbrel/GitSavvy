"""Noninteractive subprocesses launched by test fixtures, not GitSavvy itself."""
from functools import lru_cache, partial
import os
import shutil
import subprocess
from unittest import SkipTest


# Sublime is a GUI process. Redirecting pipes alone still allocates a console.
NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
run = partial(subprocess.run, creationflags=NO_WINDOW)
check_output = partial(subprocess.check_output, creationflags=NO_WINDOW)


@lru_cache(maxsize=1)
def python_executable() -> str:
    launcher = shutil.which("python3") or shutil.which("python")
    if not launcher:
        raise RuntimeError("The subprocess fixtures need Python on PATH")
    # The lifecycle tests need the interpreter itself, not a launcher process.
    return check_output([
        launcher, "-c", "import sys; print(getattr(sys, '_base_executable', sys.executable))"
    ], text=True, timeout=20).strip()


def require_reftable() -> None:
    if not _supports_reftable():
        raise SkipTest("Reftable repositories require Git 2.45+")


@lru_cache(maxsize=1)
def _supports_reftable() -> bool:
    version = check_output(["git", "version"], text=True, timeout=20).split()[2]
    return tuple(map(int, version.split(".")[:2])) >= (2, 45)
