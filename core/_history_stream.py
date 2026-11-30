"""Cancellable, record-at-a-time git log transport. No navigation state."""
from __future__ import annotations

import os
import re
from subprocess import Popen
from typing import BinaryIO, Callable, Generator, Iterable, Iterator, TYPE_CHECKING

from . import debug
from .exceptions import AbortedGitCall, GitSavvyError
from .file_history import FileHistoryEntry, FileStatus, date_from_committer_date
from .runtime import run_as_future
from .types import FullPath, ShortHash, ShortPath
from .utils import proc_has_been_aborted_by_user, try_kill_proc

if TYPE_CHECKING:
    from .git_command import _GitCommand


CHUNK_SIZE = 65536


def stream_history(
    cmd: _GitCommand, start: str, filename: FullPath | None, limit: int,
    got_proc: Callable[[Popen], None], *, skip: int = 0
) -> Generator[FileHistoryEntry, None, None]:
    """Yield complete commits, optionally following filename from start through renames.

    On first iteration, register the child with got_proc before reading. Use
    abort_proc on it to interrupt a blocked read. Exhaust or close this generator
    to reap the process; closing after a prefix deliberately skips exit checks.
    """
    encodings = cmd.get_encoding_candidates()
    args = (
        "log", "--topo-order", "--format=%x1e%h%x1f%ci%x1f%s", "-z",
        "--no-color", "--no-show-signature", "--root", f"--max-count={limit}",
        *((f"--skip={skip}",) if skip else ()),
        *(("--follow", "--name-status", start, "--", filename) if filename is not None else (start, "--")),
    )
    proc = cmd.git(
        *args, just_the_proc=True, show_panel=False, show_panel_on_error=False,
        custom_environ={"GIT_LITERAL_PATHSPECS": "1", "GIT_FLUSH": "1"},
    )
    error = ""
    stderr = b""
    with proc:
        stderr_task = None
        try:
            got_proc(proc)
            proc.stdin.close()
            stderr_task = run_as_future(_stderr_tail, proc.stderr)
            chunks = iter(lambda: os.read(proc.stdout.fileno(), CHUNK_SIZE), b"")
            try:
                def decode(raw: bytes) -> str:
                    return cmd.try_decode(raw, encodings)[0]

                for entry in _entries(chunks, decode, file_history=filename is not None):
                    if proc_has_been_aborted_by_user(proc):
                        break
                    yield entry
                else:
                    proc.wait()
            except (ValueError, OSError) as exc:
                error = str(exc)
        finally:
            # Also runs on generator.close(), registration failure or a bad record.
            if proc.poll() is None:
                try_kill_proc(proc)
            if stderr_task:
                try:
                    stderr = stderr_task.result()
                except OSError as exc:
                    error = str(exc)

    aborted = proc_has_been_aborted_by_user(proc)
    if aborted or error or proc.returncode:
        diagnostic = cmd.lax_decode_(encodings, stderr)
        detail = (
            "Aborted by user." if aborted else
            "\n".join(filter(None, [error, diagnostic])) or f"exit code: {proc.returncode}"
        )
        exception = AbortedGitCall if aborted else GitSavvyError
        raise exception(
            f"$ {debug.pretty_git_command(args)}\n\n{detail}",
            cmd=proc.args, stderr=diagnostic or detail, show_panel=False, window=cmd.some_window(),
        )


def _entries(
    chunks: Iterable[bytes], decode: Callable[[bytes], str], *, file_history: bool = True
) -> Iterator[FileHistoryEntry]:
    fields = _nul_fields(chunks)
    for header in fields:
        match = re.fullmatch(rb"\x1e([0-9a-f]+)\x1f([^\x1f]+)\x1f(.*)", header, re.DOTALL)
        if not match:
            raise ValueError("Invalid file history header")
        entry = FileHistoryEntry(
            ShortHash(match[1].decode("ascii")), date_from_committer_date(decode(match[2])), decode(match[3]), None
        )
        if not file_history:
            yield entry
            continue
        mode = next(fields, b"")
        if not re.fullmatch(rb"\n(?:[RC][0-9]+|M[0-9]*|[ADTUXB])", mode):
            raise ValueError("Missing or invalid file history status")

        # --follow with one literal file produces one status. Its arity, not
        # the next header (which may be far away), terminates this record.
        source = next(fields, b"")
        paired = mode[1:2] in (b"R", b"C")
        target = next(fields, b"") if paired else None
        if not source or target == b"":
            raise ValueError("Missing file history path")
        yield entry._replace(status=FileStatus(
            mode[1:].decode("ascii"), ShortPath(decode(source)), ShortPath(decode(target)) if target else None
        ))


def _nul_fields(chunks: Iterable[bytes]) -> Iterator[bytes]:
    pending = bytearray()
    for chunk in chunks:
        *complete, tail = chunk.split(b"\0")
        for field in complete:
            pending.extend(field)
            yield bytes(pending)
            pending.clear()
        pending.extend(tail)
    if pending:
        raise ValueError("Truncated file history field")


def _stderr_tail(pipe: BinaryIO) -> bytes:
    tail = b""
    while chunk := pipe.read(CHUNK_SIZE):
        tail = (tail + chunk)[-CHUNK_SIZE:]
    return tail
