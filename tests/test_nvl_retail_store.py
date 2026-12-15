import sqlite3
import unittest
import uuid

import nvl_retail_core_contract as core
import nvl_retail_store as store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        store.initialize(self.db)

    def publish(self, **kw):
        params = dict(title="پلن نمونه", service_type="v2ray",
                      duration_days=30, users_limit=2, price_stars=100)
        params.update(kw)
        return store.publish_product(self.db, **params)

    def order(self, product, user=123, order_id=None):
        return store.create_order(self.db, telegram_user_id=user,
            product_id=product, order_id=order_id or str(uuid.uuid4()))

    def test_explicit_init_and_no_seed_prices(self):
        store.initialize(self.db)
        self.assertEqual(store.catalog(self.db), [])

    def test_support_settings_persist_and_validate(self):
        self.assertIsNone(store.support_username(self.db))
        for value in ("https://t.me/example", "foo?start=admin", "@ab", "@a/b", " @name\nother"):
            with self.assertRaises(ValueError):
                store.set_support_username(self.db, username=value)
        self.assertIsNone(store.support_username(self.db))
        self.assertEqual(store.set_support_username(self.db,username="@ExampleSupport"),"ExampleSupport")
        self.assertEqual(store.support_username(self.db),"ExampleSupport")
        self.assertEqual(store.set_support_username(self.db,username="NewSupport"),"NewSupport")
        store.initialize(self.db)
        self.assertEqual(store.support_username(self.db),"NewSupport")
        self.assertTrue(store.clear_support_username(self.db))
        self.assertIsNone(store.support_username(self.db))

    def test_support_setting_upgrades_v8_only_on_explicit_write(self):
        pid = self.publish()
        order = self.order(pid)
        self.db.execute("DROP TABLE retail_service_status")
        self.db.execute("DROP TABLE retail_lifecycle_notices")
        self.db.execute("DROP TABLE retail_support_settings")
        self.db.execute("PRAGMA user_version=8")
        self.db.commit()
        self.assertIsNone(store.support_username(self.db))
        self.assertTrue(store.connection_actions_supported(self.db))
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0],8)
        store.set_support_username(self.db,username="ExampleSupport")
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0],store.SCHEMA_VERSION)
        self.assertEqual(store.support_username(self.db),"ExampleSupport")
        self.assertEqual(len(store.catalog(self.db)),1)
        self.assertEqual(len(store.customer_orders(self.db,123)),1)

    def test_refuse_master_db_without_mutating_it(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE ssh_accounts(username TEXT)")
        db.commit()
        before = list(db.iterdump())
        with self.assertRaises(RuntimeError):
            store.initialize(db)
        self.assertEqual(list(db.iterdump()), before)
        self.assertEqual(db.execute("PRAGMA application_id").fetchone()[0], 0)

    def test_three_product_types(self):
        self.publish(service_type="ssh")
        self.publish()
        self.publish(service_type="v2ray_vol", duration_days=0,
                     users_limit=None, quota_bytes=1024**3)
        self.assertEqual([x["service_type"] for x in store.catalog(self.db)],
                         ["ssh","v2ray","v2ray_vol"])

    def test_price_snapshot_and_retire_old_version(self):
        old = self.publish()
        first = self.order(old)
        new = self.publish(price_stars=200, replaces_id=old)
        self.assertEqual([x["id"] for x in store.catalog(self.db)], [new])
        self.assertEqual(store.customer_orders(self.db,123)[0]["price_stars"],100)
        with self.assertRaises(ValueError):
            self.order(old)
        self.assertEqual(self.order(new)["price_stars"],200)
        self.assertEqual(self.order(old, order_id=first["id"]), first)

    def test_idempotent_order_and_identity_conflict(self):
        product = self.publish()
        first = self.order(product)
        self.assertEqual(self.order(product, order_id=first["id"]), first)
        with self.assertRaises(core.OperationConflict):
            self.order(product,user=456,order_id=first["id"])
        self.assertEqual(len(store.customer_orders(self.db,123)),1)
        self.assertEqual(store.customer_orders(self.db,456),[])

    def test_cancel_only_by_owner(self):
        first = self.order(self.publish())
        self.assertFalse(store.cancel_order(self.db,456,first["id"]))
        self.assertTrue(store.cancel_order(self.db,123,first["id"]))
        self.assertFalse(store.cancel_order(self.db,123,first["id"]))
        self.assertEqual(store.customer_orders(self.db,123)[0]["state"],"CANCELED")

    def test_failed_revision_does_not_disable_product(self):
        product = self.publish()
        with self.assertRaises(ValueError):
            self.publish(replaces_id=product, price_stars=-1)
        self.assertEqual(store.catalog(self.db)[0]["id"],product)

    def test_invalid_plans_rejected(self):
        with self.assertRaises(ValueError):
            self.publish(service_type="v2ray_vol", quota_bytes=0, users_limit=None)
        with self.assertRaises(ValueError):
            self.publish(price_stars=True)
        self.assertEqual(store.catalog(self.db),[])


if __name__ == "__main__":
    unittest.main()
