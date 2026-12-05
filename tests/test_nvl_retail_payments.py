import sqlite3
import unittest
import uuid

import nvl_retail_store as store
import nvl_retail_payments as pay
import nvl_retail_core_contract as core


class PaymentsTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        store.initialize(self.db)
        self.product = store.publish_product(self.db,title="Test",service_type="ssh",
            duration_days=30,users_limit=1,price_stars=100)
        self.order = store.create_order(self.db,telegram_user_id=123,
            product_id=self.product,order_id=str(uuid.uuid4()),checkout_mode="LIVE")
        self.oid = self.order["id"]

    def issue(self, **kw):
        args = dict(telegram_user_id=123,order_id=self.oid,ready=True)
        args.update(kw)
        return pay.issue_invoice(self.db,**args)

    def checkout(self, **kw):
        args = dict(telegram_user_id=123,payload=self.oid,amount=100,currency="XTR",
                    checkout_id="q1",ready=True)
        args.update(kw)
        return pay.approve_checkout(self.db,**args)

    def receipt(self, **kw):
        args = dict(telegram_user_id=123,payload=self.oid,amount=100,currency="XTR",
                    charge_id="charge1")
        args.update(kw)
        return pay.record_receipt(self.db,**args)

    def state(self):
        return self.db.execute("SELECT payment_state FROM orders WHERE id=?",
            (self.oid,)).fetchone()[0]

    def test_valid_payment_and_duplicate_receipt(self):
        self.assertEqual(self.issue()["amount"],100)
        self.assertTrue(self.checkout())
        self.assertTrue(self.checkout())
        self.assertEqual(self.receipt(),("ACCEPTED","MATCHED"))
        self.assertEqual(self.receipt(),("ACCEPTED","MATCHED"))
        self.assertEqual(self.state(),"PAID")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM payments").fetchone()[0],1)
        self.assertFalse(store.cancel_order(self.db,123,self.oid))

    def test_preview_orders_never_payable(self):
        order=store.create_order(self.db,telegram_user_id=123,product_id=self.product,
            order_id=str(uuid.uuid4()))
        with self.assertRaises(ValueError):
            self.issue(order_id=order["id"])
        self.assertFalse(self.checkout(payload=order["id"]))
        self.assertEqual(self.receipt(payload=order["id"])[0],"HOLD")

    def test_readiness_and_binding(self):
        with self.assertRaises(ValueError):
            self.issue(ready=False)
        with self.assertRaises(ValueError):
            self.issue(telegram_user_id=999)
        self.issue()
        for kw in (dict(ready=False),dict(amount=101),dict(currency="USD"),
                   dict(telegram_user_id=999)):
            self.assertFalse(self.checkout(**kw))
        self.assertTrue(self.checkout())

    def test_second_checkout_and_extra_charge(self):
        self.issue()
        self.assertTrue(self.checkout())
        self.assertFalse(self.checkout(checkout_id="q2"))
        self.receipt()
        self.assertEqual(self.receipt(charge_id="charge2"),("HOLD","EXTRA_CHARGE"))
        self.assertEqual(self.state(),"PAID")

    def test_cancel_before_approval_and_hold_late_receipt(self):
        self.issue()
        self.assertTrue(store.cancel_order(self.db,123,self.oid))
        self.assertFalse(self.checkout())
        self.assertEqual(self.receipt()[0],"HOLD")
        self.assertEqual(self.state(),"UNPAID")

    def test_cannot_cancel_approved_checkout(self):
        self.issue()
        self.assertTrue(self.checkout())
        self.assertFalse(store.cancel_order(self.db,123,self.oid))

    def test_unknown_wrong_amount_and_conflicting_replay(self):
        self.issue()
        self.checkout()
        self.assertEqual(self.receipt(amount=99),("HOLD","BINDING_MISMATCH"))
        with self.assertRaises(core.OperationConflict):
            self.receipt(amount=100)
        self.assertEqual(self.receipt(payload=str(uuid.uuid4()),charge_id="other"),
                         ("HOLD","UNKNOWN_ORDER"))
        self.assertEqual(self.state(),"UNPAID")

    def test_retired_product_blocks_new_approval_not_approved_receipt(self):
        self.issue()
        self.checkout()
        store.retire_product(self.db,self.product)
        self.assertFalse(self.checkout(checkout_id="new"))
        self.assertEqual(self.receipt()[0],"ACCEPTED")

    def test_explicit_migration_preserves_preview_order(self):
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE customers(id INTEGER PRIMARY KEY);
            CREATE TABLE products(id INTEGER PRIMARY KEY);
            CREATE TABLE orders(id TEXT PRIMARY KEY NOT NULL);
            INSERT INTO orders VALUES ('old-preview');
            PRAGMA application_id=1314278482;
            PRAGMA user_version=1;
        """)
        db.execute(f"PRAGMA application_id={store.APP_ID}")
        store.initialize(db)
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0],2)
        self.assertEqual(db.execute("SELECT checkout_mode,payment_state FROM orders").fetchone(),
                         ("PREVIEW","UNPAID"))
        store.initialize(db)


if __name__ == "__main__":
    unittest.main()
