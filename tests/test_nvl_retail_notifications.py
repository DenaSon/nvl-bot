import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import nvl_retail_bot as bot
import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_notifications as notices


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path=str(Path(directory.name)/"retail.db")
        self.master=str(Path(directory.name)/"master.db")
        with sqlite3.connect(self.master) as conn:
            conn.execute("CREATE TABLE bot_access(telegram_id INTEGER,role TEXT,active INTEGER)")
            conn.executemany("INSERT INTO bot_access VALUES(?,?,?)",
                [(7,"super_admin",1),(8,"super_admin",1),(9,"admin",1),(10,"super_admin",0)])
        with sqlite3.connect(self.path) as conn:
            store.initialize(conn)
        self.bot=AsyncMock()
        self.pid=bot.db_call(self.path,store.publish_product,title="test",service_type="ssh",
            duration_days=30,users_limit=1,price_toman=125000)

    def receipt(self,uid=123):
        oid=str(uuid.uuid4())
        bot.db_call(self.path,store.create_order,telegram_user_id=uid,product_id=self.pid,
                    order_id=oid,checkout_mode="LIVE",payment_method="RECEIPT")
        return bot.db_call(self.path,receipts.submit,telegram_user_id=uid,order_id=oid,
            file_unique_id=oid,photo=b"\xff\xd8"+oid.encode()+b"\xff\xd9")

    def review(self,rid,approved=True):
        return bot.db_call(self.path,receipts.review,receipt_id=rid,reviewer_id=7,
                           approve=approved,reason=None if approved else "unverified")

    async def test_admin_only_and_no_duplicate(self):
        rid=self.receipt()
        await notices.admin_tick(self.bot,self.path,self.master)
        self.assertEqual({c.kwargs["chat_id"] for c in self.bot.send_message.await_args_list},{7,8})
        self.assertEqual(self.bot.send_message.await_count,2)
        for call in self.bot.send_message.await_args_list:
            self.assertEqual(call.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
                             f"nvlretailadmin:receipt:{rid}")
        await notices.admin_tick(self.bot,self.path,self.master)
        self.assertEqual(self.bot.send_message.await_count,2)

    async def test_failed_admin_send_retries_only_failed_recipient(self):
        self.receipt()
        async def send(**kwargs):
            if kwargs["chat_id"]==7:
                raise TimeoutError()
        self.bot.send_message.side_effect=send
        await notices.admin_tick(self.bot,self.path,self.master)
        self.bot.send_message.reset_mock(side_effect=True)
        await notices.admin_tick(self.bot,self.path,self.master)
        self.bot.send_message.assert_not_awaited()
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE receipt_admin_notices SET attempted_at='2000-01-01' WHERE admin_id=7")
        await notices.admin_tick(self.bot,self.path,self.master)
        self.assertEqual(self.bot.send_message.await_count,1)
        self.assertEqual(self.bot.send_message.await_args.kwargs["chat_id"],7)

    async def test_revoked_admin_never_receives_notice(self):
        self.receipt()
        with sqlite3.connect(self.master) as conn:
            conn.execute("UPDATE bot_access SET active=0 WHERE telegram_id=7")
        await notices.admin_tick(self.bot,self.path,self.master)
        self.assertEqual(self.bot.send_message.await_count,1)
        self.assertEqual(self.bot.send_message.await_args.kwargs["chat_id"],8)

    async def test_customer_decisions_only_to_owner(self):
        a,b=self.receipt(123),self.receipt(456)
        await notices.customer_tick(self.bot,self.path)
        self.bot.send_message.assert_not_awaited()
        self.review(a)
        self.review(b,False)
        await notices.customer_tick(self.bot,self.path)
        messages={c.kwargs["chat_id"]:c.kwargs["text"] for c in self.bot.send_message.await_args_list}
        self.assertEqual(set(messages),{123,456})
        self.assertIn("پرداخت تأیید شد",messages[123])
        self.assertIn("رسید تأیید نشد",messages[456])
        await notices.customer_tick(self.bot,self.path)
        self.assertEqual(self.bot.send_message.await_count,2)

    async def test_customer_send_retry_survives_restart(self):
        rid=self.receipt()
        self.review(rid)
        self.bot.send_message.side_effect=TimeoutError()
        await notices.customer_tick(self.bot,self.path)
        with sqlite3.connect(self.path) as conn:
            self.assertIsNone(conn.execute("SELECT customer_notified_at FROM bank_receipts WHERE id=?",(rid,)).fetchone()[0])
            conn.execute("UPDATE bank_receipts SET customer_attempt_at='2000-01-01' WHERE id=?",(rid,))
        fresh=AsyncMock()
        await notices.customer_tick(fresh,self.path)
        fresh.send_message.assert_awaited_once()
        with sqlite3.connect(self.path) as conn:
            self.assertIsNotNone(conn.execute("SELECT customer_notified_at FROM bank_receipts WHERE id=?",(rid,)).fetchone()[0])

    async def test_reviewed_receipt_does_not_alert_admin(self):
        self.review(self.receipt())
        await notices.admin_tick(self.bot,self.path,self.master)
        self.bot.send_message.assert_not_awaited()

    def test_explicit_v4_upgrade_preserves_receipt_and_payment(self):
        rid=self.receipt()
        self.review(rid)
        with sqlite3.connect(self.path) as conn:
            conn.execute("DROP INDEX retail_change_source")
            conn.execute("ALTER TABLE orders DROP COLUMN change_option_id")
            conn.execute("ALTER TABLE orders DROP COLUMN source_order_id")
            conn.execute("ALTER TABLE orders DROP COLUMN action")
            conn.execute("DROP TABLE retail_lifecycle_notices")
            conn.execute("DROP TABLE retail_support_settings")
            conn.execute("DROP TABLE retail_change_options")
            conn.execute("DROP TABLE retail_redelivery")
            conn.execute("DROP TABLE receipt_admin_notices")
            conn.execute("ALTER TABLE bank_receipts DROP COLUMN customer_notified_at")
            conn.execute("ALTER TABLE bank_receipts DROP COLUMN customer_attempt_at")
            conn.execute("PRAGMA user_version=4")
        with sqlite3.connect(self.path) as conn:
            store.initialize(conn)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0],store.SCHEMA_VERSION)
            self.assertEqual(conn.execute("SELECT state FROM bank_receipts WHERE id=?",(rid,)).fetchone()[0],"APPROVED")
            self.assertEqual(conn.execute("SELECT payment_state FROM orders").fetchone()[0],"PAID")
            store.initialize(conn)
