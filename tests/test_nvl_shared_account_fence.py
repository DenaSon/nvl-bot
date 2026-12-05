import dataclasses
import sqlite3
import tempfile
import unittest
from pathlib import Path

import nvl_shared_account_fence as fence


class SharedFenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "master.db"
        self.a = sqlite3.connect(self.path)
        self.b = sqlite3.connect(self.path)
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)
        fence.install_schema(self.a)
        self.a.commit()

    def claim(self, conn, username="Example", actor="retail", op="op1"):
        return fence.acquire(conn, username, actor=actor, operation_id=op)

    def test_cross_connection_and_actor_exclusion(self):
        lease = self.claim(self.a)
        self.assertTrue(fence.assert_held(self.b, lease))
        with self.assertRaises(fence.FenceConflict):
            self.claim(self.b, "example", "legacy", "op2")
        with self.assertRaises(fence.FenceConflict):
            self.claim(self.b)
        self.assertTrue(fence.assert_held(self.a, lease))

    def test_different_accounts_independent(self):
        one = self.claim(self.a)
        two = self.claim(self.b, "other", "legacy", "op2")
        self.assertTrue(fence.assert_held(self.b, one))
        self.assertTrue(fence.assert_held(self.a, two))

    def test_restart_does_not_clear_fence(self):
        lease = self.claim(self.a)
        with sqlite3.connect(self.path) as restarted:
            self.assertTrue(fence.assert_held(restarted, lease))
            with self.assertRaises(fence.FenceConflict):
                self.claim(restarted, "Example", "legacy", "op2")
        restarted.close()

    def test_transactional_release_and_stale_token(self):
        lease = self.claim(self.a)
        with self.assertRaises(RuntimeError):
            fence.release_after_finalization(self.a, lease)
        self.a.execute("BEGIN IMMEDIATE")
        fence.release_after_finalization(self.a, lease)
        self.a.rollback()
        self.assertTrue(fence.assert_held(self.b, lease))
        self.a.execute("BEGIN IMMEDIATE")
        fence.release_after_finalization(self.a, lease)
        self.a.commit()
        new = self.claim(self.b, "Example", "legacy", "op2")
        self.assertFalse(fence.assert_held(self.a, lease))
        self.a.execute("BEGIN IMMEDIATE")
        with self.assertRaises(fence.FenceConflict):
            fence.release_after_finalization(self.a, lease)
        self.a.rollback()
        self.assertTrue(fence.assert_held(self.a, new))

    def test_legacy_cannot_take_retail_tombstone(self):
        self.a.execute("CREATE TABLE retail_master_ownership(username TEXT)")
        self.a.execute("INSERT INTO retail_master_ownership VALUES ('Example')")
        self.a.commit()
        with self.assertRaises(fence.FenceConflict):
            self.claim(self.b, "example", "legacy", "op2")
        self.assertTrue(fence.assert_held(self.a, self.claim(self.b)))

    def test_invalid_claim_and_forged_token(self):
        with self.assertRaises(ValueError):
            self.claim(self.a, "bad/name")
        lease = self.claim(self.a)
        self.assertFalse(fence.assert_held(self.b, dataclasses.replace(lease, token="wrong")))
        self.a.execute("BEGIN IMMEDIATE")
        with self.assertRaises(RuntimeError):
            self.claim(self.a, "other")
        self.a.rollback()

    def test_schema_absent_fails_closed(self):
        conn = sqlite3.connect(":memory:")
        try:
            with self.assertRaises(sqlite3.OperationalError):
                self.claim(conn)
            self.assertFalse(conn.in_transaction)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
