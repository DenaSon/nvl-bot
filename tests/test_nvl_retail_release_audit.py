import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid

import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_master_adapter as master
import nvl_retail_ssh_fulfillment as ssh
from nvl_superadmin_access import REVOKED_LEGACY_ADMIN_ID
from ops.nvl_retail_release_audit import audit


class ReleaseAuditTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.rp=Path(folder.name)/"retail.db"
        self.mp=Path(folder.name)/"master.db"
        db=sqlite3.connect(self.rp)
        try:
            store.initialize(db)
        finally:
            db.close()
        db=sqlite3.connect(self.mp)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("""CREATE TABLE ssh_accounts (
                username TEXT PRIMARY KEY,password TEXT,expire_date TEXT,creation_date TEXT,
                users_limit INTEGER,status TEXT,agent_id INTEGER DEFAULT 0,conn_mode TEXT,
                service_type TEXT,data_limit REAL,sub_url TEXT,host TEXT,hold_active INTEGER,
                hold_deadline TEXT,hold_duration_days INTEGER)""")
            db.execute("CREATE TABLE settings(key TEXT,value TEXT)")
            db.execute("CREATE TABLE host_pool(host TEXT)")
            db.execute("CREATE TABLE failover_operations(id INTEGER,status TEXT)")
            db.execute("CREATE TABLE bot_access(telegram_id INTEGER,role TEXT,active INTEGER)")
            db.executemany("INSERT INTO bot_access VALUES(?,?,?)",
                [(7,"super_admin",1),(REVOKED_LEGACY_ADMIN_ID,"super_admin",1),(9,"admin",1)])
            master.install_schema(db)
            ssh.install_schema(db)
            db.commit()
        finally:
            db.close()

    def digest(self):
        return [hashlib.sha256(p.read_bytes()).hexdigest() for p in (self.rp,self.mp)]

    def test_clean_snapshot_is_not_production_permit_and_does_not_write(self):
        before=self.digest()
        result=audit(self.rp,self.mp)
        self.assertTrue(result["local_data_clear"])
        self.assertFalse(result["production_ready"])
        self.assertEqual(result["counts"]["active_superadmins"],1)
        self.assertIn("legacy_account_mutation_coverage",result["external_gates"])
        self.assertEqual(self.digest(),before)

    def test_missing_schema_and_same_database(self):
        with sqlite3.connect(self.mp) as db:
            db.execute("DROP TABLE retail_ssh_ownership")
        result=audit(self.rp,self.mp)
        self.assertFalse(result["local_data_clear"])
        self.assertIn("master_tables",result["blockers"])
        with self.assertRaises(ValueError):
            audit(self.rp,self.rp)

    def test_unmatched_paid_and_delivered_orders(self):
        db=sqlite3.connect(self.rp)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            p=store.publish_product(db,title="test",service_type="ssh",
                duration_days=30,users_limit=1,price_toman=125000)
            oid=str(uuid.uuid4())
            store.create_order(db,telegram_user_id=123,product_id=p,order_id=oid,
                checkout_mode="LIVE",payment_method="RECEIPT")
            db.execute("UPDATE orders SET payment_state='PAID',fulfillment_state='DELIVERED' WHERE id=?",(oid,))
            db.commit()
        finally:
            db.close()
        result=audit(self.rp,self.mp)
        self.assertIn("paid_receipt_without_approval",result["blockers"])
        self.assertIn("ready_without_verified_core",result["blockers"])
        self.assertNotIn(oid,str(result))

    def test_failover_and_fence_block_clear_status(self):
        with sqlite3.connect(self.mp) as db:
            db.execute("INSERT INTO failover_operations VALUES(1,'RUNNING')")
            db.execute("""INSERT INTO nvl_shared_account_fence
                (username_key,actor,operation_id,token) VALUES('private-account','retail','op','secret')""")
        result=audit(self.rp,self.mp)
        self.assertIn("active_failovers",result["blockers"])
        self.assertIn("shared_fences",result["blockers"])
        self.assertNotIn("private-account",str(result))
        self.assertNotIn("secret",str(result))
