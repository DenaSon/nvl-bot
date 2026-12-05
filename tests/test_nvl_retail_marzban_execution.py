import asyncio
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path

import nvl_retail_core_contract as core
import nvl_retail_marzban_execution as ex


def request(**changes):
    values = dict(operation_id=str(uuid.uuid4()), order_id=str(uuid.uuid4()),
                  customer_id=7, product_version_id=3, service_type="v2ray",
                  action="create", duration_days=30, users_limit=2)
    values.update(changes)
    return core.OperationRequest(**values)


class FakePort:
    backend_id = "marzban:fixture"

    def __init__(self):
        self.payload = None
        self.calls = []
        self.pre = None
        self.reject = False
        self.crash = False
        self.bad_verify = False

    async def read(self, username):
        self.calls.append("read")
        if self.pre is not None:
            return self.pre
        if self.payload is None:
            return ex.Observation("ABSENT")
        return ex.Observation("PRESENT", self.payload.copy())

    async def create(self, username, **kwargs):
        self.calls.append("create")
        self.payload = dict(username=username, expire=kwargs["expire"],
                            data_limit=kwargs["data_limit_bytes"], status="active",
                            note=kwargs["note"], data_limit_reset_strategy="no_reset",
                            inbounds={"vless": kwargs["selected_inbound_tags"]},
                            subscription_url="/sub/SECRET_FIXTURE")
        if self.crash:
            raise asyncio.CancelledError
        if self.bad_verify:
            self.payload["expire"] += 1
        return not self.reject

    async def modify(self, username, **kwargs):
        self.calls.append("modify")
        self.payload.update(kwargs)
        return not self.reject


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / "core.sqlite3")
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA foreign_keys=ON")
        ex.install_schema(self.db)
        self.db.commit()
        self.req = request()
        self.port = FakePort()

    def prepare(self, req=None, **changes):
        args = dict(backend_id=self.port.backend_id, username="retail_test",
                    service_ref="core:fixture", admission=lambda *a: True,
                    anchor_epoch=1800000000, inbound_tags=["vless-a"])
        args.update(changes)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            ex.prepare(self.db, req or self.req, **args)

    async def execute(self, req=None, port=None):
        req = req or self.req
        return await ex.execute(self.db, req.operation_id, req.customer_id, port or self.port)

    def test_denial_and_reservation_conflict(self):
        with self.assertRaises(ex.AdmissionDenied):
            self.prepare(admission=lambda *a: False)
        self.assertIsNone(core.get_operation(self.db,self.req.operation_id,7))
        self.prepare()
        self.prepare()
        with self.assertRaises(core.OperationConflict):
            self.prepare(anchor_epoch=1800000001)
        with self.assertRaises(core.OperationConflict):
            self.prepare(request(), service_ref="core:other")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM retail_marzban_execution").fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM retail_core_operations").fetchone()[0],1)

    async def test_success_is_evidence_only_and_no_duplicate_dispatch(self):
        self.prepare()
        self.assertEqual(await self.execute(),"VERIFIED_PENDING_FINALIZE")
        self.assertEqual(await self.execute(),"VERIFIED_PENDING_FINALIZE")
        self.assertEqual(self.port.calls,["read","create","read"])
        self.assertEqual(core.get_operation(self.db,self.req.operation_id,7).state,"RUNNING")
        self.assertNotIn("SECRET_FIXTURE", "\n".join(self.db.iterdump()))
        self.assertIsNone(await ex.execute(self.db,self.req.operation_id,8,self.port))
        with self.assertRaises(core.OperationConflict):
            self.prepare(request(), service_ref="core:other")

    async def test_unknown_or_existing_user_never_creates(self):
        self.prepare()
        self.port.pre=ex.Observation("UNKNOWN")
        self.assertEqual(await self.execute(),"HOLD_RECONCILE")
        self.assertEqual(self.port.calls,["read"])
        self.assertEqual(await self.execute(),"HOLD_RECONCILE")

    async def test_existing_user_even_matching_is_not_owned(self):
        self.prepare()
        self.port.pre=ex.Observation("PRESENT",{"username":"retail_test"})
        self.assertEqual(await self.execute(),"HOLD_RECONCILE")
        self.assertNotIn("create",self.port.calls)

    async def test_uncertain_write_and_verify_mismatch(self):
        self.prepare()
        self.port.reject=True
        self.assertEqual(await self.execute(),"HOLD_RECONCILE")
        self.assertEqual(self.port.calls,["read","create"])
        self.assertEqual(core.get_operation(self.db,self.req.operation_id,7).reason_code,"BACKEND_UNCERTAIN")
        self.assertEqual(await self.execute(),"HOLD_RECONCILE")

    async def test_verify_mismatch_holds(self):
        self.prepare()
        self.port.bad_verify=True
        self.assertEqual(await self.execute(),"HOLD_RECONCILE")
        self.assertEqual(core.get_operation(self.db,self.req.operation_id,7).reason_code,"VERIFY_FAILED")

    async def test_crash_after_write_is_never_replayed_after_reopen(self):
        self.prepare()
        self.port.crash=True
        with self.assertRaises(asyncio.CancelledError):
            await self.execute()
        second=sqlite3.connect(self.path)
        try:
            result=await ex.execute(second,self.req.operation_id,7,self.port)
            self.assertEqual(result,"DISPATCHED")
            self.assertEqual(self.port.calls,["read","create"])
        finally:
            second.close()

    async def test_wrong_backend_does_not_dispatch(self):
        self.prepare()
        self.port.backend_id="marzban:wrong"
        with self.assertRaises(ex.AdmissionDenied):
            await self.execute()
        self.assertEqual(ex.state(self.db,self.req.operation_id,7),"PREPARED")
        self.assertEqual(self.port.calls,[])

    async def test_absolute_change_and_no_target_already_present(self):
        self.req=request(action="renew",duration_days=None,users_limit=None,
                         service_ref="core:fixture",value_kind="expiry_epoch",
                         expected_value=100,target_value=200)
        self.prepare(anchor_epoch=None,inbound_tags=None)
        self.port.payload=dict(username="retail_test",data_limit=0,status="active",expire=100)
        self.assertEqual(await self.execute(),"VERIFIED_PENDING_FINALIZE")
        self.assertEqual(self.port.payload["expire"],200)
        self.assertEqual(await self.execute(),"VERIFIED_PENDING_FINALIZE")
        self.assertEqual(self.port.calls,["read","modify","read"])

    async def test_target_already_present_is_not_success(self):
        self.req=request(action="add_volume",service_type="v2ray_vol",duration_days=None,
                         users_limit=None,service_ref="core:fixture",value_kind="quota_bytes",
                         expected_value=100,target_value=200)
        self.prepare(anchor_epoch=None,inbound_tags=None)
        self.port.payload=dict(username="retail_test",data_limit=200,status="active",
                               data_limit_reset_strategy="no_reset")
        self.assertEqual(await self.execute(),"HOLD_RECONCILE")
        self.assertEqual(self.port.calls,["read"])

    async def test_absolute_volume_success(self):
        self.req=request(action="add_volume",service_type="v2ray_vol",duration_days=None,
                         users_limit=None,service_ref="core:fixture",value_kind="quota_bytes",
                         expected_value=100,target_value=200)
        self.prepare(anchor_epoch=None,inbound_tags=None)
        self.port.payload=dict(username="retail_test",data_limit=100,status="active",
                               data_limit_reset_strategy="no_reset",used_traffic=50)
        self.assertEqual(await self.execute(),"VERIFIED_PENDING_FINALIZE")
        self.assertEqual(self.port.payload["data_limit"],200)
        self.assertEqual(self.port.payload["used_traffic"],50)


    def persist(self, conn, req, backend, username, service_ref, payload):
        conn.execute("""CREATE TABLE IF NOT EXISTS fixture_services (
                     service_ref TEXT PRIMARY KEY, customer_id INTEGER, username TEXT, expire INTEGER)""")
        conn.execute("""INSERT INTO fixture_services VALUES (?,?,?,?)
                        ON CONFLICT(service_ref) DO UPDATE SET expire=excluded.expire""",
                     (service_ref, req.customer_id, username, payload.get("expire",0)))
        return True

    async def finalize(self, req=None, persist=None):
        req=req or self.req
        return await ex.finalize_verified(self.db,req.operation_id,req.customer_id,
                                          self.port,persist or self.persist)

    async def test_finalize_atomic_history_and_next_operation(self):
        self.prepare()
        self.assertEqual(await self.execute(),"VERIFIED_PENDING_FINALIZE")
        result=await self.finalize()
        self.assertEqual((result.state,result.service_ref),("SUCCEEDED","core:fixture"))
        self.assertEqual(ex.state(self.db,self.req.operation_id,7),"FINALIZED")
        self.assertEqual(await self.finalize(),result)
        self.assertEqual(self.port.calls,["read","create","read","read"])
        self.assertEqual(await self.execute(),"FINALIZED")
        expiry=self.port.payload["expire"]
        new=request(action="renew",duration_days=None,users_limit=None,
                    service_ref="core:fixture",value_kind="expiry_epoch",
                    expected_value=expiry,target_value=expiry+86400)
        self.prepare(new,anchor_epoch=None,inbound_tags=None)
        self.assertEqual(await self.execute(new),"VERIFIED_PENDING_FINALIZE")
        self.assertEqual((await self.finalize(new)).state,"SUCCEEDED")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM retail_marzban_execution").fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT expire FROM fixture_services").fetchone()[0],expiry+86400)

    async def test_finalize_denied_rolls_back_metadata_and_keeps_lock(self):
        self.prepare()
        await self.execute()
        def denied(*args):
            self.persist(*args)
            return False
        with self.assertRaises(ex.AdmissionDenied):
            await self.finalize(persist=denied)
        self.assertEqual(ex.state(self.db,self.req.operation_id,7),"VERIFIED_PENDING_FINALIZE")
        self.assertEqual(core.get_operation(self.db,self.req.operation_id,7).state,"RUNNING")
        self.assertIsNone(self.db.execute(
            "SELECT name FROM sqlite_master WHERE name='fixture_services'").fetchone())
        with self.assertRaises(core.OperationConflict):
            self.prepare(request(),service_ref="core:other")

    async def test_finalize_fresh_mismatch_quarantines(self):
        self.prepare()
        await self.execute()
        self.port.payload["status"]="disabled"
        result=await self.finalize()
        self.assertEqual(result.state,"HOLD_RECONCILE")
        self.assertEqual(ex.state(self.db,self.req.operation_id,7),"HOLD_RECONCILE")
        self.assertEqual(self.port.calls,["read","create","read","read"])
        with self.assertRaises(core.OperationConflict):
            await self.finalize()

    async def test_finalize_wrong_owner_backend_and_unverified(self):
        self.prepare()
        self.assertIsNone(await ex.finalize_verified(self.db,self.req.operation_id,8,self.port,self.persist))
        with self.assertRaises(core.OperationConflict):
            await self.finalize()
        self.assertEqual(self.port.calls,[])
        await self.execute()
        self.port.backend_id="mb:wrong"
        with self.assertRaises(ex.AdmissionDenied):
            await self.finalize()
        self.assertEqual(ex.state(self.db,self.req.operation_id,7),"VERIFIED_PENDING_FINALIZE")

    def test_old_schema_fails_without_implicit_migration(self):
        with sqlite3.connect(":memory:") as old:
            old.execute("CREATE TABLE retail_marzban_execution (operation_id TEXT PRIMARY KEY)")
            with self.assertRaises(RuntimeError):
                ex.install_schema(old)
            self.assertEqual(old.execute("PRAGMA table_info(retail_marzban_execution)").fetchone()[1],"operation_id")
