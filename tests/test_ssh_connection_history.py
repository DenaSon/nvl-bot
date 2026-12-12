"""Regression coverage for account-scoped SSH history (issue 412)."""
import ast
import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import re
import signal
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

SOURCE = (Path(__file__).resolve().parents[1] / "bot_final_v49-2.py").read_text(
    encoding="utf-8"
)
TREE = ast.parse(SOURCE)
FUNCTION = next(
    node for node in TREE.body
    if isinstance(node, ast.AsyncFunctionDef) and node.name == "_get_connection_history"
)


def history_function(stat=None):
    scope = {
        "asyncio": asyncio, "contextlib": contextlib, "datetime": datetime,
        "IRAN_TZ": timezone(timedelta(hours=3, minutes=30)),
        "re": re, "os": os if stat is None else SimpleNamespace(stat=stat, killpg=os.killpg),
        "log": logging.getLogger(__name__),
    }
    exec(compile(ast.Module(body=[FUNCTION], type_ignores=[]), "<history>", "exec"), scope)
    return scope["_get_connection_history"]


def accepted(user="demo", pid=42, date="2026-12-11T12:00:00+00:00"):
    return f"{date} core sshd[{pid}]: Accepted password for {user} from 192.0.2.10 port 50000 ssh2\n"


def closed(user="demo", pid=42):
    return f"2026-12-11T12:05:00+00:00 core sshd[{pid}]: pam_unix(sshd:session): session closed for user {user}\n"


