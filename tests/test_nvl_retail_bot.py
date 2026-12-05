import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import nvl_retail_store as store
import nvl_retail_bot as bot
import nvl_retail_receipts as receipts


class RetailBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "retail.db")
        conn = sqlite3.connect(self.path)
        try:
            store.initialize(conn)
            self.pid = store.publish_product(conn, title="پلن تست", service_type="v2ray",
                duration_days=30, users_limit=2, price_stars=100, price_toman=125000)
        finally:
            conn.close()
        self.ui = bot.RetailUI(self.path, preview_orders=True)

    def update(self, data, user=123, chat_type="private", message_id=1):
        q = SimpleNamespace(data=data, message=SimpleNamespace(message_id=message_id),
            answer=AsyncMock(), edit_message_text=AsyncMock())
        return SimpleNamespace(callback_query=q,
            effective_user=SimpleNamespace(id=user),
            effective_chat=SimpleNamespace(id=user, type=chat_type))

    def orders(self, user=123):
        return bot.db_call(self.path, store.customer_orders, telegram_user_id=user)

    async def test_catalog_and_plan_preview(self):
        update = self.update("retail:catalog")
        await self.ui.callback(update, None)
        self.assertIn("پلن‌های", update.callback_query.edit_message_text.call_args.args[0])
        update = self.update(f"retail:plan:{self.pid}")
        await self.ui.callback(update, None)
        self.assertIn("پرداخت فعال نیست", update.callback_query.edit_message_text.call_args.args[0])
        self.assertEqual(self.orders(), [])

    async def test_default_cannot_create_orders(self):
        ui = bot.RetailUI(self.path)
        await ui.callback(self.update(f"retail:confirm:{self.pid}"), None)
        self.assertEqual(self.orders(), [])

    async def test_preview_confirmation_idempotent(self):
        data = f"retail:confirm:{self.pid}"
        for _ in range(2):
            await self.ui.callback(self.update(data), None)
        self.assertEqual(len(self.orders()), 1)
        self.assertEqual(self.orders()[0]["state"], "PENDING_PAYMENT")

    async def test_private_chat_and_owner_only(self):
        data = f"retail:confirm:{self.pid}"
        await self.ui.callback(self.update(data, chat_type="group"), None)
        self.assertEqual(self.orders(), [])
        await self.ui.callback(self.update(data), None)
        oid = self.orders()[0]["id"]
        await self.ui.callback(self.update(f"retail:cancel:{oid}", user=456), None)
        self.assertEqual(self.orders()[0]["state"], "PENDING_PAYMENT")
        self.assertEqual(self.orders(456), [])
        await self.ui.callback(self.update(f"retail:cancel:{oid}"), None)
        self.assertEqual(self.orders()[0]["state"], "CANCELED")

    async def test_retired_plan_cannot_be_confirmed(self):
        bot.db_call(self.path, store.retire_product, product_id=self.pid)
        await self.ui.callback(self.update(f"retail:confirm:{self.pid}"), None)
        self.assertEqual(self.orders(), [])

    async def test_receipt_checkout_and_photo_submission(self):
        bot.db_call(self.path,receipts.set_card,card_number="1234567890123456",card_holder="test")
        ui=bot.RetailUI(self.path,receipt_checkout=True)
        ctx=SimpleNamespace(user_data={})
        update=self.update(f"retail:confirm:{self.pid}")
        await ui.callback(update,ctx)
        self.assertIn("125,000 تومان",update.callback_query.edit_message_text.call_args.args[0])
        self.assertNotIn("ستاره",update.callback_query.edit_message_text.call_args.args[0])
        self.assertEqual(self.orders()[0]["payment_method"],"RECEIPT")
        remote=SimpleNamespace(file_size=8,download_as_bytearray=AsyncMock(return_value=bytearray(b"\xff\xd8test\xff\xd9")))
        photo=SimpleNamespace(file_size=8,file_unique_id="photo1",get_file=AsyncMock(return_value=remote))
        update.effective_message=SimpleNamespace(photo=[photo],reply_text=AsyncMock())
        await ui.photo(update,ctx)
        self.assertIn("در انتظار بررسی",update.effective_message.reply_text.call_args.args[0])
        self.assertEqual(len(bot.db_call(self.path,receipts.pending)),1)
        self.assertEqual(self.orders()[0]["payment_state"],"UNPAID")

    async def test_receipt_checkout_requires_card(self):
        ui=bot.RetailUI(self.path,receipt_checkout=True)
        await ui.callback(self.update(f"retail:confirm:{self.pid}"),SimpleNamespace(user_data={}))
        self.assertEqual(self.orders(),[])

    def test_refuses_missing_and_legacy_databases(self):
        with self.assertRaises(sqlite3.OperationalError):
            with bot.connect(self.path + ".missing"):
                pass
        self.assertFalse(Path(self.path + ".missing").exists())
        legacy = self.path + ".legacy"
        conn = sqlite3.connect(legacy)
        conn.execute("CREATE TABLE ssh_accounts(username TEXT)")
        conn.close()
        with self.assertRaises(RuntimeError):
            with bot.connect(legacy):
                pass

    def test_distinct_messages_users_and_products_have_distinct_order_ids(self):
        original = bot.preview_order_id(123,1,1)
        self.assertNotEqual(original,bot.preview_order_id(124,1,1))
        self.assertNotEqual(original,bot.preview_order_id(123,2,1))
        self.assertNotEqual(original,bot.preview_order_id(123,1,2))


if __name__ == "__main__":
    unittest.main()
