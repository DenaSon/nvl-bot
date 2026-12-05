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

    async def test_main_menu_is_minimal(self):
        update=self.update("retail:home")
        await self.ui.callback(update,None)
        call=update.callback_query.edit_message_text.call_args
        self.assertEqual(call.args[0],"فروشگاه NVL")
        labels=[b.text for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(labels,["خرید اشتراک","اشتراک‌های من","سفارش‌های من","راهنما"])

    async def test_catalog_pagination_and_hidden_stars_only_product(self):
        for i in range(9):
            bot.db_call(self.path,store.publish_product,title=f"SSH {i}",service_type="ssh",
                duration_days=30,users_limit=1,price_toman=100000+i)
        hidden=bot.db_call(self.path,store.publish_product,title="hidden",service_type="ssh",
            duration_days=30,users_limit=1,price_stars=100)
        seen=[]
        for data in ("retail:catalog","retail:catalog:1"):
            update=self.update(data)
            await self.ui.callback(update,None)
            keyboard=update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
            seen.extend(b.callback_data for row in keyboard.inline_keyboard for b in row
                if b.callback_data.startswith("retail:plan:"))
        self.assertEqual(len(seen),10)
        self.assertNotIn(f"retail:plan:{hidden}",seen)

    async def test_new_selection_allows_new_order_but_replay_does_not(self):
        for _ in range(2):
            update=self.update(f"retail:plan:{self.pid}")
            await self.ui.callback(update,None)
            button=update.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
            self.assertLessEqual(len(button.callback_data.encode()),64)
            for _ in range(2):
                await self.ui.callback(self.update(button.callback_data),None)
        self.assertEqual(len(self.orders()),2)

    async def test_order_detail_and_services_owner_scope(self):
        import uuid
        for uid in (123,456):
            oid=str(uuid.uuid4())
            bot.db_call(self.path,store.create_order,telegram_user_id=uid,product_id=self.pid,
                order_id=oid,checkout_mode="LIVE",payment_method="RECEIPT")
            with sqlite3.connect(self.path) as conn:
                conn.execute("UPDATE orders SET payment_state='PAID',fulfillment_state='DELIVERED',service_ref=? WHERE id=?",
                    ("retail:"+oid,oid))
        own=self.orders()[0]["id"]
        foreign=self.orders(456)[0]["id"]
        update=self.update("retail:services")
        await self.ui.callback(update,None)
        buttons=update.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn(f"retail:order:{own}",[b.callback_data for row in buttons for b in row])
        self.assertNotIn(f"retail:order:{foreign}",[b.callback_data for row in buttons for b in row])
        update=self.update(f"retail:order:{foreign}")
        await self.ui.callback(update,None)
        self.assertIn("در دسترس نیست",update.callback_query.edit_message_text.call_args.args[0])

    async def test_pending_receipt_has_no_cancel_or_pay_again_action(self):
        bot.db_call(self.path,receipts.set_card,card_number="1234567890123456",card_holder="test")
        ui=bot.RetailUI(self.path,receipt_checkout=True)
        ctx=SimpleNamespace(user_data={})
        await ui.callback(self.update(f"retail:confirm:{self.pid}"),ctx)
        oid=self.orders()[0]["id"]
        bot.db_call(self.path,receipts.submit,telegram_user_id=123,order_id=oid,
            file_unique_id="photo",photo=b"\xff\xd8test\xff\xd9")
        update=self.update(f"retail:order:{oid}")
        await ui.callback(update,ctx)
        call=update.callback_query.edit_message_text.call_args
        self.assertIn("رسید در انتظار بررسی",call.args[0])
        callbacks=[b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertNotIn(f"retail:cancel:{oid}",callbacks)
        self.assertNotIn(f"retail:receipt:{oid}",callbacks)
        self.assertNotIn("receipt_order",ctx.user_data)

    async def test_rich_plan_escapes_catalog_title(self):
        pid=bot.db_call(self.path,store.publish_product,title="<b>Test & name</b>",
            service_type="ssh",duration_days=30,users_limit=1,price_toman=100000)
        update=self.update(f"retail:plan:{pid}")
        await self.ui.callback(update,None)
        call=update.callback_query.edit_message_text.call_args
        self.assertIn("&lt;b&gt;Test &amp; name&lt;/b&gt;",call.args[0])
        self.assertEqual(call.kwargs["parse_mode"],"HTML")

    async def test_resend_button_only_for_enabled_owner_and_approved_delivery(self):
        import uuid
        oid=str(uuid.uuid4())
        bot.db_call(self.path,store.create_order,telegram_user_id=123,product_id=self.pid,
            order_id=oid,checkout_mode="LIVE",payment_method="RECEIPT")
        rid=bot.db_call(self.path,receipts.submit,telegram_user_id=123,order_id=oid,
            file_unique_id="photo",photo=b"\xff\xd8test\xff\xd9")
        bot.db_call(self.path,receipts.review,receipt_id=rid,reviewer_id=7,approve=True)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE orders SET fulfillment_state='DELIVERED',service_ref=? WHERE id=?",
                         ("retail:"+oid,oid))
        ui=bot.RetailUI(self.path,redelivery_customer_id=123)
        for instance,expected in ((self.ui,False),(ui,True)):
            update=self.update(f"retail:order:{oid}")
            await instance.callback(update,None)
            keyboard=update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
            callbacks=[b.callback_data for row in keyboard.inline_keyboard for b in row]
            self.assertEqual(f"retail:resend:{oid}" in callbacks,expected)
        await ui.callback(self.update(f"retail:resend:{oid}",user=456),None)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM retail_redelivery").fetchone()[0],0)
        update=self.update(f"retail:resend:{oid}")
        await ui.callback(update,None)
        self.assertIn("درخواست ارسال اطلاعات اتصال ثبت شد",update.callback_query.edit_message_text.call_args.args[0])
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM retail_redelivery").fetchone()[0],1)

    async def test_connection_guides_menu_and_download_links(self):
        update=self.update("retail:help")
        await self.ui.callback(update,None)
        call=update.callback_query.edit_message_text.call_args
        callbacks=[b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(callbacks,["retail:guide:npv","retail:guide:v2box",
            "retail:guide:ng","retail:guide:n","retail:home"])
        for key in ("npv","v2box","ng","n"):
            update=self.update(f"retail:guide:{key}")
            await self.ui.callback(update,None)
            call=update.callback_query.edit_message_text.call_args
            self.assertEqual(call.kwargs["parse_mode"],"HTML")
            self.assertLess(len(call.args[0]),1000)
            urls=[b.url for row in call.kwargs["reply_markup"].inline_keyboard for b in row if b.url]
            self.assertTrue(urls)
            self.assertTrue(all(url.startswith("https://") for url in urls))
            self.assertNotIn("ستاره",call.args[0])
            self.assertEqual(self.orders(),[])

    async def test_connection_guides_filtered_by_service(self):
        for kind,expected in (("ssh",["retail:guide:npv"]),
                              ("v2ray",["retail:guide:v2box","retail:guide:ng","retail:guide:n"])):
            update=self.update("retail:help:"+kind)
            await self.ui.callback(update,None)
            call=update.callback_query.edit_message_text.call_args
            callbacks=[b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
            self.assertEqual([x for x in callbacks if x.startswith("retail:guide:")],expected)

    async def test_guide_invalid_key_and_private_chat(self):
        update=self.update("retail:guide:unknown")
        await self.ui.callback(update,None)
        self.assertIn("درخواست معتبر نیست",update.callback_query.edit_message_text.call_args.args[0])
        update=self.update("retail:guide:npv",chat_type="group")
        await self.ui.callback(update,None)
        update.callback_query.edit_message_text.assert_not_awaited()

    async def test_delivered_subscription_has_relevant_guide(self):
        import uuid
        oid=str(uuid.uuid4())
        bot.db_call(self.path,store.create_order,telegram_user_id=123,product_id=self.pid,
            order_id=oid,checkout_mode="LIVE",payment_method="RECEIPT")
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE orders SET payment_state='PAID',fulfillment_state='DELIVERED',service_ref=? WHERE id=?",
                         ("retail:"+oid,oid))
        update=self.update(f"retail:order:{oid}")
        await self.ui.callback(update,None)
        keyboard=update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        callbacks=[b.callback_data for row in keyboard.inline_keyboard for b in row]
        self.assertIn("retail:help:v2ray",callbacks)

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
