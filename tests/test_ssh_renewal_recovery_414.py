import ast
import asyncio
import contextlib
import logging
import pathlib
import unittest
from unittest.mock import AsyncMock

SOURCE = pathlib.Path(__file__).resolve().parents[1] / "bot_final_v49-2.py"
NAMES = {"_ensure_ssh_linux_user_for_renewal", "_ssh_renewal_pam_retryable",
         "_rollback_created_ssh_renewal_user"}
IDENTITY = (1001, 1001, "/home/customer", "/bin/false")
PRESENT = ("present", IDENTITY)
ABSENT = ("absent", None)
UNKNOWN = ("unknown", None)
OWNER = ("dummy-password", "2026-11-01", "2026-10-01", 1, "inactive", 1, None, "direct")


class RenewalRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        nodes = [node for node in tree.body if getattr(node, "name", "") in NAMES]
        self.probe = AsyncMock()
        self.cmd = AsyncMock(return_value=(True, "", ""))
        self.sync = AsyncMock(return_value=True)
        self.ns = {"asyncio": asyncio, "log": logging.getLogger(__name__),
                   "_probe_ssh_renewal_user": self.probe, "run_cmd": self.cmd,
                   "_sync_user_limit_file": self.sync}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), self.ns)

    async def recover(self):
        return await self.ns["_ensure_ssh_linux_user_for_renewal"]("customer", OWNER, "2027-01-01")

    async def test_unknown_probe_never_creates(self):
        self.probe.return_value = UNKNOWN
        self.assertFalse((await self.recover())[0])
        self.cmd.assert_not_awaited()

    async def test_existing_user_no_password_reset(self):
        self.probe.return_value = PRESENT
        self.assertEqual(await self.recover(), (True, "", "", False))
        self.cmd.assert_not_awaited()

    async def test_existing_system_identity_rejected(self):
        self.probe.return_value = ("present", (0, 0, "/root", "/bin/bash"))
        self.assertFalse((await self.recover())[0])
        self.cmd.assert_not_awaited()

    async def test_useradd_race_never_changes_password(self):
        self.probe.return_value = ABSENT
        self.cmd.return_value = (False, "already exists", "other")
        self.assertFalse((await self.recover())[0])
        self.assertEqual(self.cmd.await_count, 1)

    async def test_recreates_missing_local_user(self):
        self.probe.side_effect = [ABSENT, PRESENT, PRESENT, PRESENT]
        self.assertEqual(await self.recover(), (True, "", "", True))
        self.assertEqual(self.cmd.await_count, 2)
        self.assertTrue(self.cmd.await_args.kwargs["sensitive"])

    async def test_retry_explicit_lock_once(self):
        self.probe.side_effect = [ABSENT, PRESENT, PRESENT, PRESENT, PRESENT]
        self.cmd.side_effect = [(True,"",""),(False,"cannot lock password file","other"),(True,"","")]
        self.assertTrue((await self.recover())[0])
        self.assertEqual(self.cmd.await_count, 3)

    async def test_permanent_pam_error_verified_rollback(self):
        self.probe.side_effect = [ABSENT, PRESENT, PRESENT, PRESENT, ABSENT]
        self.cmd.side_effect = [(True,"",""),(False,"PAM denied dummy-password","other"),(True,"","")]
        result=await self.recover()
        self.assertFalse(result[0])
        self.assertNotIn("dummy-password",result[1])
        self.assertIn("حذف شد",result[1])

    async def test_rollback_never_deletes_changed_identity(self):
        self.probe.side_effect = [ABSENT, PRESENT, PRESENT, ("present",(1002,1002,"/home/customer","/bin/false"))]
        self.cmd.side_effect = [(True,"",""),(False,"PAM denied","other")]
        result=await self.recover()
        self.assertFalse(result[0])
        self.assertIn("بازگردانی تأیید نشد",result[1])
        self.assertEqual(self.cmd.await_count,2)

    async def test_failed_rollback_not_reported_as_success(self):
        self.probe.side_effect = [ABSENT, PRESENT, PRESENT, PRESENT, PRESENT]
        self.cmd.side_effect = [(True,"",""),(False,"PAM denied","other"),(False,"delete failed","other")]
        result=await self.recover()
        self.assertFalse(result[0])
        self.assertIn("بازگردانی تأیید نشد",result[1])