class Process:
    def __init__(self, out="", err="", rc=0):
        self.returncode = rc
        self.pid = 123456
        self.communicate = AsyncMock(return_value=(out.encode(), err.encode()))


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Journal-only tests must not depend on the CI runner's log files.
        self.glob = patch("glob.glob", return_value=[]).start()
        self.addCleanup(patch.stopall)

    def auth_files(self):
        self.glob.return_value = [
            "/var/log/auth.log.2.gz", "/var/log/auth.log",
            "/var/log/auth.log.10.gz", "/var/log/auth.log.1",
            "/var/log/auth.log.bak",
        ]
        return lambda path: SimpleNamespace(st_dev=1, st_ino=hash(path))

    async def test_auth_logs_preferred_numeric_order_and_fractional_timestamp(self):
        stat = self.auth_files()
        logs = (
            accepted("demo2", 40)
            + accepted("demo", 42, "2026-12-11T12:00:00.123456+00:00")
            + closed("demo", 42).replace("12:05:00+", "12:05:00.789123+")
        )
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=Process(logs))) as spawn:
            lines, error = await history_function(stat)("demo", n=200)
        self.assertIsNone(error)
        self.assertEqual(len(lines), 1)
        self.assertIn("15:30:00", lines[0])
        self.assertIn("15:35:00", lines[0])
        self.assertNotIn("still logged in", lines[0])
        self.assertEqual(spawn.await_count, 1)
        args = spawn.await_args.args
        self.assertEqual(args[:3], ("zgrep", "-h", "-F"))
        self.assertEqual(args[-4:], (
            "/var/log/auth.log.10.gz", "/var/log/auth.log.2.gz",
            "/var/log/auth.log.1", "/var/log/auth.log",
        ))
        self.assertIn(" for demo from ", args)

    async def test_auth_no_matches_does_not_scan_large_journal(self):
        stat = self.auth_files()
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=Process(rc=1))) as spawn:
            self.assertEqual(await history_function(stat)("demo"), ([], None))
        self.assertEqual(spawn.await_count, 1)

    async def test_unreadable_auth_logs_fall_back_to_journal(self):
        stat = self.auth_files()
        with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=[
            Process(err="Permission denied", rc=2), Process(accepted()),
        ])) as spawn:
            lines, error = await history_function(stat)("demo", n=1)
        self.assertIsNone(error)
        self.assertEqual(len(lines), 1)
        self.assertEqual(spawn.await_args_list[1].args[:3], ("sudo", "-n", "journalctl"))

    async def test_legacy_timestamp_falls_back_to_journal(self):
        stat = self.auth_files()
        old = accepted(date="Dec 11 12:00:00")
        with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=[
            Process(old), Process(accepted()),
        ])) as spawn:
            lines, error = await history_function(stat)("demo", n=1)
        self.assertIsNone(error)
        self.assertEqual(len(lines), 1)
        self.assertEqual(spawn.await_count, 2)

    async def test_auth_rotation_during_scan_falls_back_to_journal(self):
        self.glob.return_value = ["/var/log/auth.log"]
        inodes = iter([1, 1, 1, 2])
        stat = lambda path: SimpleNamespace(st_dev=1, st_ino=next(inodes))
        with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=[
            Process(accepted("demo", 42)), Process(accepted("demo", 43)),
        ])) as spawn:
            lines, error = await history_function(stat)("demo", n=1)
        self.assertIsNone(error)
        self.assertEqual(len(lines), 1)
        self.assertEqual(spawn.await_count, 2)

    async def test_recent_exact_account_and_session_duration(self):
        logs = accepted("demo2", 40) + accepted("demo", 42) + closed("demo", 42)
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=Process(logs))) as spawn:
            lines, error = await history_function()("demo", n=1)
        self.assertIsNone(error)
        self.assertEqual(len(lines), 1)
        self.assertIn("15:30:00", lines[0])
        self.assertIn("15:35:00", lines[0])
        self.assertNotIn("still logged in", lines[0])
        self.assertEqual(spawn.await_count, 1)
        args = spawn.await_args.args
        self.assertEqual(args[:3], ("sudo", "-n", "journalctl"))
        self.assertIn("7 days ago", args)
        self.assertIn("ssh", args)
        self.assertIn("sshd", args)
        self.assertIn("--case-sensitive=yes", args)
        pattern = args[args.index("-g") + 1]
        self.assertIsNotNone(re.search(pattern, accepted("demo")))
        self.assertIsNone(re.search(pattern, accepted("demo2")))
        self.assertIsNotNone(re.search(pattern, closed("demo")))
        self.assertIsNone(re.search(pattern, closed("demo2")))

    async def test_sparse_recent_history_falls_back_to_retained_journal(self):
        recent = accepted()
        older = accepted(pid=11, date="2026-09-10T12:00:00+00:00")
        with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=[
            Process(recent), Process(older + recent),
        ])) as spawn:
            lines, error = await history_function()("demo", n=2)
        self.assertIsNone(error)
        self.assertEqual(len(lines), 2)
        self.assertIn("Sep 10", lines[1])
        self.assertNotIn("--since", spawn.await_args_list[1].args)

    async def test_no_matches_is_not_an_execution_error(self):
        with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=[
            Process("-- No entries --\n", rc=1), Process("", rc=1),
        ])):
            self.assertEqual(await history_function()("demo"), ([], None))

    async def test_permission_is_not_empty_history(self):
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=Process(
            err="sudo: a password is required", rc=1
        ))) as spawn:
            lines, error = await history_function()("demo")
        self.assertIsNone(lines)
        self.assertIn("دسترسی", error)
        self.assertEqual(spawn.await_count, 1)

    async def test_failed_retained_read_is_not_reported_as_empty_or_complete(self):
        with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=[
            Process(accepted()), Process(err="journal corrupted", rc=2),
        ])):
            lines, error = await history_function()("demo", n=2)
        self.assertIsNone(lines)
        self.assertIn("ناموفق", error)

    async def test_missing_executable_has_own_error(self):
        with patch("asyncio.create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError)):
            lines, error = await history_function()("demo")
        self.assertIsNone(lines)
        self.assertIn("یافت نشد", error)

    async def test_timeout_kills_and_reaps_process_group(self):
        done = asyncio.Event()
        process = Process()
        async def communicate():
            await done.wait()
            return b"", b""
        process.communicate = AsyncMock(side_effect=communicate)
        real_wait_for = asyncio.wait_for

        async def fast_wait(future, timeout):
            return await real_wait_for(future, 0.01 if timeout == 15 else timeout)

        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)), \
             patch("asyncio.wait_for", side_effect=fast_wait), \
             patch("os.killpg", side_effect=lambda *args: done.set()) as kill:
            lines, error = await history_function()("demo")
        self.assertIsNone(lines)
        self.assertIn("15", error)
        self.assertNotIn("sudoers", error)
        kill.assert_called_once_with(process.pid, signal.SIGKILL)
        self.assertTrue(done.is_set())
        process.communicate.assert_awaited_once()

    async def test_cancelled_request_cleans_up_process_group(self):
        started = asyncio.Event()
        done = asyncio.Event()
        process = Process()
        async def communicate():
            started.set()
            await done.wait()
            return b"", b""
        process.communicate = AsyncMock(side_effect=communicate)
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)), \
             patch("os.killpg", side_effect=lambda *args: done.set()) as kill:
            task = asyncio.create_task(history_function()("demo"))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        kill.assert_called_once_with(process.pid, signal.SIGKILL)

    async def test_regex_metacharacters_are_literal(self):
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=Process(
            accepted("a.b")
        ))) as spawn:
            lines, error = await history_function()("a.b", n=1)
        self.assertIsNone(error)
        self.assertEqual(len(lines), 1)
        args = spawn.await_args.args
        pattern = args[args.index("-g") + 1]
        self.assertIsNone(re.search(pattern, accepted("axb")))


if __name__ == "__main__":
    unittest.main()
