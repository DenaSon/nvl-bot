import asyncio
import contextlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

import nvl_shared_account_fence as fence
import nvl_legacy_delete_fence as legacy


class LegacyDeleteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "master.db"
        self.calls = []
        self.result = (True, "deleted", "refund")

    @contextlib.contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path)
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def install(self):
        with self.connect() as conn:
            fence.install_schema(conn)

    async def delete(self, username):
        self.calls.append(username)
        return self.result

    def count(self):
        with self.connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0]

    async def test_unmigrated_database_preserves_behavior(self):
        self.assertEqual(await legacy.guarded_delete(self.connect, "test", self.delete), self.result)
        self.assertEqual(self.calls, ["test"])

    async def test_missing_fence_with_ownership_fails_closed(self):
        with self.connect() as conn:
            conn.execute("CREATE TABLE retail_master_ownership(username TEXT)")
        result = await legacy.guarded_delete(self.connect, "test", self.delete)
        self.assertFalse(result[0])
        self.assertEqual(self.calls, [])

    async def test_retail_ownership_blocks_legacy_delete(self):
        self.install()
        with self.connect() as conn:
            conn.execute("CREATE TABLE retail_master_ownership(username TEXT)")
            conn.execute("INSERT INTO retail_master_ownership VALUES ('TEST')")
        result = await legacy.guarded_delete(self.connect, "test", self.delete)
        self.assertFalse(result[0])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.count(), 0)

    async def test_held_retail_fence_blocks_delete(self):
        self.install()
        with self.connect() as conn:
            lease = fence.acquire(conn, "TEST", actor="retail", operation_id="order1")
        result = await legacy.guarded_delete(self.connect, "test", self.delete)
        self.assertFalse(result[0])
        self.assertEqual(self.calls, [])
        with self.connect() as conn:
            self.assertTrue(fence.assert_held(conn, lease))

    async def test_acknowledged_delete_keeps_fence_until_absence_proof(self):
        self.install()
        result = await legacy.guarded_delete(self.connect, "test", self.delete)
        self.assertTrue(result[0])
        self.assertIn("refund", result[2])
        self.assertEqual(self.count(), 1)
        self.assertFalse((await legacy.guarded_delete(self.connect, "test", self.delete))[0])
        self.assertEqual(self.calls, ["test"])

    async def test_failed_delete_keeps_fence(self):
        self.install()
        self.result = (False, "unknown", "")
        result = await legacy.guarded_delete(self.connect, "test", self.delete)
        self.assertFalse(result[0])
        self.assertEqual(self.count(), 1)

    async def test_fence_is_durable_during_remote_await_and_cancellation(self):
        self.install()
        entered = asyncio.Event()
        async def pause(username):
            entered.set()
            await asyncio.Event().wait()
        task = asyncio.create_task(legacy.guarded_delete(self.connect, "test", pause))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            with self.connect() as conn:
                with self.assertRaises(fence.FenceConflict):
                    fence.acquire(conn, "test", actor="retail", operation_id="order1")
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(self.count(), 1)


if __name__ == "__main__":
    unittest.main()
