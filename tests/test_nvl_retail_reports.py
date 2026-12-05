import ast
from pathlib import Path
import sqlite3
import unittest
import uuid

import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_admin as admin


class RetailReportTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        store.initialize(self.db)
        self.pid=store.publish_product(self.db,title="test",service_type="ssh",
            duration_days=30,users_limit=1,price_toman=125000,price_stars=100)

    def order(self,mode="LIVE",method="RECEIPT",decision=None,phase="WAITING",uid=123):
        oid=str(uuid.uuid4())
        store.create_order(self.db,telegram_user_id=uid,product_id=self.pid,
            order_id=oid,checkout_mode=mode,payment_method=method)
        if decision is not None:
            rid=receipts.submit(self.db,telegram_user_id=uid,order_id=oid,
                file_unique_id=oid,photo=b"\xff\xd8"+oid.encode()+b"\xff\xd9")
            if decision!="pending":
                receipts.review(self.db,receipt_id=rid,reviewer_id=7,
                    approve=decision=="approve",reason=None if decision=="approve" else "unverified")
        with self.db:
            self.db.execute("UPDATE orders SET fulfillment_state=? WHERE id=?",(phase,oid))
        return oid

    def test_only_confirmed_receipt_orders_count_as_money(self):
        self.order(decision="approve",phase="DELIVERED")
        self.order(decision="approve",phase="HOLD")
        self.order(decision="reject")
        self.order(decision="pending")
        self.order()
        self.order(mode="PREVIEW",uid=456)
        stars=self.order(method="STARS",uid=789)
        with self.db:
            self.db.execute("UPDATE orders SET payment_state='PAID' WHERE id=?",(stars,))
        customers,states=admin.report(self.db)
        self.assertEqual(customers,1)
        self.assertEqual(states["PAID"],2)
        self.assertEqual(states["TOTAL_TOMAN"],250000)
        self.assertEqual(states["DELIVERED_TOMAN"],125000)
        self.assertEqual(states["HOLD_TOMAN"],125000)
        self.assertEqual(states["RECEIPTS_PENDING"],1)
        self.assertEqual(states["PENDING_PAYMENT"],3)
        self.assertEqual(states["PREVIEW"],1)

    def test_snapshot_price_survives_reprice(self):
        self.order(decision="approve")
        admin.reprice(self.db,product_id=self.pid,price_toman=200000)
        self.assertEqual(admin.report(self.db)[1]["TOTAL_TOMAN"],125000)

    def test_paid_flag_without_approved_receipt_does_not_count(self):
        oid=self.order()
        with self.db:
            self.db.execute("UPDATE orders SET payment_state='PAID' WHERE id=?",(oid,))
        self.assertEqual(admin.report(self.db)[1]["TOTAL_TOMAN"],0)

    def test_empty_report(self):
        customers,states=admin.report(self.db)
        self.assertEqual(customers,0)
        self.assertEqual(states["TOTAL_TOMAN"],0)
        self.assertFalse(self.db.in_transaction)


class LegacyReportFilterTests(unittest.TestCase):
    def test_actual_filter_preserves_legacy_and_excludes_retail(self):
        source=(Path(__file__).resolve().parents[1]/"bot_final_v49-2.py").read_text(encoding="utf-8")
        tree=ast.parse(source)
        helper=next(n for n in tree.body if isinstance(n,ast.FunctionDef)
            and n.name=="_legacy_sales_account_filter")
        scope={}
        exec(compile(ast.Module(body=[helper],type_ignores=[]),"<report-filter>","exec"),scope)
        for tables in ((),("retail_master_ownership",),("retail_ssh_ownership",),
                       ("retail_master_ownership","retail_ssh_ownership")):
            with self.subTest(tables=tables):
                db=sqlite3.connect(":memory:")
                try:
                    db.execute("CREATE TABLE ssh_accounts(username TEXT PRIMARY KEY,agent_id INTEGER)")
                    db.executemany("INSERT INTO ssh_accounts VALUES (?,?)",
                        [("direct",0),("agent",99),("retail_v2",0),("retail_ssh",0)])
                    excluded=set()
                    for table,username in (("retail_master_ownership","retail_v2"),
                                           ("retail_ssh_ownership","retail_ssh")):
                        if table in tables:
                            db.execute(f"CREATE TABLE {table}(username TEXT)")
                            db.execute(f"INSERT INTO {table} VALUES (?)",(username,))
                            excluded.add(username)
                    suffix=scope["_legacy_sales_account_filter"](db)
                    if not tables:
                        self.assertEqual(suffix,"")
                    direct={r[0] for r in db.execute("SELECT username FROM ssh_accounts WHERE agent_id=0"+suffix)}
                    self.assertEqual(direct,{"direct","retail_v2","retail_ssh"}-excluded)
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM ssh_accounts WHERE agent_id=99"+suffix).fetchone()[0],1)
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM ssh_accounts").fetchone()[0],4)
                finally:
                    db.close()
