from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from textwrap import dedent
from unittest import TestCase

from GitSavvy.core.exceptions import AbortedGitCall, GitSavvyError
from GitSavvy.core.file_history_stream import _entries, stream_file_history
from GitSavvy.core.git_command import GitCommand
from GitSavvy.core.git_mixins.history import FileHistoryEntry, FileStatus
from GitSavvy.core.utils import abort_proc, STARTUPINFO


HEADER = b"\x1e123abc\x1f2026-01-02 10:00:00 +0000\x1fsubject\0"
RENAME = HEADER + b"\nR100\0old\0new\0"


class TestStreamRecords(TestCase):
    def test_bytewise_copy_and_multiple_records_in_one_chunk(self):
        subject = "summary\x1e\x1f\N{SNOWMAN}"
        record = HEADER.replace(b"subject", subject.encode()) + b"\nC075\0 \x1e\n\told\0\nnew\x1f \0"
        chunks = [bytes([b]) for b in record] + [RENAME + HEADER + b"\nM\0file\0"]
        self.assertEqual(list(_entries(chunks, bytes.decode)), [
            FileHistoryEntry("123abc", "2026-1-2", subject, FileStatus("C075", " \x1e\n\told", "\nnew\x1f ")),
            FileHistoryEntry("123abc", "2026-1-2", "subject", FileStatus("R100", "old", "new")),
            FileHistoryEntry("123abc", "2026-1-2", "subject", FileStatus("M", "file")),
        ])

    def test_clean_eof_only_between_records(self):
        for bad in (b"partial", b"invalid\0", HEADER, HEADER + b"\n?\0x\0", HEADER + b"\nM\0\0",
                    HEADER + b"\nR100\0old\0", RENAME[:-1]):
            with self.subTest(bad=bad):
                stream = _entries([RENAME + bad], bytes.decode)
                self.assertEqual(next(stream).status.to_path, "new")
                with self.assertRaises(ValueError):
                    next(stream)


class TestStreamFileHistory(TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cmd = GitCommand()
        self.cmd.get_repo_path = lambda: str(self.root)
        self.cmd._project_settings = {
            "fallback_encoding": "cp1252",
            "global_pre_flags": {"log": ["-c", "core.abbrev=12"]},
        }
        self.procs = []

    def stream(self, filename="file", limit=3, got_proc=None):
        stream = stream_file_history(self.cmd, "HEAD", str(self.root / filename), limit,
                                     got_proc if got_proc is not None else self.procs.append)
        self.addCleanup(stream.close)
        return stream

    def assert_reaped(self):
        proc, = self.procs
        self.assertIsNotNone(proc.returncode)
        self.assertTrue(all(pipe.closed for pipe in [proc.stdin, proc.stdout, proc.stderr]))

    def test_git_uses_repo_and_project_flags_and_follows_only_the_literal_file(self):
        def git(*args):
            return subprocess.check_output([self.cmd.git_binary_path, "-c", "user.name=Test", "-c", "user.email=a@b",
                                            *args], cwd=self.root, startupinfo=STARTUPINFO)

        git("init", "-q")
        git("config", "log.showRoot", "false")
        (self.root / "old").write_text("contents")
        git("add", "old")
        git("commit", "-qm", "create")
        git("mv", "old", "file[1]")
        git("commit", "-qm", "rename")
        (self.root / "file1").write_text("unrelated")
        git("add", "file1")
        git("commit", "-qm", "unrelated")

        entries = list(self.stream("file[1]"))
        self.assertEqual([e.subject for e in entries], ["rename", "create"])
        self.assertEqual([e.status for e in entries], [FileStatus("R100", "old", "file[1]"), FileStatus("A", "old")])
        self.assertTrue(all(len(e.short_hash) == 12 for e in entries))
        self.assert_reaped()
        self.assertEqual(list(self.stream("file[1]", limit=1)), entries[:1])

    def producer(self, script):
        # Sublime's own sys.executable is not a standalone Python interpreter.
        python = shutil.which("python3") or shutil.which("python")
        if not python:
            self.skipTest("producer needs an external Python interpreter")

        def launch(*args, **kwargs):
            self.assertTrue(kwargs["just_the_proc"])
            return subprocess.Popen(
                [python, "-c", dedent(script)], cwd=self.root, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, startupinfo=STARTUPINFO,
                start_new_session=os.name != "nt",
            )
        self.cmd.git = launch

    def test_consumer_can_stop_at_second_record_while_producer_holds_pipes_open(self):
        self.producer(f"""
            import os, threading, time
            # Bound failures if the consumer blocks waiting for more output.
            threading.Timer(5, os._exit, [42]).start()
            os.write(2, b'x' * 200000)
            os.write(1, {HEADER!r} + b'\\nM\\0file\\0')
            while not os.path.exists('continue'):
                time.sleep(0.01)
            os.write(1, {RENAME!r})
        """)
        stream = self.stream()
        self.assertEqual(next(stream).status, FileStatus("M", "file"))
        (self.root / "continue").touch()
        self.assertEqual(next(stream).status, FileStatus("R100", "old", "new"))
        self.assertIsNone(self.procs[0].poll(), "waited for EOF")
        stream.close()
        self.assert_reaped()

    def test_abort_after_first_record_is_not_a_clean_eof(self):
        self.producer(f"import os, time; os.write(1, {RENAME!r}); time.sleep(5)")
        stream = self.stream()
        next(stream)
        abort_proc(self.procs[0])
        with self.assertRaises(AbortedGitCall) as raised:
            next(stream)
        self.assertFalse(raised.exception.show_panel)
        self.assert_reaped()

    def test_errors_keep_stderr_and_use_configured_encoding(self):
        self.producer(f"""
            import os
            os.write(2, b'bad caf\\xe9')
            os.write(1, {RENAME.replace(b'subject', bytes([233]))!r})
            raise SystemExit(128)
        """)
        self.cmd.get_encoding_candidates = lambda: ["utf-8", "cp1252"]
        stream = self.stream()
        self.assertEqual(next(stream).subject, "é")
        with self.assertRaises(GitSavvyError) as raised:
            next(stream)
        self.assertEqual(raised.exception.stderr, "bad café")
        self.assertEqual(raised.exception.cmd, self.procs[0].args)
        self.assert_reaped()

    def test_truncation_and_decode_failure_are_git_errors(self):
        self.cmd.get_encoding_candidates = lambda: ["utf-8"]
        for data in (RENAME[:-1], RENAME.replace(b"new", b"\xff")):
            with self.subTest(data=data):
                self.procs.clear()
                self.producer(f"import os; os.write(1, {data!r})")
                with self.assertRaises(GitSavvyError):
                    list(self.stream())
                self.assert_reaped()

    def test_registration_failure_reaps_child(self):
        self.producer("import time; time.sleep(5)")

        def fail(proc):
            self.procs.append(proc)
            raise RuntimeError("registration failed")

        with self.assertRaisesRegex(RuntimeError, "registration failed"):
            next(self.stream(got_proc=fail))
        self.assert_reaped()
