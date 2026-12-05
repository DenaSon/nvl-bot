import sqlite3
import tempfile
import unittest
from pathlib import Path

import nvl_retail_core_contract as core
import nvl_retail_marzban_execution as ex
import nvl_retail_master_adapter as master
import nvl_retail_fenced_adapter as retail
import nvl_retail_reconciliation as recovery
import nvl_shared_account_fence as fence
from test_nvl_retail_master_adapter import request, Port


class ReadOnlyRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "master.db"
        self.db = sqlite3.connect(path)
        self.other = sqlite3.connect(path)
        self.addCleanup(self.db.close)
        self.addCleanup(self.other.close)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("""CREATE TABLE ssh_accounts (
          username TEXT PRIMARY KEY,password TEXT,expire_date TEXT,creation_date TEXT,
          users_limit INTEGER,status TEXT,agent_id INTEGER DEFAULT 0,conn_mode TEXT,
          service_type TEXT,data_limit REAL,sub_url TEXT,hold_active INTEGER,
          hold_deadline TEXT,hold_duration_days INTEGER)""")
        master.install_schema(self.db)
        fence.install_schema(self.db)
        self.db.commit()
        self.options = dict(backend_id="mb:fixture", calendar_zone="UTC",
            subscription_base="https://sub.example.test",
            approved_subscription_origins=["https://sub.example.test"],
            authorize=lambda *a: True)
        self.req = request()
        self.port = Port()
        self.adapter = self.prepare(self.req)

    def prepare(self, req, **changes):
        args = dict(username="retail_test", service_ref="core:fixture",
                    anchor_epoch=1800000000, inbound_tags=["a"],
                    adapter_options=self.options)
        args.update(changes)
        return retail.prepare_new(self.db, req, **args)

    async def assess(self, req=None):
        req = req or self.req
        before = list(self.db.iterdump())
        result = await recovery.assess(self.db, req.operation_id, req.customer_id, self.port)
        self.assertEqual(list(self.db.iterdump()), before)
        return result

    async def test_prepared_and_foreign_customer_no_remote_io(self):
        self.assertEqual((await self.assess()).evidence, "NOT_DISPATCHED")
        self.assertIsNone(await recovery.assess(self.db, self.req.operation_id, 8, self.port))
        self.assertEqual(self.port.calls, [])

    async def test_verified_fields_do_not_finalize_or_release(self):
        await self.adapter.execute(self.db, self.req.operation_id, 7, self.port)
        self.port.calls.clear()
        result = await self.assess()
        self.assertEqual(result.evidence, "FIELD_MATCH")
        self.assertEqual(result.phase, "VERIFIED_PENDING_FINALIZE")
        self.assertEqual(self.port.calls, ["read"])
        self.assertNotIn("https", repr(result))
        self.assertEqual(ex.state(self.db, self.req.operation_id, 7), result.phase)

    async def test_crash_after_effect_is_evidence_not_success(self):
        intent = ex._dispatch(self.db, self.req.operation_id, 7, self.port.backend_id,
                              self.adapter.before_dispatch)
        await self.port.create(intent.username, **intent.kwargs())
        self.port.calls.clear()
        result = await self.assess()
        self.assertEqual((result.phase, result.evidence), ("DISPATCHED", "FIELD_MATCH"))
        self.assertEqual(core.get_operation(self.db, self.req.operation_id, 7).state, "RUNNING")
        self.assertEqual(self.port.calls, ["read"])

    async def test_absence_does_not_authorize_replay(self):
        ex._dispatch(self.db, self.req.operation_id, 7, self.port.backend_id,
                     self.adapter.before_dispatch)
        self.assertEqual((await self.assess()).evidence, "REMOTE_ABSENT")
        self.assertEqual(self.port.calls, ["read"])

    async def test_timeout_remains_unknown(self):
        async def fail(*args, **kwargs):
            raise TimeoutError("private backend detail")
        self.port.create = fail
        await self.adapter.execute(self.db, self.req.operation_id, 7, self.port)
        self.port.read = fail
        result = await self.assess()
        self.assertEqual((result.phase, result.evidence), ("HOLD_RECONCILE", "REMOTE_UNKNOWN"))
        self.assertNotIn("private", repr(result))

    async def test_wrong_backend_or_lost_fence_no_remote_io(self):
        ex._dispatch(self.db, self.req.operation_id, 7, self.port.backend_id,
                     self.adapter.before_dispatch)
        self.port.backend_id = "mb:other"
        self.assertEqual((await self.assess()).evidence, "BACKEND_MISMATCH")
        self.port.backend_id = "mb:fixture"
        self.db.execute("DELETE FROM nvl_shared_account_fence")
        self.db.commit()
        self.assertEqual((await self.assess()).evidence, "LOCAL_INCONSISTENT")
        self.assertEqual(self.port.calls, [])

    async def test_local_drift_during_remote_read_invalidates_evidence(self):
        await self.adapter.execute(self.db, self.req.operation_id, 7, self.port)
        original = self.port.read
        async def drift(username):
            self.other.execute("UPDATE ssh_accounts SET status='changed'")
            self.other.commit()
            return await original(username)
        self.port.read = drift
        result = await recovery.assess(self.db, self.req.operation_id, 7, self.port)
        self.assertEqual(result.evidence, "LOCAL_CHANGED")

    async def test_renewal_expected_and_target_are_distinct(self):
        await self.adapter.execute(self.db, self.req.operation_id, 7, self.port)
        await self.adapter.finalize(self.db, self.req.operation_id, 7, self.port)
        expiry = self.port.payload["expire"]
        req = request(action="renew", duration_days=None, users_limit=None,
                      service_ref="core:fixture", value_kind="expiry_epoch",
                      expected_value=expiry, target_value=expiry+86400)
        adapter = self.prepare(req, anchor_epoch=None, inbound_tags=None)
        ex._dispatch(self.db, req.operation_id, 7, self.port.backend_id,
                     adapter.before_dispatch)
        self.assertEqual((await self.assess(req)).evidence, "EXPECTED_MATCH")
        self.port.payload["expire"] = req.target_value
        self.assertEqual((await self.assess(req)).evidence, "TARGET_MATCH")
        self.port.payload["expire"] += 1
        self.assertEqual((await self.assess(req)).evidence, "MISMATCH")

    async def test_finalized_journal_does_not_contact_backend(self):
        await self.adapter.execute(self.db, self.req.operation_id, 7, self.port)
        await self.adapter.finalize(self.db, self.req.operation_id, 7, self.port)
        self.port.calls.clear()
        self.assertEqual((await self.assess()).evidence, "FINALIZED_JOURNAL")
        self.assertEqual(self.port.calls, [])


if __name__ == "__main__":
    unittest.main()
