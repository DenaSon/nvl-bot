import sqlite3
import unittest
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_changes as changes
import nvl_retail_change_execution as execution
import nvl_retail_ssh_fulfillment as creation
import nvl_retail_ssh_changes as renew
import nvl_retail_core_contract as core


def schedule(days,created):
    visible=created+timedelta(days=days)
    deadline=created+timedelta(days=3)
    linux=max(visible,deadline+timedelta(days=1))
    return SimpleNamespace(visible_expire_date=visible.date().isoformat(),
        hold_deadline=deadline.strftime("%Y-%m-%d %H:%M:%S"),
        linux_expire_date=linux.date().isoformat())


class SSHRenewalTests(unittest.IsolatedAsyncioTestCase):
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
          service_type TEXT,host TEXT,hold_active INTEGER,
          hold_deadline TEXT,hold_duration_days INTEGER)""")
        with self.m:
            self.m.execute("BEGIN IMMEDIATE")
            creation.install_schema(self.m)
        # Match the existing visible-expiry trigger's behavior on hold changes.
        self.m.execute("""CREATE TRIGGER hold_expiry AFTER UPDATE OF hold_duration_days ON ssh_accounts
            WHEN NEW.hold_active=1 AND NEW.hold_duration_days>0
            BEGIN UPDATE ssh_accounts SET expire_date=date(NEW.creation_date,
                printf('+%d days',NEW.hold_duration_days)) WHERE username=NEW.username; END""")
        self.m.commit()
        self.now=datetime(2027,1,1,12)
        self.ready=True
        self.allowed=True
        self.host="relay1"
        self.calls=[]
        self.sent=[]
        self.linux={}
        self.creator=creation.SSHFulfillment(ready=lambda:self.ready,
            assert_write_allowed=self.guard,route=lambda db:self.host,
            schedule=schedule,run_cmd=self.run_cmd,sync_limit=self.sync,
            build_invoice=self.invoice)
        self.worker=renew.Worker(ready=lambda:self.ready,guard=self.guard,
            route=lambda db:self.host,schedule=schedule,run_cmd=self.run_cmd,
            read_account=self.read,clock=lambda:self.now)

    def guard(self,db):
        if not self.allowed:
            raise RuntimeError("failover")

    async def run_cmd(self,*args,**kwargs):
        self.calls.append(args)
        if args[:2]==("sudo","useradd"):
            self.linux[args[-1]]=renew.LinuxAccount(1001,args[-2],"P")
        elif args[:4]==("sudo","-n","usermod","-e"):
            self.linux[args[-1]]=renew.LinuxAccount(1001,args[-2],"P")
        return True,"",""

    async def read(self,username):
        return self.linux[username]

    async def sync(self,*a):
        return True

    async def invoice(self,username):
        return "SSH invoice "+username

    async def send(self,uid,text):
        self.sent.append((uid,text))
        return True

    def approve(self,row,uid=123):
        rid=receipts.submit(self.r,telegram_user_id=uid,order_id=row["id"],
            file_unique_id=row["id"],photo=b"\xff\xd8"+row["id"].encode()+b"\xff\xd9")
        self.assertTrue(receipts.review(self.r,receipt_id=rid,reviewer_id=7,approve=True))

    async def source(self,hold=False,days=30):
        pid=store.publish_product(self.r,title="SSH",service_type="ssh",
            duration_days=days,users_limit=2,price_toman=125000)
        row=store.create_order(self.r,telegram_user_id=123,product_id=pid,
            order_id=str(uuid.uuid4()),checkout_mode="LIVE",payment_method="RECEIPT")
        self.approve(row)
        with patch("nvl_retail_ssh_fulfillment.datetime") as clock:
            clock.now.return_value=self.now
            self.assertEqual(await self.creator.process(self.r,self.m,row["id"]),"READY")
        self.assertTrue(await self.creator.deliver(self.r,self.m,row["id"],self.send))
        if not hold:
            with self.m:
                self.m.execute("UPDATE ssh_accounts SET hold_active=0,hold_deadline=NULL,hold_duration_days=NULL")
            username=next(iter(self.linux))
            expiry=self.m.execute("SELECT expire_date FROM ssh_accounts").fetchone()[0]
            self.linux[username]=renew.LinuxAccount(1001,expiry,"P")
        return row

    def order(self,source,days=20,paid=True):
        opt=changes.publish_option(self.r,service_type="ssh",action="renew",quantity=days,price_toman=75000)
        row=changes.create_change_order(self.r,telegram_user_id=123,source_order_id=source["id"],
            option_id=opt,order_id=str(uuid.uuid4()),checkout_mode="LIVE",live_ready=True)
        if paid:
            self.approve(row)
        return row

    async def process(self,row,uid=123):
        return await self.worker.process(self.r,self.m,row["id"],uid)

    def state(self,row):
        return self.r.execute("SELECT fulfillment_state FROM orders WHERE id=?",(row["id"],)).fetchone()[0]

    def count_writes(self):
        return sum(a[:4]==("sudo","-n","usermod","-e") for a in self.calls)

    async def test_active_renewal_preserves_account_and_delivers_once(self):
        source=await self.source()
        row=self.order(source)
        before=self.m.execute("SELECT username,password,host,users_limit FROM ssh_accounts").fetchone()
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.m.execute("SELECT expire_date FROM ssh_accounts").fetchone()[0],"2027-02-20")
        self.assertEqual(self.m.execute("SELECT username,password,host,users_limit FROM ssh_accounts").fetchone(),before)
        self.assertEqual(self.count_writes(),1)
        self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.assertTrue(await self.worker.deliver(self.r,self.m,row["id"],123,self.send))
        self.assertFalse(await self.worker.deliver(self.r,self.m,row["id"],123,self.send))
        self.assertEqual(self.state(row),"DELIVERED")
        self.assertEqual(self.m.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0],0)

    async def test_hidden_hold_preserves_deadline_and_adds_days(self):
        source=await self.source(hold=True,days=1)
        row=self.order(source,days=20)
        deadline=self.m.execute("SELECT hold_deadline FROM ssh_accounts").fetchone()[0]
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.m.execute("SELECT hold_active,hold_deadline,hold_duration_days,expire_date FROM ssh_accounts").fetchone(),
                         (1,deadline,21,"2027-01-22"))
        self.assertEqual(self.linux[next(iter(self.linux))].expiry,"2027-01-22")

    async def test_expired_unlocked_renewal_starts_today(self):
        source=await self.source()
        self.now=datetime(2027,3,1,12)
        with self.m:
            self.m.execute("UPDATE ssh_accounts SET status=?",(renew._INACTIVE,))
        row=self.order(source)
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.m.execute("SELECT expire_date,status FROM ssh_accounts").fetchone(),
                         ("2027-03-21",renew._ACTIVE))

    async def test_locked_account_never_unlocked_or_recreated(self):
        source=await self.source()
        row=self.order(source)
        user=next(iter(self.linux))
        expiry=self.linux[user].expiry
        self.linux[user]=renew.LinuxAccount(1001,expiry,"L")
        self.assertEqual(await self.process(row),"HOLD")
        self.assertEqual(self.count_writes(),0)
        self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.assertEqual(sum(a[:2]==("sudo","useradd") for a in self.calls),1)
        self.assertEqual(self.linux[user].password_status,"L")

    async def test_missing_linux_account_never_recreated(self):
        source=await self.source()
        row=self.order(source)
        self.linux.clear()
        self.assertEqual(await self.process(row),"HOLD")
        self.assertEqual(self.count_writes(),0)
        self.assertEqual(sum(a[:2]==("sudo","useradd") for a in self.calls),1)

    async def test_short_hold_extension_preserves_linux_safety_margin(self):
        source=await self.source(hold=True,days=1)
        row=self.order(source,days=1)
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(self.count_writes(),0)
        self.assertEqual(self.m.execute("SELECT hold_duration_days,expire_date FROM ssh_accounts").fetchone(),
                         (2,"2027-01-03"))
        self.assertEqual(self.linux[next(iter(self.linux))].expiry,"2027-01-05")

    async def test_expired_hold_is_not_raced_with_activation(self):
        source=await self.source(hold=True)
        self.now+=timedelta(days=3)
        row=self.order(source)
        self.assertEqual(await self.process(row),"HOLD")
        self.assertEqual(self.count_writes(),0)

    async def test_paid_owner_type_and_failover_checks(self):
        source=await self.source()
        row=self.order(source,paid=False)
        self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.approve(row)
        self.assertEqual(await self.process(row,uid=456),"NOT_CLAIMED")
        self.assertEqual(execution.selected(self.r,123,"WAITING",execution._V2RAY),[])
        self.ready=False
        self.assertEqual(await self.process(row),"UNAVAILABLE")
        self.ready=True
        self.allowed=False
        self.assertEqual(await self.process(row),"HOLD")
        self.assertEqual(self.count_writes(),0)

    async def test_remote_uncertainty_keeps_fence_and_never_replays(self):
        source=await self.source()
        row=self.order(source)
        real=self.worker.run_cmd
        async def fail(*args,**kwargs):
            await real(*args,**kwargs)
            raise TimeoutError()
        self.worker.run_cmd=fail
        self.assertEqual(await self.process(row),"HOLD")
        self.assertEqual(await self.process(row),"NOT_CLAIMED")
        self.assertEqual(self.count_writes(),1)
        self.assertEqual(self.m.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0],1)
        self.assertEqual(core.get_operation(self.m,row["operation_id"],row["customer_id"]).state,"HOLD_RECONCILE")

    async def test_recover_committed_core_without_repeat(self):
        source=await self.source()
        row=self.order(source)
        with patch("nvl_retail_change_execution.transition",side_effect=sqlite3.OperationalError("fixture")):
            with self.assertRaises(sqlite3.OperationalError):
                await self.process(row)
        self.assertEqual(self.state(row),"RUNNING")
        self.assertTrue(self.worker.recover_completed(self.r,self.m,row["id"],123))
        self.assertEqual(self.state(row),"READY")
        self.assertEqual(self.count_writes(),1)

    async def test_linux_status_reader_no_shadow_passwords(self):
        for user in ("rt_fixture","nvl1_01"):
            entry=SimpleNamespace(pw_uid=1001,pw_shell="/bin/false")
            with patch("nvl_retail_ssh_changes.pwd.getpwnam",return_value=entry), patch(
                    "nvl_retail_ssh_changes._read_output",new=AsyncMock(side_effect=[
                        "Account expires : 2027-02-20\n",user+" P 2027-01-01 0 99999 7 -1\n"])) as read:
                self.assertEqual(await renew.read_linux_account(user),renew.LinuxAccount(1001,"2027-02-20","P"))
                self.assertEqual(read.await_args_list[0].args,("sudo","-n","chage","-l","-i",user))
                self.assertEqual(read.await_args_list[1].args,("sudo","-n","passwd","-S",user))

    async def test_legacy_ssh_name_can_still_renew(self):
        from nvl_retail_fulfillment import _identity
        with patch("nvl_retail_fenced_adapter._next_retail_username",side_effect=lambda db,req:_identity(req)[0]):
            source=await self.source()
        name=next(iter(self.linux))
        self.assertTrue(name.startswith("rt_"))
        row=self.order(source)
        self.assertEqual(await self.process(row),"READY")
        self.assertEqual(list(self.linux),[name])
