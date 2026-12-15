import asyncio
import sqlite3
import unittest
import uuid
from unittest.mock import patch

import nvl_retail_changes as changes
import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_fulfillment as creation
import nvl_retail_v2ray_changes as worker
import nvl_retail_master_adapter as master
import nvl_shared_account_fence as fence
from test_nvl_retail_master_adapter import Port


class V2RayChangeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.r=sqlite3.connect(":memory:")
        self.addCleanup(self.r.close)
        store.initialize(self.r)
        self.m=sqlite3.connect(":memory:")
        self.addCleanup(self.m.close)
        self.m.execute("PRAGMA foreign_keys=ON")
        self.m.execute("""CREATE TABLE ssh_accounts (
          username TEXT PRIMARY KEY,password TEXT,expire_date TEXT,creation_date TEXT,
          users_limit INTEGER,status TEXT,agent_id INTEGER DEFAULT 0,conn_mode TEXT,
          service_type TEXT,data_limit REAL,sub_url TEXT,hold_active INTEGER,
          hold_deadline TEXT,hold_duration_days INTEGER)""")
        master.install_schema(self.m)
        fence.install_schema(self.m)
        self.m.commit()
        self.port=Port()
        self.ready=True
        self.allowed=True
        opts=dict(backend_id="mb:fixture",calendar_zone="UTC",
            subscription_base="https://sub.example.test",approved_subscription_origins=["https://sub.example.test"],
            authorize=lambda *a:self.allowed)
        self.creator=creation.MarzbanFulfillment(adapter_options=opts,inbound_tags=["a"],ready=lambda:self.ready)
        self.w=worker.Worker(adapter_options=opts,ready=lambda:self.ready,clock=lambda:1800000000)
        self.sent=[]

    async def send(self,uid,text):
        self.sent.append((uid,text))
        return True

    def approve(self,row):
        rid=receipts.submit(self.r,telegram_user_id=123,order_id=row["id"],
            file_unique_id=row["id"],photo=b"\xff\xd8"+row["id"].encode()+b"\xff\xd9")
        self.assertTrue(receipts.review(self.r,receipt_id=rid,reviewer_id=7,approve=True))

    async def source(self,kind="v2ray"):
        pid=store.publish_product(self.r,title="test",service_type=kind,
            duration_days=0 if kind=="v2ray_vol" else 30,
            quota_bytes=10*1024**3 if kind=="v2ray_vol" else None,
            users_limit=None if kind=="v2ray_vol" else 2,price_toman=125000)
        row=store.create_order(self.r,telegram_user_id=123,product_id=pid,
            order_id=str(uuid.uuid4()),checkout_mode="LIVE",payment_method="RECEIPT")
        self.approve(row)
        with patch("nvl_retail_fulfillment.time.time",return_value=1800000000):
            self.assertEqual(await self.creator.process(self.r,self.m,row["id"],self.port),"READY")
        self.assertTrue(await self.creator.deliver(self.r,self.m,row["id"],self.send))
        return row

    def change(self,source,qty=20,paid=True):
        kind=source["service_type"]
        opt=changes.publish_option(self.r,service_type=kind,
            action="add_volume" if kind=="v2ray_vol" else "renew",quantity=qty,price_toman=75000)
        row=changes.create_change_order(self.r,telegram_user_id=123,source_order_id=source["id"],
            option_id=opt,order_id=str(uuid.uuid4()),checkout_mode="LIVE",live_ready=True)
        if paid:
            self.approve(row)
        return row

    async def process(self,row,uid=123):
        return await self.w.process(self.r,self.m,row["id"],uid,self.port)

    def state(self,row):
        return self.r.execute("SELECT fulfillment_state FROM orders WHERE id=?",(row["id"],)).fetchone()[0]

    async def test_renew_existing_account_and_deliver(self):
        source=await self.source()
        row=self.change(source)
        before=self.port.payload.copy()
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.port.payload["expire"],before["expire"]+20*86400)
        self.assertEqual(self.port.payload["subscription_url"],before["subscription_url"])
        self.assertEqual(self.port.calls.count("create"),1)
        self.assertEqual(self.port.calls.count("modify"),1)
        self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.assertTrue(await self.w.deliver(self.r,self.m,row["id"],123,self.send))
        self.assertIn("مدت تمدید: 20 روز",self.sent[-1][1])
        self.assertIn("زمان باقی‌مانده:",self.sent[-1][1])
        self.assertEqual(self.state(row),"DELIVERED")
        self.assertFalse(await self.w.deliver(self.r,self.m,row["id"],123,self.send))
        self.assertEqual(self.m.execute("SELECT COUNT(*) FROM ssh_accounts").fetchone()[0],1)
        self.assertEqual(self.m.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0],0)

    async def test_add_volume_preserves_usage_and_expiry(self):
        source=await self.source("v2ray_vol")
        self.port.payload["used_traffic"]=4*1024**3
        row=self.change(source)
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.port.payload["data_limit"],30*1024**3)
        self.assertEqual(self.port.payload["used_traffic"],4*1024**3)
        self.assertEqual(self.port.payload["expire"],0)
        self.assertEqual(self.port.calls.count("modify"),1)

    async def test_expired_renewal_uses_current_time(self):
        source=await self.source()
        row=self.change(source)
        self.w.clock=lambda:1900000000
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.port.payload["expire"],1900000000+20*86400)

    async def test_unpaid_wrong_customer_and_disabled_worker(self):
        source=await self.source()
        row=self.change(source,paid=False)
        self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.approve(row)
        self.assertEqual(await self.process(row,uid=456),"NOT_CLAIMED")
        self.ready=False
        self.assertEqual(await self.process(row),"UNAVAILABLE")
        self.assertEqual(self.state(row),"WAITING")
        self.assertNotIn("modify",self.port.calls)

    async def test_mismatch_and_uncertainty_never_replay(self):
        source=await self.source()
        row=self.change(source)
        self.port.payload["expire"]+=1
        self.assertEqual(await self.process(row),"HOLD")
        self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.assertNotIn("modify",self.port.calls)
        self.assertEqual(self.m.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0],1)

    async def test_uncertain_remote_write_holds_fence(self):
        source=await self.source()
        row=self.change(source)
        async def fail(*a,**kw):
            self.port.calls.append("modify")
            self.port.payload.update(kw)
            raise TimeoutError()
        self.port.modify=fail
        self.assertEqual(await self.process(row),"HOLD")
        self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.assertEqual(self.port.calls.count("modify"),1)
        self.assertEqual(self.m.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0],1)

    async def test_recover_committed_core_without_repeat(self):
        source=await self.source()
        row=self.change(source)
        with patch("nvl_retail_v2ray_changes.transition",side_effect=sqlite3.OperationalError("fixture")):
            with self.assertRaises(sqlite3.OperationalError):
                await self.process(row)
        self.assertEqual(self.state(row),"RUNNING")
        self.assertTrue(self.w.recover_completed(self.r,self.m,row["id"],123))
        self.assertEqual(self.state(row),"READY")
        self.assertEqual(self.port.calls.count("modify"),1)

    async def test_missing_owner_never_mutates(self):
        source=await self.source()
        row=self.change(source)
        self.m.execute("UPDATE retail_master_ownership SET customer_id=999")
        self.m.commit()
        self.assertEqual(await self.process(row),"HOLD")
        self.assertNotIn("modify",self.port.calls)

    async def test_legacy_uuid_subscription_can_still_renew(self):
        def old_name(conn, req):
            return creation._identity(req)[0]
        with patch("nvl_retail_fenced_adapter._next_v2ray_username",side_effect=old_name):
            source=await self.source()
        username=self.port.payload["username"]
        self.assertTrue(username.startswith("rt_"))
        row=self.change(source)
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.port.payload["username"],username)
        self.assertEqual(self.port.calls.count("create"),1)

    async def test_previous_readable_subscription_can_still_renew(self):
        with patch("nvl_retail_fenced_adapter._next_v2ray_username",return_value="nvl_1_01"):
            source=await self.source()
        row=self.change(source)
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.port.payload["username"],"nvl_1_01")
        self.assertEqual(self.port.calls.count("create"),1)
