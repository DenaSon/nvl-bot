import sqlite3
import unittest
import uuid

import nvl_retail_core_contract as core
import nvl_retail_marzban_execution as ex
import nvl_retail_master_adapter as master


def request(**changes):
    values=dict(operation_id=str(uuid.uuid4()),order_id=str(uuid.uuid4()),
                customer_id=7,product_version_id=3,service_type="v2ray",
                action="create",duration_days=30,users_limit=2)
    values.update(changes)
    return core.OperationRequest(**values)


class Port:
    backend_id="mb:fixture"
    def __init__(self):
        self.payload=None
        self.calls=[]
    async def read(self,username):
        self.calls.append("read")
        return ex.Observation("ABSENT") if self.payload is None else ex.Observation("PRESENT",self.payload.copy())
    async def create(self,username,**kw):
        self.calls.append("create")
        self.payload=dict(username=username,expire=kw["expire"],data_limit=kw["data_limit_bytes"],
                          status="active",note=kw["note"],data_limit_reset_strategy="no_reset",
                          inbounds={"vless":kw["selected_inbound_tags"]},subscription_url="/sub/fixture")
        return True
    async def modify(self,username,**kw):
        self.calls.append("modify")
        self.payload.update(kw)
        return True


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("""CREATE TABLE ssh_accounts (
          username TEXT PRIMARY KEY,password TEXT,expire_date TEXT,creation_date TEXT,
          users_limit INTEGER,status TEXT,agent_id INTEGER DEFAULT 0,conn_mode TEXT,
          service_type TEXT,data_limit REAL,sub_url TEXT,hold_active INTEGER,
          hold_deadline TEXT,hold_duration_days INTEGER)""")
        master.install_schema(self.db)
        self.db.commit()
        self.paid=True
        self.fence=True
        self.a=master.MasterAdapter(backend_id="mb:fixture",calendar_zone="UTC",
            subscription_base="https://sub.example.test",
            approved_subscription_origins=["https://sub.example.test"],
            authorize=lambda *a:self.paid,assert_fence=lambda *a:self.fence)
        self.req=request()
        self.port=Port()

    def prepare(self,req=None,**changes):
        args=dict(username="retail_test",service_ref="core:fixture",
                  anchor_epoch=1800000000,inbound_tags=["a"])
        args.update(changes)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.a.prepare(self.db,req or self.req,**args)

    async def run_order(self,req=None):
        req=req or self.req
        self.assertEqual(await self.a.execute(self.db,req.operation_id,req.customer_id,self.port),
                         "VERIFIED_PENDING_FINALIZE")
        return await self.a.finalize(self.db,req.operation_id,req.customer_id,self.port)

    def test_reserves_shared_account_and_preserves_on_restart(self):
        self.prepare()
        self.prepare()
        self.db.execute("INSERT INTO ssh_accounts(username,status) VALUES (?,?)",("legacy",master._RESERVED))
        self.assertEqual(master.cleanup_legacy_reservations(self.db),1)
        self.assertEqual(self.db.execute("SELECT username FROM ssh_accounts").fetchall(),[("retail_test",)])
        self.assertIsNone(self.a.owned_service(self.db,7,"core:fixture"))
        self.db.commit()
        with self.assertRaises((core.OperationConflict,ex.AdmissionDenied)):
            self.prepare(request(),service_ref="core:other")

    def test_existing_agent_account_not_adopted(self):
        self.db.execute("INSERT INTO ssh_accounts(username,agent_id) VALUES (?,?)",("retail_test",99))
        self.db.commit()
        with self.assertRaises(ex.AdmissionDenied):
            self.prepare()
        self.assertEqual(self.db.execute("SELECT agent_id FROM ssh_accounts").fetchone()[0],99)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM retail_master_ownership").fetchone()[0],0)

    async def test_purchase_renew_and_owner_isolation(self):
        self.prepare()
        self.assertEqual((await self.run_order()).state,"SUCCEEDED")
        self.assertIsNone(self.a.owned_service(self.db,8,"core:fixture"))
        meta=self.a.owned_service(self.db,7,"core:fixture")
        self.assertEqual(meta["expiry_epoch"],1800000000+30*86400)
        self.assertNotIn("sub_url",meta)
        self.assertEqual(self.db.execute("SELECT agent_id,users_limit,sub_url FROM ssh_accounts").fetchone(),
                         (0,2,"https://sub.example.test/sub/fixture"))
        renew=request(action="renew",duration_days=None,users_limit=None,
                      service_ref="core:fixture",value_kind="expiry_epoch",
                      expected_value=meta["expiry_epoch"],target_value=meta["expiry_epoch"]+86400)
        self.prepare(renew,anchor_epoch=None,inbound_tags=None)
        self.assertEqual((await self.run_order(renew)).state,"SUCCEEDED")
        self.assertEqual(self.a.owned_service(self.db,7,"core:fixture")["expiry_epoch"],renew.target_value)

    async def test_payment_and_fence_rechecked_before_dispatch(self):
        self.prepare()
        self.paid=False
        with self.assertRaises(ex.AdmissionDenied):
            await self.a.execute(self.db,self.req.operation_id,7,self.port)
        self.paid=True
        self.fence=False
        with self.assertRaises(ex.AdmissionDenied):
            await self.a.execute(self.db,self.req.operation_id,7,self.port)
        self.assertEqual(self.port.calls,[])
        self.assertEqual(ex.state(self.db,self.req.operation_id,7),"PREPARED")

    async def test_finalization_denied_without_losing_reservation(self):
        self.prepare()
        await self.a.execute(self.db,self.req.operation_id,7,self.port)
        self.port.payload["subscription_url"]="https://unapproved.test/sub"
        with self.assertRaises(ex.AdmissionDenied):
            await self.a.finalize(self.db,self.req.operation_id,7,self.port)
        self.assertEqual(self.db.execute("SELECT status FROM ssh_accounts").fetchone()[0],master._RESERVED)
        self.assertEqual(ex.state(self.db,self.req.operation_id,7),"VERIFIED_PENDING_FINALIZE")

    async def test_volume_and_absolute_addition(self):
        self.req=request(service_type="v2ray_vol",duration_days=0,users_limit=None,quota_bytes=1024)
        self.prepare()
        self.assertEqual((await self.run_order()).state,"SUCCEEDED")
        add=request(service_type="v2ray_vol",action="add_volume",duration_days=None,users_limit=None,
                    service_ref="core:fixture",value_kind="quota_bytes",expected_value=1024,target_value=2048)
        self.prepare(add,anchor_epoch=None,inbound_tags=None)
        self.assertEqual((await self.run_order(add)).state,"SUCCEEDED")
        self.assertEqual(self.a.owned_service(self.db,7,"core:fixture")["quota_bytes"],2048)

    async def test_missing_legacy_row_blocks_dispatch_and_never_adopts(self):
        self.prepare()
        self.db.execute("DELETE FROM ssh_accounts")
        self.db.commit()
        with self.assertRaises(ex.AdmissionDenied):
            await self.a.execute(self.db,self.req.operation_id,7,self.port)
        self.assertEqual(self.port.calls,[])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM retail_master_ownership").fetchone()[0],1)

    async def test_foreign_customer_cannot_prepare_renewal(self):
        self.prepare()
        await self.run_order()
        expiry=self.a.owned_service(self.db,7,"core:fixture")["expiry_epoch"]
        foreign=request(customer_id=8,action="renew",duration_days=None,users_limit=None,
                        service_ref="core:fixture",value_kind="expiry_epoch",expected_value=expiry,target_value=expiry+86400)
        with self.assertRaises(ex.AdmissionDenied):
            self.prepare(foreign,anchor_epoch=None,inbound_tags=None)


if __name__=="__main__":
    unittest.main()
