import asyncio
import sqlite3
import unittest
import uuid
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace

import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_fulfillment as fulfillment
import nvl_retail_master_adapter as master
import nvl_retail_ssh_fulfillment as ssh
import nvl_shared_account_fence as fence
from test_nvl_retail_master_adapter import Port


class FulfillmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        store.initialize(self.db)
        self.master=sqlite3.connect(":memory:")
        self.addCleanup(self.master.close)
        self.master.execute("PRAGMA foreign_keys=ON")
        self.master.execute("""CREATE TABLE ssh_accounts (
          username TEXT PRIMARY KEY,password TEXT,expire_date TEXT,creation_date TEXT,
          users_limit INTEGER,status TEXT,agent_id INTEGER DEFAULT 0,conn_mode TEXT,
          service_type TEXT,data_limit REAL,sub_url TEXT,host TEXT,hold_active INTEGER,
          hold_deadline TEXT,hold_duration_days INTEGER)""")
        master.install_schema(self.master)
        fence.install_schema(self.master)
        self.master.commit()
        with self.master:
            self.master.execute("BEGIN IMMEDIATE")
            ssh.install_schema(self.master)
        self.ready=True
        self.authorized=True
        self.worker=fulfillment.MarzbanFulfillment(
            adapter_options=dict(backend_id="mb:fixture",calendar_zone="UTC",
                subscription_base="https://sub.example.test",
                approved_subscription_origins=["https://sub.example.test"],
                authorize=lambda *a:self.authorized),
            inbound_tags=["a"],ready=lambda:self.ready)
        self.port=Port()
        self.sent=[]

    def order(self,service_type="v2ray",mode="LIVE",approved=True,uid=123):
        pid=store.publish_product(self.db,title="test",service_type=service_type,
            duration_days=0 if service_type=="v2ray_vol" else 30,
            users_limit=None if service_type=="v2ray_vol" else 2,
            quota_bytes=10*1024**3 if service_type=="v2ray_vol" else None,
            price_toman=125000)
        row=store.create_order(self.db,telegram_user_id=uid,product_id=pid,
            order_id=str(uuid.uuid4()),checkout_mode=mode,payment_method="RECEIPT")
        if approved:
            rid=receipts.submit(self.db,telegram_user_id=uid,order_id=row["id"],
                file_unique_id=row["id"],photo=b"\xff\xd8"+row["id"].encode()+b"\xff\xd9")
            receipts.review(self.db,receipt_id=rid,reviewer_id=7,approve=True)
        return row

    async def process(self,row):
        return await self.worker.process(self.db,self.master,row["id"],self.port)

    def state(self,row):
        return self.db.execute("SELECT fulfillment_state FROM orders WHERE id=?",(row["id"],)).fetchone()[0]

    async def send(self,uid,link):
        self.sent.append((uid,link))
        return True

    async def test_approved_purchase_and_delivery_once(self):
        row=self.order()
        self.assertEqual(fulfillment.pending(self.db),[row["id"]])
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.assertEqual(self.port.calls.count("create"),1)
        self.assertTrue(await self.worker.deliver(self.db,self.master,row["id"],self.send))
        self.assertEqual(self.state(row),"DELIVERED")
        self.assertEqual(self.sent,[(123,"https://sub.example.test/sub/fixture")])
        self.assertFalse(await self.worker.deliver(self.db,self.master,row["id"],self.send))

    async def test_redelivery_uses_existing_verified_link(self):
        row=self.order()
        self.assertEqual(await self.process(row),"READY")
        self.assertFalse(await self.worker.redeliver(self.db,self.master,row["id"],self.send))
        self.assertTrue(await self.worker.deliver(self.db,self.master,row["id"],self.send))
        self.assertTrue(await self.worker.redeliver(self.db,self.master,row["id"],self.send))
        self.assertEqual(len(self.sent),2)
        self.assertEqual(self.port.calls.count("create"),1)
        self.assertEqual(self.state(row),"DELIVERED")
        self.master.execute("UPDATE ssh_accounts SET sub_url='https://unapproved.test/secret'")
        self.master.commit()
        self.assertFalse(await self.worker.redeliver(self.db,self.master,row["id"],self.send))
        self.assertEqual(len(self.sent),2)

    async def test_volume_order(self):
        row=self.order("v2ray_vol")
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.port.payload["data_limit"],10*1024**3)

    async def test_unpaid_preview_and_ssh_not_dispatched(self):
        rows=[self.order(approved=False),self.order(mode="PREVIEW",approved=False),self.order("ssh")]
        for row in rows:
            self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.assertEqual(fulfillment.pending(self.db),[])
        self.assertEqual(self.port.calls,[])

    async def test_readiness_and_policy(self):
        row=self.order()
        self.ready=False
        self.assertEqual(await self.process(row),"UNAVAILABLE")
        self.assertEqual(self.state(row),"WAITING")
        self.ready=True
        self.authorized=False
        self.assertEqual(await self.process(row),"HOLD")
        self.assertEqual(self.port.calls,[])
        self.assertEqual(self.master.execute("SELECT COUNT(*) FROM ssh_accounts").fetchone()[0],0)

    async def test_uncertain_create_no_replay(self):
        row=self.order()
        async def fail(*a,**kw):
            self.port.calls.append("create")
            raise TimeoutError()
        self.port.create=fail
        self.assertEqual(await self.process(row),"HOLD")
        self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.assertFalse(await self.worker.deliver(self.db,self.master,row["id"],self.send))
        self.assertEqual(self.port.calls.count("create"),1)

    async def test_ready_delivery_refuses_disabled_runtime(self):
        row=self.order()
        self.assertEqual(await self.process(row),"READY")
        self.ready=False
        self.assertFalse(await self.worker.deliver(self.db,self.master,row["id"],self.send))
        self.assertEqual(self.state(row),"READY")
        self.assertEqual(self.sent,[])
        self.ready=True
        self.assertTrue(await self.worker.deliver(self.db,self.master,row["id"],self.send))
        self.assertEqual(self.port.calls.count("create"),1)

    async def test_delivery_retry_does_not_create_again(self):
        row=self.order()
        await self.process(row)
        async def fail(*a):
            raise TimeoutError()
        self.assertFalse(await self.worker.deliver(self.db,self.master,row["id"],fail))
        self.assertEqual(self.state(row),"READY")
        self.assertTrue(await self.worker.deliver(self.db,self.master,row["id"],self.send))
        self.assertEqual(self.port.calls.count("create"),1)

    async def test_recover_committed_core_without_replay(self):
        row=self.order()
        await self.process(row)
        # Simulate interruption after the Core commit but before Retail commit.
        self.db.execute("UPDATE orders SET fulfillment_state='RUNNING',service_ref=NULL WHERE id=?",(row["id"],))
        self.db.commit()
        self.assertTrue(self.worker.recover_completed(self.db,self.master,row["id"]))
        self.assertEqual(self.state(row),"READY")
        self.assertEqual(self.port.calls.count("create"),1)

    async def test_changed_master_link_not_delivered(self):
        row=self.order()
        await self.process(row)
        self.master.execute("UPDATE ssh_accounts SET sub_url='https://unapproved.test/secret'")
        self.master.commit()
        self.assertFalse(await self.worker.deliver(self.db,self.master,row["id"],self.send))
        self.assertEqual(self.sent,[])
        self.assertEqual(self.state(row),"READY")

    async def test_concurrent_claim(self):
        row=self.order()
        first,second=await asyncio.gather(self.process(row),self.process(row))
        self.assertEqual({first,second},{"READY","NOT_CLAIMED"})
        self.assertEqual(self.port.calls.count("create"),1)

    async def test_readable_names_are_sequential_and_customer_scoped(self):
        first=self.order()
        self.assertEqual(await self.process(first),"READY")
        self.assertEqual(self.port.payload["username"],"nvl1_01")
        # The shared test port models one backend account at a time.
        self.port=Port()
        second=self.order("v2ray_vol")
        self.assertEqual(await self.process(second),"READY")
        self.assertEqual(self.port.payload["username"],"nvl1_02")
        self.assertTrue(await self.worker.deliver(self.db,self.master,first["id"],self.send))
        self.assertTrue(await self.worker.redeliver(self.db,self.master,first["id"],self.send))

    async def test_readable_name_skips_legacy_case_collision(self):
        self.master.execute("INSERT INTO ssh_accounts(username) VALUES ('NVL1_01')")
        self.master.commit()
        row=self.order()
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.port.payload["username"],"nvl1_02")

    async def test_sequence_shared_by_ssh_and_both_v2ray_types(self):
        creator=ssh.SSHFulfillment(ready=lambda:True,assert_write_allowed=lambda db:None,
            route=lambda db:"relay1",schedule=lambda days,now:SimpleNamespace(
                linux_expire_date="2030-01-03",visible_expire_date="2030-01-01",
                hold_deadline="2029-12-03 00:00:00"),
            run_cmd=AsyncMock(return_value=(True,"","")),sync_limit=AsyncMock(return_value=True),
            build_invoice=AsyncMock(return_value="SSH invoice"))
        first=self.order()
        with patch("nvl_retail_fenced_adapter._next_v2ray_username",return_value="nvl_1_07"):
            self.assertEqual(await self.process(first),"READY")
        second=self.order("ssh")
        self.assertEqual(await creator.process(self.db,self.master,second["id"]),"READY")
        self.assertEqual(self.master.execute("SELECT username FROM retail_ssh_ownership").fetchone()[0],"nvl1_08")
        self.port=Port()
        third=self.order("v2ray_vol")
        self.assertEqual(await self.process(third),"READY")
        self.assertEqual(self.port.payload["username"],"nvl1_09")
        fourth=self.order("ssh")
        self.assertEqual(await creator.process(self.db,self.master,fourth["id"]),"READY")
        self.assertEqual({r[0] for r in self.master.execute("SELECT username FROM retail_ssh_ownership")},
                         {"nvl1_08","nvl1_10"})
        other=self.order("ssh",uid=456)
        self.assertEqual(await creator.process(self.db,self.master,other["id"]),"READY")
        self.assertEqual(self.master.execute("SELECT username FROM retail_ssh_ownership WHERE customer_id=2").fetchone()[0],"nvl2_01")
        self.assertTrue(await creator.deliver(self.db,self.master,second["id"],self.send))
        self.assertTrue(await creator.redeliver(self.db,self.master,second["id"],self.send))
        self.assertEqual(self.sent[-2:],[(123,"SSH invoice")]*2)

    async def test_old_readable_name_remains_deliverable_and_advances_sequence(self):
        row=self.order()
        with patch("nvl_retail_fenced_adapter._next_v2ray_username",return_value="nvl_1_07"):
            self.assertEqual(await self.process(row),"READY")
        self.assertTrue(await self.worker.deliver(self.db,self.master,row["id"],self.send))
        self.assertTrue(await self.worker.redeliver(self.db,self.master,row["id"],self.send))
        self.port=Port()
        following=self.order()
        self.assertEqual(await self.process(following),"READY")
        self.assertEqual(self.port.payload["username"],"nvl1_08")

    async def test_legacy_uuid_name_remains_deliverable_and_recoverable(self):
        row=self.order()
        req=fulfillment._request(row)
        old,_=fulfillment._identity(req)
        with patch("nvl_retail_fenced_adapter._next_v2ray_username",return_value=old):
            self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.port.payload["username"],old)
        self.db.execute("UPDATE orders SET fulfillment_state='RUNNING',service_ref=NULL WHERE id=?",(row["id"],))
        self.db.commit()
        self.assertTrue(self.worker.recover_completed(self.db,self.master,row["id"]))
        self.assertTrue(await self.worker.deliver(self.db,self.master,row["id"],self.send))
        self.assertTrue(await self.worker.redeliver(self.db,self.master,row["id"],self.send))


    async def test_dynamic_inbounds_apply_only_to_new_orders(self):
        selected=["a"]
        self.worker.tag_provider=lambda conn:tuple(selected)
        first=self.order()
        self.assertEqual(await self.process(first),"READY")
        self.assertEqual(self.port.payload["inbounds"],{"vless":["a"]})
        selected.append("b")
        self.port=Port()
        second=self.order()
        self.assertEqual(await self.process(second),"READY")
        self.assertEqual(self.port.payload["inbounds"],{"vless":["a","b"]})
        self.assertTrue(await self.worker.deliver(self.db,self.master,first["id"],self.send))

    async def test_remote_username_collision_is_recorded_without_write(self):
        row=self.order()
        self.port.payload={"username":"nvl1_01"}
        self.assertEqual(await self.process(row),"HOLD")
        record=fulfillment.core.get_operation(self.master,row["operation_id"],row["customer_id"])
        self.assertEqual(record.reason_code,"USERNAME_EXISTS")
        self.assertNotIn("create",self.port.calls)
