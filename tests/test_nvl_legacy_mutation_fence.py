import asyncio
import contextlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import nvl_shared_account_fence as fence
import nvl_legacy_mutation_fence as legacy


class LegacyMutationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "master.db"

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
            for table in ("retail_master_ownership", "retail_ssh_ownership"):
                conn.execute(f"CREATE TABLE {table}(username TEXT)")

    def count(self):
        with self.connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0]

    async def test_old_schema_keeps_original_behavior(self):
        with legacy.mutation(self.connect, "test") as guard:
            self.assertTrue(guard.allowed)
            self.assertFalse(guard.fenced)
            guard.mark_dispatched()
            service = AsyncMock()
            self.assertTrue(await guard.verify_user(service, "test", expire=1))
            service.get_user.assert_not_awaited()

    def test_partial_schema_fails_closed(self):
        with self.connect() as conn:
            fence.install_schema(conn)
        with legacy.mutation(self.connect, "test") as guard:
            self.assertFalse(guard.allowed)
        self.assertEqual(self.count(), 0)

    def test_ownership_of_either_protocol_blocks_case_variants(self):
        self.install()
        for table in ("retail_master_ownership", "retail_ssh_ownership"):
            with self.connect() as conn:
                conn.execute(f"INSERT INTO {table} VALUES ('Test')")
            with legacy.mutation(self.connect, "TEST") as guard:
                self.assertFalse(guard.allowed)
            with self.connect() as conn:
                conn.execute(f"DELETE FROM {table}")
        self.assertEqual(self.count(), 0)

    def test_existing_retail_lease_blocks_legacy(self):
        self.install()
        with self.connect() as conn:
            lease = fence.acquire(conn, "test", actor="retail", operation_id="order1")
        with legacy.mutation(self.connect, "TEST") as guard:
            self.assertFalse(guard.allowed)
        with self.connect() as conn:
            self.assertTrue(fence.assert_held(conn, lease))

    def test_validation_exit_releases_without_dispatch(self):
        self.install()
        with legacy.mutation(self.connect, "test") as guard:
            self.assertTrue(guard.allowed)
            self.assertEqual(self.count(), 1)
        self.assertEqual(self.count(), 0)

    async def test_verified_write_releases_after_readback(self):
        self.install()
        service = AsyncMock()
        service.get_user.return_value = (True, {"username":"test","data_limit":10})
        with legacy.mutation(self.connect, "test") as guard:
            guard.mark_dispatched()
            self.assertTrue(await guard.verify_user(service,"test",data_limit=10))
            self.assertEqual(self.count(), 1)
        self.assertEqual(self.count(), 0)

    async def test_uncertain_write_and_wrong_identity_retain_lease(self):
        self.install()
        for username, response in (
                ("one",(False, {})),
                ("two",(True, {"username":"wrong","expire":10})),
                ("three",(True, {"username":"three","expire":11}))):
            service = AsyncMock()
            service.get_user.return_value = response
            with legacy.mutation(self.connect, username) as guard:
                guard.mark_dispatched()
                self.assertFalse(await guard.verify_user(service,username,expire=10))
            with legacy.mutation(self.connect, username) as guard:
                self.assertFalse(guard.allowed)
        self.assertEqual(self.count(), 3)

    async def test_cancelled_remote_dispatch_keeps_lease_and_blocks_race(self):
        self.install()
        entered = asyncio.Event()
        async def task_body():
            with legacy.mutation(self.connect, "test") as guard:
                guard.mark_dispatched()
                entered.set()
                await asyncio.Event().wait()
        task = asyncio.create_task(task_body())
        await asyncio.wait_for(entered.wait(), 1)
        with self.connect() as conn:
            with self.assertRaises(fence.FenceConflict):
                fence.acquire(conn, "TEST", actor="retail", operation_id="order1")
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.count(), 1)

    def test_delete_keeps_lease_without_absence_evidence(self):
        self.install()
        with legacy.mutation(self.connect, "test") as guard:
            guard.mark_dispatched()
        self.assertEqual(self.count(), 1)


if __name__ == "__main__":
    unittest.main()
