import sqlite3
import time
import unittest
import uuid

import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_redelivery as resend


class RedeliveryTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        store.initialize(self.db)
        self.pid=store.publish_product(self.db,title="test",service_type="ssh",
            duration_days=30,users_limit=1,price_toman=125000)

    def order(self,uid=123,approved=True,delivered=True):
        oid=str(uuid.uuid4())
        store.create_order(self.db,telegram_user_id=uid,product_id=self.pid,
            order_id=oid,checkout_mode="LIVE",payment_method="RECEIPT")
        if approved:
            rid=receipts.submit(self.db,telegram_user_id=uid,order_id=oid,
                file_unique_id=oid,photo=b"\xff\xd8"+oid.encode()+b"\xff\xd9")
            receipts.review(self.db,receipt_id=rid,reviewer_id=7,approve=True)
        if delivered:
            with self.db:
                self.db.execute("UPDATE orders SET fulfillment_state='DELIVERED',service_ref=? WHERE id=?",
                                ("retail:"+oid,oid))
        return oid

    def request(self,oid,uid=123):
        return resend.request(self.db,telegram_user_id=uid,order_id=oid)

    def test_owner_approval_and_delivery_required(self):
        oid=self.order()
        self.assertEqual(self.request(oid,456),"UNAVAILABLE")
        self.assertEqual(self.request(self.order(approved=False)),"UNAVAILABLE")
        self.assertEqual(self.request(self.order(delivered=False)),"UNAVAILABLE")
        self.assertEqual(self.request(oid),"QUEUED")
        self.assertEqual(self.request(oid),"PENDING")
        self.assertEqual(resend.pending(self.db,telegram_user_id=456),[])

    def test_claim_and_completion_token(self):
        oid=self.order()
        self.request(oid)
        self.assertIsNone(resend.claim(self.db,telegram_user_id=456,order_id=oid))
        token=resend.claim(self.db,telegram_user_id=123,order_id=oid)
        self.assertTrue(token)
        self.assertIsNone(resend.claim(self.db,telegram_user_id=123,order_id=oid))
        self.assertFalse(resend.finish(self.db,order_id=oid,token="wrong",sent=True))
        self.assertTrue(resend.finish(self.db,order_id=oid,token=token,sent=True))
        self.assertEqual(self.request(oid),"COOLDOWN")
        with self.db:
            self.db.execute("UPDATE retail_redelivery SET requested_at=?",(int(time.time())-61,))
        self.assertEqual(self.request(oid),"QUEUED")

    def test_expired_request_and_failed_send_can_be_requested_again(self):
        oid=self.order()
        self.request(oid)
        with self.db:
            self.db.execute("UPDATE retail_redelivery SET requested_at=?",(int(time.time())-601,))
        self.assertEqual(resend.pending(self.db,telegram_user_id=123),[])
        self.assertEqual(self.request(oid),"QUEUED")
        token=resend.claim(self.db,telegram_user_id=123,order_id=oid)
        self.assertTrue(resend.finish(self.db,order_id=oid,token=token,sent=False))
        self.assertEqual(self.db.execute("SELECT state FROM retail_redelivery").fetchone()[0],"FAILED")

    def test_upgrade_v5_preserves_existing_orders(self):
        oid=self.order()
        with self.db:
            self.db.execute("DROP INDEX retail_change_source")
            self.db.execute("ALTER TABLE orders DROP COLUMN change_option_id")
            self.db.execute("ALTER TABLE orders DROP COLUMN source_order_id")
            self.db.execute("ALTER TABLE orders DROP COLUMN action")
            self.db.execute("DROP TABLE retail_change_options")
            self.db.execute("DROP TABLE retail_redelivery")
            self.db.execute("DROP TABLE retail_service_status")
            self.db.execute("DROP TABLE retail_lifecycle_notices")
            self.db.execute("DROP TABLE retail_support_settings")
            self.db.execute("PRAGMA user_version=5")
        store.initialize(self.db)
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0],store.SCHEMA_VERSION)
        self.assertEqual(self.request(oid),"QUEUED")


    def test_typed_requests_keep_owner_and_claim_binding(self):
        oid=self.order()
        self.assertEqual(resend.request(self.db,telegram_user_id=456,order_id=oid,kind="QR"),"UNAVAILABLE")
        self.assertEqual(resend.request(self.db,telegram_user_id=123,order_id=oid,kind="QR"),"QUEUED")
        self.assertEqual(resend.pending(self.db)[0]["request_kind"],"QR")
        self.assertEqual(resend.request(self.db,telegram_user_id=123,order_id=oid,kind="LINK"),"PENDING")
        self.assertIsNone(resend.claim(self.db,telegram_user_id=123,order_id=oid,kind="LINK"))
        token=resend.claim(self.db,telegram_user_id=123,order_id=oid,kind="QR")
        self.assertTrue(token)
        self.assertTrue(resend.finish(self.db,order_id=oid,token=token,sent=True))
        with self.db:
            self.db.execute("UPDATE retail_redelivery SET requested_at=?",(int(time.time())-61,))
        self.assertEqual(resend.request(self.db,telegram_user_id=123,order_id=oid,kind="LINK"),"QUEUED")
        self.assertEqual(resend.pending(self.db)[0]["request_kind"],"LINK")

    def test_v7_works_without_actions_and_explicit_upgrade_preserves_request(self):
        oid=self.order()
        with self.db:
            self.db.execute("ALTER TABLE retail_redelivery DROP COLUMN request_kind")
            self.db.execute("DROP TABLE retail_service_status")
            self.db.execute("DROP TABLE retail_lifecycle_notices")
            self.db.execute("DROP TABLE retail_support_settings")
            self.db.execute("PRAGMA user_version=7")
        self.assertFalse(store.connection_actions_supported(self.db))
        self.assertEqual(resend.request(self.db,telegram_user_id=123,order_id=oid,kind="QR"),"UNAVAILABLE")
        self.assertEqual(self.request(oid),"QUEUED")
        self.assertEqual(resend.pending(self.db)[0]["request_kind"],"DETAILS")
        store.initialize(self.db)
        self.assertTrue(store.connection_actions_supported(self.db))
        self.assertEqual(resend.pending(self.db)[0]["request_kind"],"DETAILS")
        self.assertTrue(resend.claim(self.db,telegram_user_id=123,order_id=oid))
