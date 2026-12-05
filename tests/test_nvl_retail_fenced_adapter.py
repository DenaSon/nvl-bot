import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import nvl_retail_core_contract as core
import nvl_retail_marzban_execution as ex
import nvl_retail_master_adapter as master
import nvl_retail_fenced_adapter as retail
import nvl_shared_account_fence as fence
from test_nvl_retail_master_adapter import request, Port


class FencedRetailTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "master.db"
        self.db = sqlite3.connect(path)
        self.legacy = sqlite3.connect(path)
        self.addCleanup(self.db.close)
        self.addCleanup(self.legacy.close)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("""CREATE TABLE ssh_accounts (
          username TEXT PRIMARY KEY,password TEXT,expire_date TEXT,creation_date TEXT,
          users_limit INTEGER,status TEXT,agent_id INTEGER DEFAULT 0,conn_mode TEXT,
          service_type TEXT,data_limit REAL,sub_url TEXT,hold_active INTEGER,
          hold_deadline TEXT,hold_duration_days INTEGER)""")
        master.install_schema(self.db)
        fence.install_schema(self.db)
        self.db.commit()
        self.paid = True
        self.options = dict(backend_id="mb:fixture", calendar_zone="UTC",
            subscription_base="https://sub.example.test",
            approved_subscription_origins=["https://sub.example.test"],
            authorize=lambda *a: self.paid)
        self.req = request()
        self.port = Port()

    def prepare(self, req=None, **changes):
        args = dict(username="retail_test", service_ref="core:fixture",
                    anchor_epoch=1800000000, inbound_tags=["a"],
                    adapter_options=self.options)
        args.update(changes)
        return retail.prepare_new(self.db, req or self.req, **args)

    def count_fences(self):
        return self.legacy.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0]

    async def test_release_only_with_successful_finalization(self):
        adapter = self.prepare()
        self.assertEqual(self.count_fences(), 1)
        self.assertEqual(await adapter.execute(self.db, self.req.operation_id, 7, self.port),
                         "VERIFIED_PENDING_FINALIZE")
        self.assertEqual(self.count_fences(), 1)
        result = await adapter.finalize(self.db, self.req.operation_id, 7, self.port)
        self.assertEqual(result.state, "SUCCEEDED")
        self.assertEqual(self.count_fences(), 0)
        with self.assertRaises(fence.FenceConflict):
            fence.acquire(self.legacy, "RETAIL_TEST", actor="legacy", operation_id="legacy1")
        with self.assertRaises(core.OperationConflict):
            self.prepare()
        self.assertEqual(self.count_fences(), 0)

    def test_denied_admission_rolls_back_fence(self):
        self.paid = False
        with self.assertRaises(ex.AdmissionDenied):
            self.prepare()
        self.assertEqual(self.count_fences(), 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM ssh_accounts").fetchone()[0], 0)

    def test_legacy_fence_prevents_retail_admission(self):
        lease = fence.acquire(self.legacy, "RETAIL_TEST", actor="legacy", operation_id="legacy1")
        with self.assertRaises(fence.FenceConflict):
            self.prepare()
        self.assertTrue(fence.assert_held(self.db, lease))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM ssh_accounts").fetchone()[0], 0)

    async def test_legacy_cannot_acquire_during_remote_await(self):
        adapter = self.prepare()
        entered = asyncio.Event()
        resume = asyncio.Event()
        original = self.port.create

        async def paused(*args, **kwargs):
            entered.set()
            await resume.wait()
            return await original(*args, **kwargs)

        self.port.create = paused
        task = asyncio.create_task(adapter.execute(self.db, self.req.operation_id, 7, self.port))
        await asyncio.wait_for(entered.wait(), 1)
        try:
            self.assertFalse(self.db.in_transaction)
            with self.assertRaises(fence.FenceConflict):
                fence.acquire(self.legacy, "retail_test", actor="legacy", operation_id="legacy1")
            with self.assertRaises(fence.FenceConflict):
                fence.acquire(self.legacy, "retail_test", actor="retail", operation_id="other")
        finally:
            resume.set()
            await task
        self.assertEqual(self.count_fences(), 1)

    async def test_uncertain_remote_effect_retains_fence(self):
        adapter = self.prepare()

        async def uncertain(*args, **kwargs):
            raise TimeoutError()

        self.port.create = uncertain
        self.assertEqual(await adapter.execute(self.db, self.req.operation_id, 7, self.port),
                         "HOLD_RECONCILE")
        self.assertEqual(self.count_fences(), 1)
        with self.assertRaises(core.OperationConflict):
            self.prepare()
        self.assertEqual(self.count_fences(), 1)

    async def test_failed_journal_write_restores_fence_and_metadata(self):
        adapter = self.prepare()
        await adapter.execute(self.db, self.req.operation_id, 7, self.port)
        with patch.object(core, "mark_succeeded", side_effect=RuntimeError("test")):
            with self.assertRaises(RuntimeError):
                await adapter.finalize(self.db, self.req.operation_id, 7, self.port)
        self.assertEqual(self.count_fences(), 1)
        self.assertEqual(self.db.execute("SELECT state FROM retail_master_ownership").fetchone()[0],
                         "RESERVED")
        self.assertEqual(ex.state(self.db, self.req.operation_id, 7), "VERIFIED_PENDING_FINALIZE")

    async def test_renewal_acquires_new_fence_and_releases_after_commit(self):
        adapter = self.prepare()
        await adapter.execute(self.db, self.req.operation_id, 7, self.port)
        await adapter.finalize(self.db, self.req.operation_id, 7, self.port)
        expiry = adapter.owned_service(self.db, 7, "core:fixture")["expiry_epoch"]
        renew = request(action="renew", duration_days=None, users_limit=None,
                        service_ref="core:fixture", value_kind="expiry_epoch",
                        expected_value=expiry, target_value=expiry+86400)
        newer = self.prepare(renew, anchor_epoch=None, inbound_tags=None)
        self.assertEqual(self.count_fences(), 1)
        await newer.execute(self.db, renew.operation_id, 7, self.port)
        self.assertEqual(self.count_fences(), 1)
        self.assertEqual((await newer.finalize(self.db, renew.operation_id, 7, self.port)).state,
                         "SUCCEEDED")
        self.assertEqual(self.count_fences(), 0)
        self.assertEqual(newer.owned_service(self.db, 7, "core:fixture")["expiry_epoch"],
                         renew.target_value)

    async def test_wrong_customer_and_operation_never_dispatch(self):
        adapter = self.prepare()
        with self.assertRaises(fence.FenceConflict):
            await adapter.execute(self.db, self.req.operation_id, 8, self.port)
        with self.assertRaises(fence.FenceConflict):
            await adapter.finalize(self.db, request().operation_id, 7, self.port)
        self.assertEqual(self.port.calls, [])
        self.assertEqual(self.count_fences(), 1)


if __name__ == "__main__":
    unittest.main()
