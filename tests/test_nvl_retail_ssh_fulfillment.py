import asyncio
import sqlite3
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_fulfillment as fulfillment
import nvl_retail_ssh_fulfillment as ssh
import nvl_shared_account_fence as fence


class SSHFulfillmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.retail=sqlite3.connect(":memory:")
        self.addCleanup(self.retail.close)
        store.initialize(self.retail)
        self.master=sqlite3.connect(":memory:")
        self.addCleanup(self.master.close)
        self.master.execute("PRAGMA foreign_keys=ON")
        self.master.execute("""CREATE TABLE ssh_accounts (
          username TEXT PRIMARY KEY,password TEXT,expire_date TEXT,creation_date TEXT,
          users_limit INTEGER,status TEXT,agent_id INTEGER DEFAULT 0,conn_mode TEXT,
          service_type TEXT,host TEXT,hold_active INTEGER,
          hold_deadline TEXT,hold_duration_days INTEGER)""")
        with self.master:
            self.master.execute("BEGIN IMMEDIATE")
            ssh.install_schema(self.master)
        self.calls=[]
        self.sent=[]
        self.allowed=True
        self.ready=True
        self.host="relay1"
        self.fail=None
        self.drift=False
        self.worker=ssh.SSHFulfillment(
            ready=lambda:self.ready,assert_write_allowed=self.guard,
            route=lambda db:self.host,schedule=lambda days,now:SimpleNamespace(
                linux_expire_date="2030-01-03",visible_expire_date="2030-01-01",
                hold_deadline="2029-12-03 00:00:00"),
            run_cmd=self.run_cmd,sync_limit=self.sync,
            build_invoice=self.invoice)

    def guard(self,db):
        if not self.allowed:
            raise RuntimeError("failover")

    async def run_cmd(self,*args,**kw):
        action=args[1] if args[0]=="sudo" else args[0]
        self.calls.append(action)
        if self.drift and action=="chpasswd":
            self.host="relay2"
        return (action!=self.fail,"","")

    async def sync(self,username,limit):
        self.calls.append("sync")
        return self.fail!="sync"

    async def invoice(self,username):
        return "SSH invoice "+username

    async def send(self,uid,text):
        self.sent.append((uid,text))
        return True

    def order(self,kind="ssh",approved=True,mode="LIVE"):
        product=store.publish_product(self.retail,title="test",service_type=kind,
            duration_days=30,users_limit=2,price_toman=125000)
        row=store.create_order(self.retail,telegram_user_id=123,product_id=product,
            order_id=str(uuid.uuid4()),checkout_mode=mode,payment_method="RECEIPT")
        if approved:
            rid=receipts.submit(self.retail,telegram_user_id=123,order_id=row["id"],
                file_unique_id=row["id"],photo=b"\xff\xd8"+row["id"].encode()+b"\xff\xd9")
            receipts.review(self.retail,receipt_id=rid,reviewer_id=7,approve=True)
        return row

    async def process(self,row):
        return await self.worker.process(self.retail,self.master,row["id"])

    def state(self,row):
        return self.retail.execute("SELECT fulfillment_state FROM orders WHERE id=?",
                                   (row["id"],)).fetchone()[0]

    def test_held_validity_is_reserved_until_activation(self):
        from datetime import datetime
        now=datetime(2027,1,1,12)
        expiry,remaining=ssh.held_validity_display("2027-01-03 12:00:00",30,now=now)
        self.assertIn("پس از فعال‌سازی",expiry)
        self.assertIn("30 روز",remaining)
        self.assertNotIn("30 روز",ssh.held_validity_display(
            "2027-01-01 12:00:00",30,now=now)[1])
        self.assertEqual(ssh.held_validity_display(None,30,now=now)[0],"نامشخص")

    async def test_purchase_delivery_and_fence(self):
        row=self.order()
        self.assertEqual(fulfillment.pending(self.retail,fulfillment._SSH),[row["id"]])
        self.assertEqual(fulfillment.pending(self.retail),[])
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.assertEqual(self.calls,["useradd","chpasswd","sync","id"])
        acct=self.master.execute("SELECT username,agent_id,host,status,users_limit,hold_active FROM ssh_accounts").fetchone()
        self.assertEqual(acct[0],"nvl1_01")
        self.assertEqual(acct[1:],(0,"relay1",ssh._ACTIVE,2,1))
        with self.assertRaises(fence.FenceConflict):
            fence.acquire(self.master,acct[0],actor="legacy",operation_id="legacy1")
        self.assertTrue(await self.worker.deliver(self.retail,self.master,row["id"],self.send))
        self.assertEqual(self.sent,[(123,"SSH invoice "+acct[0])])
        self.assertEqual(self.state(row),"DELIVERED")

    async def test_redelivery_never_creates_linux_user_again(self):
        row=self.order()
        self.assertEqual(await self.process(row),"READY")
        self.assertFalse(await self.worker.redeliver(self.retail,self.master,row["id"],self.send))
        self.assertTrue(await self.worker.deliver(self.retail,self.master,row["id"],self.send))
        self.assertTrue(await self.worker.redeliver(self.retail,self.master,row["id"],self.send))
        self.assertEqual(len(self.sent),2)
        self.assertEqual(self.calls.count("useradd"),1)
        self.assertEqual(self.state(row),"DELIVERED")
        self.master.execute("UPDATE ssh_accounts SET status='disabled'")
        self.master.commit()
        self.assertFalse(await self.worker.redeliver(self.retail,self.master,row["id"],self.send))
        self.assertEqual(len(self.sent),2)

    async def test_structured_delivery_rechecks_password_and_owner(self):
        from ssh_credential_ui import SSHConnection, SSHDelivery
        row=self.order()
        self.assertEqual(await self.process(row),"READY")
        name,pw=self.master.execute("SELECT username,password FROM ssh_accounts").fetchone()
        async def build(username):
            return SSHDelivery("fixture invoice",SSHConnection("relay.example",2252,username,pw,"direct",7300,True))
        self.worker.build_delivery=build
        self.assertTrue(await self.worker.deliver(self.retail,self.master,row["id"],self.send))
        self.assertIsInstance(self.sent[-1][1],SSHDelivery)
        self.assertTrue(await self.worker.redeliver(self.retail,self.master,row["id"],self.send))
        self.master.execute("UPDATE ssh_accounts SET password='changed'")
        self.master.commit()
        self.assertFalse(await self.worker.redeliver(self.retail,self.master,row["id"],self.send))
        self.assertEqual(len(self.sent),2)
        self.assertEqual(self.calls.count("useradd"),1)

    async def test_unpaid_preview_and_v2ray_ignored(self):
        for row in (self.order(approved=False),self.order(approved=False,mode="PREVIEW"),
                    self.order(kind="v2ray")):
            self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.assertEqual(self.calls,[])

    async def test_readiness_and_failover_guard(self):
        row=self.order()
        self.ready=False
        self.assertEqual(await self.process(row),"UNAVAILABLE")
        self.ready=True
        self.allowed=False
        self.assertEqual(await self.process(row),"HOLD")
        self.assertEqual(self.calls,[])
        self.assertEqual(self.master.execute("SELECT COUNT(*) FROM ssh_accounts").fetchone()[0],0)

    async def test_partial_linux_failure_no_replay(self):
        row=self.order()
        self.fail="chpasswd"
        self.assertEqual(await self.process(row),"HOLD")
        self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.assertEqual(self.calls,["useradd","chpasswd"])
        self.assertEqual(self.master.execute("SELECT status FROM ssh_accounts").fetchone()[0],ssh._RESERVED)
        self.assertEqual(self.master.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0],1)
        self.assertFalse(await self.worker.deliver(self.retail,self.master,row["id"],self.send))

    async def test_route_changed_prevents_finalization(self):
        row=self.order()
        self.drift=True
        self.assertEqual(await self.process(row),"HOLD")
        self.assertEqual(self.master.execute("SELECT status FROM ssh_accounts").fetchone()[0],ssh._RESERVED)
        self.assertEqual(self.master.execute("SELECT state FROM retail_core_operations").fetchone()[0],"HOLD_RECONCILE")

    async def test_failed_delivery_and_retry(self):
        row=self.order()
        await self.process(row)
        async def fail(*a):
            raise TimeoutError()
        self.assertFalse(await self.worker.deliver(self.retail,self.master,row["id"],fail))
        self.assertEqual(self.state(row),"READY")
        self.assertTrue(await self.worker.deliver(self.retail,self.master,row["id"],self.send))
        self.assertEqual(self.calls.count("useradd"),1)

    async def test_recover_committed_core(self):
        row=self.order()
        await self.process(row)
        self.retail.execute("UPDATE orders SET fulfillment_state='RUNNING',service_ref=NULL WHERE id=?",(row["id"],))
        self.retail.commit()
        self.assertTrue(self.worker.recover_completed(self.retail,self.master,row["id"]))
        self.assertEqual(self.state(row),"READY")
        self.assertEqual(self.calls.count("useradd"),1)

    async def test_existing_account_not_adopted(self):
        row=self.order()
        self.master.execute("INSERT INTO ssh_accounts(username,agent_id) VALUES('NVL1_01',99)")
        self.master.commit()
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.master.execute("SELECT agent_id FROM ssh_accounts WHERE username='NVL1_01'").fetchone()[0],99)
        self.assertEqual(self.master.execute("SELECT username FROM retail_ssh_ownership").fetchone()[0],"nvl1_02")

    async def test_legacy_ssh_identity_recovery_and_redelivery(self):
        row=self.order()
        name,_=fulfillment._identity(fulfillment._request(row))
        with patch("nvl_retail_fenced_adapter._next_retail_username",return_value=name):
            self.assertEqual(await self.process(row),"READY")
        self.retail.execute("UPDATE orders SET fulfillment_state='RUNNING',service_ref=NULL")
        self.retail.commit()
        self.assertTrue(self.worker.recover_completed(self.retail,self.master,row["id"]))
        self.assertTrue(await self.worker.deliver(self.retail,self.master,row["id"],self.send))
        self.assertTrue(await self.worker.redeliver(self.retail,self.master,row["id"],self.send))
        self.assertEqual(self.sent,[(123,"SSH invoice "+name)]*2)

    async def test_ssh_owner_mismatch_blocks_delivery(self):
        row=self.order()
        self.assertEqual(await self.process(row),"READY")
        with self.master:
            self.master.execute("UPDATE ssh_accounts SET username='nvl2_01'")
            self.master.execute("UPDATE retail_ssh_ownership SET username='nvl2_01'")
        self.assertFalse(await self.worker.deliver(self.retail,self.master,row["id"],self.send))
        self.assertEqual(self.sent,[])

    async def test_concurrent_claim(self):
        row=self.order()
        results=await asyncio.gather(self.process(row),self.process(row))
        self.assertEqual(set(results),{"READY","NOT_CLAIMED"})
        self.assertEqual(self.calls.count("useradd"),1)


