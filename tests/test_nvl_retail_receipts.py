import sqlite3
import unittest
import uuid
import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_payments as stars


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        store.initialize(self.db)
        self.pid=store.publish_product(self.db,title="test",service_type="ssh",
            duration_days=30,users_limit=1,price_toman=125000)
        self.oid=self.create()
    def create(self,user=123,mode="LIVE"):
        return store.create_order(self.db,telegram_user_id=user,product_id=self.pid,
            order_id=str(uuid.uuid4()),checkout_mode=mode,payment_method="RECEIPT")["id"]
    def submit(self,**changes):
        args=dict(telegram_user_id=123,order_id=self.oid,file_unique_id="photo1",photo=b"\xff\xd8test\xff\xd9")
        args.update(changes)
        return receipts.submit(self.db,**args)
    def test_receipt_approval_once(self):
        rid=self.submit()
        self.assertEqual(self.submit(),rid)
        self.assertFalse(store.cancel_order(self.db,123,self.oid))
        self.assertTrue(receipts.review(self.db,receipt_id=rid,reviewer_id=7,approve=True))
        self.assertFalse(receipts.review(self.db,receipt_id=rid,reviewer_id=8,approve=True))
        self.assertEqual(receipts.order(self.db,telegram_user_id=123,order_id=self.oid)["payment_state"],"PAID")
    def test_reject_then_resubmit(self):
        rid=self.submit()
        self.assertTrue(receipts.review(self.db,receipt_id=rid,reviewer_id=7,approve=False,reason="unverified"))
        with self.assertRaises(ValueError):
            self.submit()
        self.assertNotEqual(self.submit(file_unique_id="photo2",photo=b"\xff\xd8new\xff\xd9"),rid)
    def test_owner_preview_and_duplicate_photo(self):
        with self.assertRaises(ValueError):
            self.submit(telegram_user_id=456)
        with self.assertRaises(ValueError):
            self.submit(order_id=self.create(mode="PREVIEW"))
        self.submit()
        with self.assertRaises(ValueError):
            self.submit(order_id=self.create(),file_unique_id="other")
    def test_stars_not_available_for_receipt(self):
        with self.assertRaises(ValueError):
            stars.issue_invoice(self.db,telegram_user_id=123,order_id=self.oid,ready=True)
        self.assertFalse(stars.approve_checkout(self.db,telegram_user_id=123,payload=self.oid,
            amount=1,currency="XTR",checkout_id="q",ready=True))
        with self.assertRaises(ValueError):
            store.create_order(self.db,telegram_user_id=123,product_id=self.pid,order_id=str(uuid.uuid4()))
    def test_card_validation_and_no_default(self):
        self.assertIsNone(receipts.card(self.db))
        with self.assertRaises(ValueError):
            receipts.set_card(self.db,card_number="123",card_holder="test")
        receipts.set_card(self.db,card_number="1234567890123456",card_holder="test")
        self.assertEqual(receipts.card(self.db),("1234567890123456","test"))
    def test_immutable_toman_price(self):
        store.publish_product(self.db,title="new",service_type="ssh",duration_days=30,
            users_limit=1,price_toman=200000,replaces_id=self.pid)
        self.assertEqual(receipts.order(self.db,telegram_user_id=123,order_id=self.oid)["price_toman"],125000)
    def test_photo_size_and_format(self):
        with self.assertRaises(ValueError):
            self.submit(photo=b"not a photo")
        with self.assertRaises(ValueError):
            self.submit(photo=b"\xff\xd8"+b"x"*2097152+b"\xff\xd9")
