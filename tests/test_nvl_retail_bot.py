import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import nvl_retail_store as store
import nvl_retail_bot as bot
import nvl_retail_receipts as receipts
import nvl_retail_changes as changes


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
        q = SimpleNamespace(data=data, message=SimpleNamespace(message_id=message_id,reply_text=AsyncMock()),
            answer=AsyncMock(), edit_message_text=AsyncMock())
        return SimpleNamespace(callback_query=q,
            effective_user=SimpleNamespace(id=user),
            effective_chat=SimpleNamespace(id=user, type=chat_type))

    def orders(self, user=123):
        return bot.db_call(self.path, store.customer_orders, telegram_user_id=user)

    async def test_live_signup_menu_and_referral(self):
        ui = bot.RetailUI(self.path, receipt_checkout=True)
        update = self.update(None)
        update.callback_query = None
        update.effective_message = SimpleNamespace(reply_text=AsyncMock(), text="/start")
        ctx = SimpleNamespace(user_data={}, args=[])
        await ui.start(update, ctx)
        keyboard = update.effective_message.reply_text.await_args.kwargs["reply_markup"]
        self.assertIn("apply:begin", str(keyboard))
        self.assertIn("apply:status", str(keyboard))
        self.assertNotIn("apply:", str(self.ui.menu()))
        ctx.args = ["ref_ABCD"]
        ui.intake.handle = AsyncMock()
        await ui.start(update, ctx)
        ui.intake.handle.assert_awaited_once_with(update, ctx)
        self.assertEqual(bot.db_call(self.path,store.announcement_recipients),(123,))

    async def test_catalog_and_plan_preview(self):
        update = self.update("retail:catalog:v2ray:0")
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
        buttons=[b for row in update.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(buttons[0].copy_text.text,"1234567890123456")
        self.assertIsNone(buttons[0].callback_data)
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
        self.assertEqual(call.args[0],bot.WELCOME)
        self.assertEqual(call.kwargs["parse_mode"],"HTML")
        buttons=[b for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertEqual([b.text for b in buttons],["🛒 خرید اشتراک","📦 اشتراک‌های من","📋 سفارش‌های من","📚 راهنما و پشتیبانی"])
        self.assertEqual([b.callback_data for b in buttons],
                         ["retail:catalog","retail:services","retail:orders","retail:help"])
        self.assertEqual([b.style for b in buttons],["success","primary","primary",None])

    async def test_catalog_categories_and_two_column_labels(self):
        plans = [
            ("ssh", 60, None, 2, 450000, "۶۰ روز | ۲ کاربر", "۴۵۰٬۰۰۰ تومان"),
            ("ssh", 30, None, 1, 100000, "۳۰ روز | ۱ کاربر", "۱۰۰٬۰۰۰ تومان"),
            ("ssh", 30, None, 2, 240000, "۳۰ روز | ۲ کاربر", "۲۴۰٬۰۰۰ تومان"),
            ("v2ray_vol", 0, 50*1024**3, None, 200000,
             "بدون انقضا | ۵۰ گیگابایت", "۲۰۰٬۰۰۰ تومان"),
        ]
        expected = {}
        for kind, days, quota, users, price, spec, cost in plans:
            pid = bot.db_call(self.path, store.publish_product, title="پلن یکماهه",
                service_type=kind, duration_days=days, quota_bytes=quota,
                users_limit=users, price_toman=price)
            expected.setdefault(kind, []).append((days, price, pid, spec, cost))
        update = self.update("retail:catalog")
        await self.ui.callback(update,None)
        keyboard = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        self.assertEqual([row[0].callback_data for row in keyboard.inline_keyboard[:-1]],
            ["retail:catalog:ssh:0", "retail:catalog:v2ray:0", "retail:catalog:v2ray_vol:0"])
        for kind, items in expected.items():
            update = self.update(f"retail:catalog:{kind}:0")
            await self.ui.callback(update,None)
            keyboard = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
            rows = keyboard.inline_keyboard[:-1]
            self.assertEqual(len(rows), len(items))
            for row, (_, _, pid, spec, cost) in zip(rows, sorted(items)):
                self.assertEqual(len(row), 2)
                self.assertEqual([b.text.lstrip("\u200f") for b in row], [spec, cost])
                self.assertEqual([b.callback_data for b in row], [f"retail:plan:{pid}"]*2)
                self.assertEqual([b.style for b in row], ["primary"]*2)
                for button in row:
                    detail = self.update(button.callback_data)
                    await self.ui.callback(detail, None)
                    call = detail.callback_query.edit_message_text.call_args
                    self.assertIn("اعتبار:", call.args[0])
                    self.assertEqual(call.kwargs["reply_markup"].inline_keyboard[-1][0].callback_data,
                                     f"retail:catalog:{kind}:0")
        self.assertEqual(self.orders(), [])

    async def test_catalog_pagination_and_hidden_stars_only_product(self):
        for i in range(9):
            bot.db_call(self.path,store.publish_product,title=f"SSH {i}",service_type="ssh",
                duration_days=30,users_limit=1,price_toman=100000+i)
        hidden=bot.db_call(self.path,store.publish_product,title="hidden",service_type="ssh",
            duration_days=30,users_limit=1,price_stars=100)
        seen=[]
        for data in ("retail:catalog:ssh:0","retail:catalog:ssh:1"):
            update=self.update(data)
            await self.ui.callback(update,None)
            keyboard=update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
            seen.extend(row[0].callback_data for row in keyboard.inline_keyboard
                if row[0].callback_data.startswith("retail:plan:"))
        self.assertEqual(len(seen),9)
        self.assertEqual(len(set(seen)),9)
        self.assertNotIn(f"retail:plan:{hidden}",seen)

    async def test_catalog_legacy_page_and_invalid_category(self):
        for data in ("retail:catalog", "retail:catalog:1"):
            update = self.update(data)
            await self.ui.callback(update,None)
            keyboard = update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
            self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, "retail:catalog:v2ray:0")
        update = self.update("retail:catalog:invalid:0")
        await self.ui.callback(update,None)
        self.assertIn("درخواست معتبر نیست", update.callback_query.edit_message_text.call_args.args[0])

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
        update=self.update(f"retail:order:{own}")
        await self.ui.callback(update,None)
        self.assertIn("مدت خریداری‌شده",update.callback_query.edit_message_text.call_args.args[0])
        self.assertIn("اعتبار باقی‌مانده فعلی نیست",update.callback_query.edit_message_text.call_args.args[0])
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

    async def test_rich_plan_uses_actual_specs_not_legacy_title(self):
        pid=bot.db_call(self.path,store.publish_product,title="<b>Test & name</b>",
            service_type="ssh",duration_days=30,users_limit=1,price_toman=100000)
        update=self.update(f"retail:plan:{pid}")
        await self.ui.callback(update,None)
        call=update.callback_query.edit_message_text.call_args
        self.assertIn("SSH | 30 روز | 1 کاربر",call.args[0])
        self.assertNotIn("Test &",call.args[0])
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

    async def test_qr_callback_is_private_owner_scoped_and_preserves_invoice(self):
        oid=str(uuid.uuid4())
        bot.db_call(self.path,store.create_order,telegram_user_id=123,product_id=self.pid,
            order_id=oid,checkout_mode="LIVE",payment_method="RECEIPT")
        rid=bot.db_call(self.path,receipts.submit,telegram_user_id=123,order_id=oid,
            file_unique_id="qr-photo",photo=b"\xff\xd8qr-test\xff\xd9")
        bot.db_call(self.path,receipts.review,receipt_id=rid,reviewer_id=7,approve=True)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE orders SET fulfillment_state='DELIVERED',service_ref=? WHERE id=?",
                         ("retail:"+oid,oid))
        ui=bot.RetailUI(self.path,redelivery_enabled=True)
        for user,chat_type in ((456,"private"),(123,"group")):
            await ui.callback(self.update(f"retail:qr:{oid}",user=user,chat_type=chat_type),None)
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM retail_redelivery").fetchone()[0],0)
        update=self.update(f"retail:qr:{oid}")
        await ui.callback(update,None)
        update.callback_query.edit_message_text.assert_not_awaited()
        update.callback_query.message.reply_text.assert_awaited_once()
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT request_kind FROM retail_redelivery").fetchone()[0],"QR")

    async def test_invalid_qr_photo_callback_preserves_message(self):
        ui=bot.RetailUI(self.path,redelivery_enabled=True)
        update=self.update("retail:link:not-a-uuid")
        await ui.callback(update,None)
        update.callback_query.edit_message_text.assert_not_awaited()
        self.assertIn("در دسترس نیست",update.callback_query.message.reply_text.call_args.args[0])

    async def test_qr_request_database_error_preserves_message(self):
        ui=bot.RetailUI(self.path,redelivery_enabled=True)
        ui.read=AsyncMock(side_effect=sqlite3.OperationalError("fixture"))
        update=self.update("retail:qr:"+str(uuid.uuid4()))
        await ui.callback(update,None)
        update.callback_query.edit_message_text.assert_not_awaited()
        self.assertIn("موقتاً",update.callback_query.message.reply_text.call_args.args[0])

    async def test_connection_guides_menu_and_download_links(self):
        update=self.update("retail:help")
        await self.ui.callback(update,None)
        call=update.callback_query.edit_message_text.call_args
        callbacks=[b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(callbacks,["retail:guide:npv","retail:guide:v2box",
            "retail:guide:ng","retail:guide:n","retail:home"])
        self.assertEqual(call.kwargs["parse_mode"], "HTML")
        self.assertEqual(call.args[0], bot.guides.HELP_TEXT)
        self.assertIn("چندین سرور و پروتکل اتصال", call.args[0])
        self.assertIn("دارای آدرس IP ثابت", call.args[0])
        self.assertIn("انتخابی مناسب، به‌ویژه برای همراه اول و اینترنت خانگی", call.args[0])
        self.assertEqual(call.args[0].count("قابل استفاده با اپراتورهای مختلف"), 2)
        self.assertIn("کیفیت اتصال هر سرویس ممکن است", call.args[0])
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
            self.assertIn("مراحل اتصال", call.args[0])
            if key != "npv":
                self.assertIn("سرور یا پروتکل دیگری", call.args[0])
                self.assertIn("لینک اشتراک محرمانه است", call.args[0])
            else:
                self.assertIn("نکته امنیتی", call.args[0])
            self.assertEqual(self.orders(),[])

    async def test_live_agency_guide_reuses_existing_application_routes(self):
        ui=bot.RetailUI(self.path,receipt_checkout=True)
        home=[b.callback_data for row in ui.menu().inline_keyboard for b in row]
        self.assertIn("apply:begin",home)
        self.assertIn("apply:status",home)
        update=self.update("retail:help")
        await ui.callback(update,None)
        buttons=[b for row in update.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertIn("retail:guide:agency",[b.callback_data for b in buttons])
        self.assertFalse(any(b.url for b in buttons))
        update=self.update("retail:guide:agency")
        await ui.callback(update,None)
        call=update.callback_query.edit_message_text.call_args
        callbacks=[b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(callbacks,["apply:begin","apply:status","retail:help","retail:home"])
        self.assertIn("شارژ اولیه",call.args[0])
        self.assertEqual(self.orders(),[])
        hidden=self.update("retail:guide:agency")
        await self.ui.callback(hidden,None)
        self.assertIn("درخواست معتبر نیست",hidden.callback_query.edit_message_text.call_args.args[0])

    async def test_support_link_only_in_general_help_and_updates_live(self):
        ui=bot.RetailUI(self.path,receipt_checkout=True)
        bot.db_call(self.path,store.set_support_username,username="@ExampleSupport")
        for username in ("ExampleSupport","OtherSupport"):
            bot.db_call(self.path,store.set_support_username,username=username)
            update=self.update("retail:help")
            await ui.callback(update,None)
            buttons=[b for row in update.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
            self.assertEqual([b.url for b in buttons if b.url],["https://t.me/"+username])
        for kind in ("ssh","v2ray"):
            update=self.update("retail:help:"+kind)
            await ui.callback(update,None)
            buttons=[b for row in update.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
            self.assertFalse(any(b.url or b.callback_data=="retail:guide:agency" for b in buttons))
        bot.db_call(self.path,store.clear_support_username)
        update=self.update("retail:help")
        await ui.callback(update,None)
        buttons=[b for row in update.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertFalse(any(b.url for b in buttons))
        self.assertEqual(self.orders(),[])

    async def test_connection_guides_filtered_by_service(self):
        for kind,expected in (("ssh",["retail:guide:npv"]),
                              ("v2ray",["retail:guide:v2box","retail:guide:ng","retail:guide:n"])):
            update=self.update("retail:help:"+kind)
            await self.ui.callback(update,None)
            call=update.callback_query.edit_message_text.call_args
            callbacks=[b.callback_data for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
            self.assertEqual([x for x in callbacks if x.startswith("retail:guide:")],expected)
            self.assertEqual(call.args[0], bot.guides.intro(kind))
            self.assertEqual(call.kwargs["parse_mode"], "HTML")
            delivered = self.update("retail:connecthelp:"+kind)
            await self.ui.callback(delivered, None)
            reply = delivered.callback_query.message.reply_text.call_args
            self.assertEqual(reply.args[0], bot.guides.intro(kind))
            self.assertEqual(reply.kwargs["parse_mode"], "HTML")
            self.assertEqual(reply.kwargs["reply_markup"], call.kwargs["reply_markup"])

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


    def change_source(self, kind="v2ray", uid=123):
        pid=bot.db_call(self.path,store.publish_product,title="اشتراک تست",service_type=kind,
            duration_days=0 if kind=="v2ray_vol" else 30,
            quota_bytes=10*1024**3 if kind=="v2ray_vol" else None,
            users_limit=None if kind=="v2ray_vol" else 2,price_toman=125000)
        oid=str(uuid.uuid4())
        row=bot.db_call(self.path,store.create_order,telegram_user_id=uid,product_id=pid,
            order_id=oid,checkout_mode="LIVE",payment_method="RECEIPT")
        rid=bot.db_call(self.path,receipts.submit,telegram_user_id=uid,order_id=oid,
            file_unique_id=oid,photo=b"\xff\xd8"+oid.encode()+b"\xff\xd9")
        bot.db_call(self.path,receipts.review,receipt_id=rid,reviewer_id=7,approve=True)
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE orders SET fulfillment_state='DELIVERED',service_ref=? WHERE id=?",
                         ("retail:"+row["operation_id"],oid))
        option=bot.db_call(self.path,changes.publish_option,service_type=kind,
            action="add_volume" if kind=="v2ray_vol" else "renew",quantity=20,price_toman=75000)
        return oid,option

    def change_ui(self, kinds=("ssh","v2ray","v2ray_vol")):
        bot.db_call(self.path,receipts.set_card,card_number="1234567890123456",card_holder="test")
        return bot.RetailUI(self.path,receipt_checkout=True,change_checkout_customer_id=123,
                            change_checkout_types=kinds)

    def callbacks(self, update):
        return [b.callback_data for row in update.callback_query.edit_message_text.call_args.kwargs[
            "reply_markup"].inline_keyboard for b in row]

    async def change_selection(self, ui, ctx, oid):
        update=self.update(f"retail:change:{oid}:0")
        await ui.callback(update,ctx)
        callback=next(c for c in self.callbacks(update) if c.startswith("retail:change-buy:"))
        self.assertLessEqual(len(callback.encode()),64)
        return callback

    async def test_change_checkout_all_types_and_approval(self):
        ui=self.change_ui()
        for kind in ("ssh","v2ray","v2ray_vol"):
            oid,opt=self.change_source(kind)
            ctx=SimpleNamespace(user_data={})
            detail=self.update(f"retail:order:{oid}")
            await ui.callback(detail,ctx)
            self.assertIn(f"retail:change:{oid}:0",self.callbacks(detail))
            button=await self.change_selection(ui,ctx,oid)
            update=self.update(button)
            await ui.callback(update,ctx)
            change_id=ctx.user_data["receipt_order"]
            self.assertIn("75,000 تومان",update.callback_query.edit_message_text.call_args.args[0])
            # Replay preserves order identity and does not create another charge.
            await ui.callback(self.update(button),ctx)
            self.assertEqual(ctx.user_data["receipt_order"],change_id)
            with sqlite3.connect(self.path) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM orders WHERE source_order_id=?",(oid,)).fetchone()[0],1)
            raw=b"\xff\xd8"+change_id.encode()+b"\xff\xd9"
            remote=SimpleNamespace(file_size=len(raw),download_as_bytearray=AsyncMock(return_value=bytearray(raw)))
            photo=SimpleNamespace(file_size=len(raw),file_unique_id=change_id,get_file=AsyncMock(return_value=remote))
            update.effective_message=SimpleNamespace(photo=[photo],reply_text=AsyncMock())
            await ui.photo(update,ctx)
            pending=bot.db_call(self.path,receipts.pending)
            self.assertEqual(len(pending),1)
            self.assertTrue(bot.db_call(self.path,receipts.review,receipt_id=pending[0]["id"],reviewer_id=7,approve=True))
            self.assertFalse(bot.db_call(self.path,receipts.review,receipt_id=pending[0]["id"],reviewer_id=7,approve=True))
            row=bot.db_call(self.path,bot.customer_order_detail,telegram_user_id=123,order_id=change_id)
            self.assertEqual(row["payment_state"],"PAID")
            self.assertEqual(row["price_toman"],75000)
            self.assertEqual(row["action"],"add_volume" if kind=="v2ray_vol" else "renew")
            self.assertIsNone(row["service_ref"])
            self.assertIn("اعمال تغییر",bot.order_status(row))

    async def test_change_checkout_disabled_wrong_owner_and_type(self):
        oid,opt=self.change_source()
        ctx=SimpleNamespace(user_data={})
        for ui,uid in ((self.ui,123),(bot.RetailUI(self.path,receipt_checkout=True),123),
                       (self.change_ui(("ssh",)),123),(self.change_ui(),456)):
            detail=self.update(f"retail:order:{oid}",user=uid)
            await ui.callback(detail,ctx)
            self.assertNotIn(f"retail:change:{oid}:0",self.callbacks(detail))
            await ui.callback(self.update(f"retail:change:{oid}:0",user=uid),ctx)
        self.assertEqual(len(self.orders()),1)
        self.assertEqual(self.orders(456),[])

    async def test_change_selection_retired_stale_and_pending(self):
        ui=self.change_ui()
        oid,opt=self.change_source()
        ctx=SimpleNamespace(user_data={})
        button=await self.change_selection(ui,ctx,oid)
        bot.db_call(self.path,changes.retire_option,option_id=opt)
        await ui.callback(self.update(button),ctx)
        self.assertEqual(len(self.orders()),1)
        bot.db_call(self.path,changes.publish_option,service_type="v2ray",action="renew",quantity=30,price_toman=90000)
        first=await self.change_selection(ui,ctx,oid)
        second=await self.change_selection(ui,ctx,oid)
        await ui.callback(self.update(first),ctx)
        self.assertEqual(len(self.orders()),1)
        await ui.callback(self.update(second),ctx)
        self.assertEqual(len(self.orders()),2)
        third=await self.change_selection(ui,ctx,oid)
        await ui.callback(self.update(third),ctx)
        self.assertEqual(len(self.orders()),2)

    async def test_change_receipt_requires_gate_even_for_stale_context(self):
        ui=self.change_ui()
        oid,opt=self.change_source()
        ctx=SimpleNamespace(user_data={})
        button=await self.change_selection(ui,ctx,oid)
        await ui.callback(self.update(button),ctx)
        change_id=ctx.user_data["receipt_order"]
        disabled=bot.RetailUI(self.path,receipt_checkout=True)
        update=self.update(f"retail:receipt:{change_id}")
        await disabled.callback(update,ctx)
        self.assertNotIn("receipt_order",ctx.user_data)
        ctx.user_data["receipt_order"]=change_id
        photo=SimpleNamespace(file_size=10,get_file=AsyncMock())
        update.effective_message=SimpleNamespace(photo=[photo],reply_text=AsyncMock())
        await disabled.photo(update,ctx)
        photo.get_file.assert_not_awaited()
        self.assertEqual(bot.db_call(self.path,receipts.pending),[])

    def test_change_checkout_requires_explicit_configuration(self):
        for kwargs in (dict(change_checkout_types=("ssh",),change_checkout_customer_id=123),
                       dict(change_checkout_types=("unknown",),receipt_checkout=True,change_checkout_customer_id=123)):
            with self.assertRaises(ValueError):
                bot.RetailUI(self.path,**kwargs)


    async def test_unrestricted_checkout_and_redelivery_for_two_owners(self):
        bot.db_call(self.path,receipts.set_card,card_number="1234567890123456",card_holder="test")
        ui=bot.RetailUI(self.path,receipt_checkout=True,
                        change_checkout_types=("ssh","v2ray","v2ray_vol"),redelivery_enabled=True)
        for uid,other in ((123,456),(456,123)):
            oid,opt=self.change_source("v2ray",uid=uid)
            ctx=SimpleNamespace(user_data={})
            detail=self.update(f"retail:order:{oid}",user=uid)
            await ui.callback(detail,ctx)
            self.assertIn(f"retail:change:{oid}:0",self.callbacks(detail))
            self.assertIn(f"retail:resend:{oid}",self.callbacks(detail))
            foreign=self.update(f"retail:order:{oid}",user=other)
            await ui.callback(foreign,SimpleNamespace(user_data={}))
            self.assertNotIn(f"retail:change:{oid}:0",self.callbacks(foreign))
            self.assertNotIn(f"retail:resend:{oid}",self.callbacks(foreign))
            offer=self.update(f"retail:change:{oid}:0",user=uid)
            await ui.callback(offer,ctx)
            button=next(c for c in self.callbacks(offer) if c.startswith("retail:change-buy:"))
            await ui.callback(self.update(button,user=uid),ctx)
            change_id=ctx.user_data["receipt_order"]
            self.assertIsNotNone(bot.db_call(self.path,bot.customer_order_detail,
                                            telegram_user_id=uid,order_id=change_id))
            self.assertIsNone(bot.db_call(self.path,bot.customer_order_detail,
                                         telegram_user_id=other,order_id=change_id))


if __name__ == "__main__":
    unittest.main()