class StartupCleanupTests(unittest.TestCase):
    def test_legacy_startup_cleans_only_unowned_reservations(self):
        # Exercise the actual small startup block without importing/running
        # the Legacy bot (which requires its production environment).
        from pathlib import Path
        import textwrap
        source=(Path(__file__).resolve().parents[1]/"bot_final_v49-2.py").read_text(encoding="utf-8")
        start=source.index('        reservation_cleanup = "DELETE FROM ssh_accounts')
        end=source.index("        if n_cleaned:",start)
        block=textwrap.dedent(source[start:end])
        for tables in ((),("retail_master_ownership",),("retail_ssh_ownership",),
                       ("retail_master_ownership","retail_ssh_ownership")):
            with self.subTest(tables=tables):
                db=sqlite3.connect(":memory:")
                try:
                    db.execute("CREATE TABLE ssh_accounts(username TEXT PRIMARY KEY,status TEXT)")
                    names=["old","v2","ssh"]
                    db.executemany("INSERT INTO ssh_accounts VALUES (?,?)",
                                   [(name,ssh._RESERVED) for name in names])
                    db.execute("INSERT INTO ssh_accounts VALUES (?,?)",("active",ssh._ACTIVE))
                    protected=[]
                    for table,name in (("retail_master_ownership","v2"),("retail_ssh_ownership","ssh")):
                        if table in tables:
                            db.execute(f"CREATE TABLE {table}(username TEXT)")
                            db.execute(f"INSERT INTO {table} VALUES(?)",(name,))
                            protected.append(name)
                    scope={"c":db}
                    exec(compile(block,"<startup-cleanup>","exec"),scope)
                    self.assertEqual(scope["n_cleaned"],3-len(protected))
                    self.assertEqual({r[0] for r in db.execute("SELECT username FROM ssh_accounts")},
                                     {"active",*protected})
                finally:
                    db.close()
