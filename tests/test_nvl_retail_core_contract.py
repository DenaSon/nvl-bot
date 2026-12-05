"""R01-A contract/journal tests: no bot imports, network, or live DB."""
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid

import nvl_retail_core_contract as core


def request(**changes):
    values = dict(operation_id=str(uuid.uuid4()), order_id=str(uuid.uuid4()),
                  customer_id=7, product_version_id=3, service_type="ssh",
                  action="create", duration_days=30, users_limit=1)
    values.update(changes)
    return core.OperationRequest(**values)


class RequestTests(unittest.TestCase):
    def test_supported_creates(self):
        ssh = request()
        timed = request(service_type="v2ray", users_limit=2)
        volume = request(service_type="v2ray_vol", duration_days=0,
                         users_limit=None, quota_bytes=10 * 1024**3)
        self.assertEqual(timed.service_type, "v2ray")
        self.assertEqual(volume.quota_bytes, 10 * 1024**3)
        self.assertEqual(ssh.fingerprint(), replace(ssh).fingerprint())
        self.assertNotEqual(ssh.fingerprint(), replace(ssh, duration_days=31).fingerprint())

    def test_invalid_create_parameters(self):
        for changes in (
            dict(customer_id=True), dict(product_version_id=0),
            dict(operation_id="x"), dict(order_id=""),
            dict(duration_days=0), dict(users_limit=-1), dict(users_limit=1.5),
            dict(quota_bytes=1), dict(service_ref="core:a"),
            dict(service_type="other"), dict(action="delete"),
            dict(service_type="v2ray_vol", quota_bytes=1),
            dict(service_type="v2ray_vol", users_limit=None, quota_bytes=0),
            dict(service_type="v2ray_vol", users_limit=None, quota_bytes=2**63),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                request(**changes)

    def test_absolute_change_targets(self):
        base = dict(action="renew", duration_days=None, users_limit=None,
                    service_ref="core:abc", value_kind="expiry_epoch",
                    expected_value=100, target_value=200)
        self.assertEqual(request(**base).target_value, 200)
        self.assertEqual(request(**{**base, "value_kind": "hold_days"}).value_kind, "hold_days")
        self.assertEqual(request(**{**base, "service_type": "v2ray"}).action, "renew")
        volume = {**base, "action": "add_volume", "service_type": "v2ray_vol",
                  "value_kind": "quota_bytes"}
        self.assertEqual(request(**volume).action, "add_volume")
        for changes in (
            {**base, "target_value": 100},
            {**base, "service_ref": "https://secret.example/path"},
            {**base, "service_type": "v2ray_vol"},
            {**base, "service_type": "v2ray", "value_kind": "hold_days"},
            {**volume, "service_type": "ssh"},
            {**volume, "value_kind": "expiry_epoch"},
            {**volume, "duration_days": 30},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                request(**changes)


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name) / "core.sqlite3")
        self.conn = sqlite3.connect(self.path)
        self.addCleanup(self.conn.close)
        core.install_schema(self.conn)
        core.install_schema(self.conn)
        self.conn.commit()
        self.req = request()

    def tx(self, fn, *args, conn=None):
        db = self.conn if conn is None else conn
        with db:
            db.execute("BEGIN IMMEDIATE")
            return fn(db, *args)

    def register(self):
        return self.tx(core.register, self.req)

    def test_register_replay_and_conflict(self):
        first = self.register()
        self.assertEqual(first.state, "PENDING")
        self.assertEqual(first, self.register())
        for conflict in (
            replace(self.req, duration_days=60),
            replace(self.req, customer_id=8),
            replace(self.req, operation_id=str(uuid.uuid4())),
        ):
            with self.subTest(conflict=conflict), self.assertRaises(core.OperationConflict):
                self.tx(core.register, conflict)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM retail_core_operations").fetchone()[0], 1)

    def test_scope_and_claim_across_connections(self):
        self.register()
        op, owner = self.req.operation_id, self.req.customer_id
        self.assertIsNone(core.get_operation(self.conn, op, owner + 1))
        self.assertFalse(self.tx(core.claim, op, owner + 1))
        self.assertTrue(self.tx(core.claim, op, owner))
        with sqlite3.connect(self.path) as second:
            try:
                self.assertFalse(self.tx(core.claim, op, owner, conn=second))
                self.assertEqual(core.get_operation(second, op, owner).state, "RUNNING")
            finally:
                second.close()

    def test_verified_success_replay_and_wrong_owner(self):
        self.register()
        op, owner = self.req.operation_id, self.req.customer_id
        with self.assertRaises(core.OperationConflict):
            self.tx(core.mark_succeeded, op, owner, "core:service")
        self.assertTrue(self.tx(core.claim, op, owner))
        with self.assertRaises(core.OperationConflict):
            self.tx(core.mark_succeeded, op, owner + 1, "core:service")
        with self.assertRaises(ValueError):
            self.tx(core.mark_succeeded, op, owner, "https://secret.example/sub")
        done = self.tx(core.mark_succeeded, op, owner, "core:service")
        self.assertEqual(done.state, "SUCCEEDED")
        self.assertEqual(done, self.tx(core.mark_succeeded, op, owner, "core:service"))
        self.assertFalse(self.tx(core.claim, op, owner))
        with self.assertRaises(core.OperationConflict):
            self.tx(core.mark_succeeded, op, owner, "core:other")

    def test_change_cannot_finish_on_another_service(self):
        self.req = request(action="renew", duration_days=None, users_limit=None,
                           service_ref="core:original", value_kind="expiry_epoch",
                           expected_value=100, target_value=200)
        self.register()
        op, owner = self.req.operation_id, self.req.customer_id
        self.tx(core.claim, op, owner)
        with self.assertRaises(core.OperationConflict):
            self.tx(core.mark_succeeded, op, owner, "core:other")
        self.assertEqual(self.tx(core.mark_succeeded, op, owner, "core:original").service_ref,
                         "core:original")

    def test_crash_and_hold_survive_reopen(self):
        self.register()
        op, owner = self.req.operation_id, self.req.customer_id
        self.tx(core.claim, op, owner)
        second = sqlite3.connect(self.path)
        try:
            self.assertFalse(self.tx(core.claim, op, owner, conn=second))
            hold = self.tx(core.mark_uncertain, op, owner, "WORKER_INTERRUPTED", conn=second)
            self.assertEqual(hold.state, "HOLD_RECONCILE")
            self.assertEqual(hold, self.tx(core.mark_uncertain, op, owner, "WORKER_INTERRUPTED", conn=second))
            self.assertFalse(self.tx(core.claim, op, owner, conn=second))
            with self.assertRaises(core.OperationConflict):
                self.tx(core.mark_succeeded, op, owner, "core:maybe", conn=second)
        finally:
            second.close()
        self.assertEqual(core.get_operation(self.conn, op, owner).reason_code, "WORKER_INTERRUPTED")

    def test_caller_transaction_and_rollback(self):
        with self.assertRaises(RuntimeError):
            core.register(self.conn, self.req)
        with self.assertRaises(RuntimeError):
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                core.register(self.conn, self.req)
                raise RuntimeError("simulate rollback")
        self.assertIsNone(core.get_operation(self.conn, self.req.operation_id, self.req.customer_id))
        self.register()
        with self.assertRaises(RuntimeError):
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                self.assertTrue(core.claim(self.conn, self.req.operation_id, self.req.customer_id))
                raise RuntimeError("simulate rollback")
        self.assertEqual(core.get_operation(self.conn, self.req.operation_id, self.req.customer_id).state, "PENDING")


if __name__ == "__main__":
    unittest.main()
