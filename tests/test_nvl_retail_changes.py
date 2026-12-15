import sqlite3
import unittest
import uuid

import nvl_retail_admin as admin
import nvl_retail_changes as changes
import nvl_retail_core_contract as core
import nvl_retail_fulfillment as fulfillment
import nvl_retail_receipts as receipts
import nvl_retail_store as store
import nvl_retail_bot as bot


class ChangeOrderTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        store.initialize(self.db)

    def source(self,kind="ssh",uid=123,delivered=True):
        pid=store.publish_product(self.db,title="اشتراک",service_type=kind,
            duration_days=0 if kind=="v2ray_vol" else 30,
            quota_bytes=10*1024**3 if kind=="v2ray_vol" else None,
            users_limit=None if kind=="v2ray_vol" else 2,price_toman=125000)
        row=store.create_order(self.db,telegram_user_id=uid,product_id=pid,
            order_id=str(uuid.uuid4()),checkout_mode="LIVE",payment_method="RECEIPT")
        self.approve(row["id"],uid)
        if delivered:
            with self.db:
                self.db.execute("UPDATE orders SET fulfillment_state='DELIVERED',service_ref=? WHERE id=?",
                    ("retail:"+row["operation_id"],row["id"]))
        return row

    def approve(self,oid,uid=123):
        rid=receipts.submit(self.db,telegram_user_id=uid,order_id=oid,
            file_unique_id=oid,photo=b"\xff\xd8"+oid.encode()+b"\xff\xd9")
        self.assertTrue(receipts.review(self.db,receipt_id=rid,reviewer_id=7,approve=True))

    def option(self,kind="ssh",quantity=30,price=75000):
        return changes.publish_option(self.db,service_type=kind,
            action="add_volume" if kind=="v2ray_vol" else "renew",
            quantity=quantity,price_toman=price)

    def create(self,source,option,**kw):
        args=dict(telegram_user_id=123,source_order_id=source["id"],
            option_id=option,order_id=str(uuid.uuid4()))
        args.update(kw)
        return changes.create_change_order(self.db,**args)

    def test_all_three_types_and_price_snapshot(self):
        for kind in ("ssh","v2ray","v2ray_vol"):
            source=self.source(kind)
            opt=self.option(kind,quantity=20)
            row=self.create(source,opt)
            self.assertEqual(row["price_toman"],75000)
            self.assertEqual(row["source_order_id"],source["id"])
            self.assertEqual(row["customer_id"],source["customer_id"])
            self.assertIsNone(row["service_ref"])
            self.assertEqual(row["action"],"add_volume" if kind=="v2ray_vol" else "renew")
            self.assertEqual(row["duration_days"],0 if kind=="v2ray_vol" else 20)
            self.assertEqual(row["quota_bytes"],20*1024**3 if kind=="v2ray_vol" else None)
            changes.retire_option(self.db,option_id=opt)
            self.option(kind,quantity=20,price=90000)
            self.assertEqual(self.create(source,opt,order_id=row["id"])["price_toman"],75000)
        rows,total=bot.customer_order_list(self.db,telegram_user_id=123,delivered=True)
        self.assertEqual(total,3)
        self.assertTrue(all(r["action"]=="create" for r in rows))

    def test_owner_delivery_and_compatible_option_required(self):
        source=self.source()
        opt=self.option()
        for src,option,kwargs in (
            (source,opt,dict(telegram_user_id=456)),
            (self.source(delivered=False),opt,{}),
            (source,self.option("v2ray"),{}),
        ):
            with self.assertRaises(ValueError):
                self.create(src,option,**kwargs)
        changes.retire_option(self.db,option_id=opt)
        with self.assertRaises(ValueError):
            self.create(source,opt)

    def test_replay_conflict_and_only_one_unfinished_change(self):
        source=self.source()
        opt=self.option()
        row=self.create(source,opt)
        self.assertEqual(self.create(source,opt,order_id=row["id"])["operation_id"],row["operation_id"])
        with self.assertRaises(core.OperationConflict):
            self.create(source,opt)
        with self.assertRaises(core.OperationConflict):
            self.create(source,self.option(),order_id=row["id"])
        with self.assertRaises(core.OperationConflict):
            store.create_order(self.db,telegram_user_id=123,product_id=source["product_id"],
                order_id=row["id"],payment_method="RECEIPT")
        self.assertTrue(store.cancel_order(self.db,123,row["id"]))
        self.assertNotEqual(self.create(source,opt)["id"],row["id"])

    def test_paid_change_never_goes_to_creation_worker(self):
        for kind in ("ssh","v2ray","v2ray_vol"):
            source=self.source(kind)
            opt=self.option(kind)
            with self.assertRaises(ValueError):
                self.create(source,opt,checkout_mode="LIVE")
            row=self.create(source,opt,checkout_mode="LIVE",live_ready=True)
            self.approve(row["id"])
            types=fulfillment._SSH if kind=="ssh" else fulfillment._V2RAY
            self.assertNotIn(row["id"],fulfillment.pending(self.db,types))
            self.assertIsNone(fulfillment._claim(self.db,row["id"],types))
        _,report=admin.report(self.db)
        self.assertEqual(report["ACTION_RENEW_TOMAN"],150000)
        self.assertEqual(report["ACTION_ADD_VOLUME_TOMAN"],75000)
        self.assertEqual(report["ACTION_CREATE_TOMAN"],375000)

    def test_option_validation(self):
        for kind,action,qty in (("v2ray_vol","renew",30),("ssh","add_volume",20),
                                ("ssh","renew",0),("v2ray","renew",3651)):
            with self.assertRaises(ValueError):
                changes.publish_option(self.db,service_type=kind,action=action,
                    quantity=qty,price_toman=1000)

    def test_v6_migration_preserves_source_and_initializes_action(self):
        source=self.source()
        with self.db:
            self.db.execute("DROP INDEX retail_change_source")
            self.db.execute("ALTER TABLE orders DROP COLUMN change_option_id")
            self.db.execute("ALTER TABLE orders DROP COLUMN source_order_id")
            self.db.execute("ALTER TABLE orders DROP COLUMN action")
            self.db.execute("DROP TABLE retail_change_options")
            self.db.execute("ALTER TABLE retail_redelivery DROP COLUMN request_kind")
            self.db.execute("DROP TABLE retail_service_status")
            self.db.execute("DROP TABLE retail_lifecycle_notices")
            self.db.execute("DROP TABLE retail_support_settings")
            self.db.execute("PRAGMA user_version=6")
        store.initialize(self.db)
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0],store.SCHEMA_VERSION)
        self.assertIn("request_kind",{row[1] for row in self.db.execute("PRAGMA table_info(retail_redelivery)")})
        self.assertEqual(self.db.execute("SELECT action FROM orders WHERE id=?",(source["id"],)).fetchone()[0],"create")
        self.assertEqual(self.create(source,self.option())["action"],"renew")
