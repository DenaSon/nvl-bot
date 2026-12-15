import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import nvl_retail_admin as admin
import nvl_retail_store as store
import nvl_retail_bot as retail
import nvl_retail_receipts as receipts


class AdminTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.master = str(Path(directory.name)/"master.db")
        self.path = str(Path(directory.name)/"retail.db")
        with sqlite3.connect(self.master) as conn:
            conn.execute("CREATE TABLE bot_access(telegram_id INTEGER, role TEXT, active INTEGER)")
            conn.executemany("INSERT INTO bot_access VALUES (?,?,?)",
                [(123,"super_admin",1),(456,"admin",1),(789,"super_admin",0)])
        conn = sqlite3.connect(self.path)
        try:
            store.initialize(conn)
        finally:
            conn.close()
        self.ui = admin.RetailAdmin(self.master,self.path)

    def update(self, user=123, chat_type="private", data="nvlretailadmin:report"):
        return SimpleNamespace(effective_user=SimpleNamespace(id=user),
            effective_chat=SimpleNamespace(id=user,type=chat_type),
            effective_message=SimpleNamespace(reply_text=AsyncMock()),
            callback_query=SimpleNamespace(data=data,answer=AsyncMock(),
                edit_message_text=AsyncMock(),edit_message_caption=AsyncMock()))

    async def command(self, args, **kwargs):
        update = self.update(**kwargs)
        await self.ui.command(update,SimpleNamespace(args=args.split()))
        return update

    def catalog(self):
        return retail.db_call(self.path,store.catalog)

    async def test_management_home_shortcut_is_superadmin_only(self):
        for kw in (dict(user=456),dict(user=789),dict(chat_type="group")):
            update=self.update(**kw)
            await self.ui.show_home(update)
            update.effective_message.reply_text.assert_not_awaited()
        update=self.update()
        await self.ui.show_home(update)
        self.assertEqual(update.effective_message.reply_text.call_args.args[0],admin._HOME)

    async def test_copyable_help_sections_are_read_only_and_authorized(self):
        update=self.update(data="nvlretailadmin:help")
        await self.ui.callback(update,None)
        root=update.callback_query.edit_message_text.call_args
        self.assertEqual(root.kwargs["parse_mode"],"HTML")
        for section in ("plans","changes","payment","support"):
            data="nvlretailadmin:help:"+section
            forbidden=self.update(user=456,data=data)
            await self.ui.callback(forbidden,None)
            forbidden.callback_query.edit_message_text.assert_not_awaited()
            update=self.update(data=data)
            await self.ui.callback(update,None)
            call=update.callback_query.edit_message_text.call_args
            self.assertEqual(call.kwargs["parse_mode"],"HTML")
            buttons=[b for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
            commands=[b.copy_text.text for b in buttons if b.copy_text]
            self.assertEqual(commands,[x[2] for x in admin._HELP_SECTIONS[section][1]])
            for command in commands:
                self.assertIn("<code>"+command+"</code>",call.args[0])
                self.assertLessEqual(len(command),256)
                admin.parse_action(command.split()[1:])
            self.assertTrue(all(b.callback_data is None for b in buttons if b.copy_text))
        self.assertEqual(self.catalog(),[])

    async def test_only_superadmin_can_set_or_clear_support(self):
        for kw in (dict(user=456),dict(user=789),dict(chat_type="group")):
            await self.command("support @ExampleSupport",**kw)
        self.assertIsNone(retail.db_call(self.path,store.support_username))
        await self.command("support @ExampleSupport")
        self.assertEqual(retail.db_call(self.path,store.support_username),"ExampleSupport")
        await self.command("support https://example.com")
        self.assertEqual(retail.db_call(self.path,store.support_username),"ExampleSupport")
        update=self.update(data="nvlretailadmin:help:support")
        await self.ui.callback(update,None)
        self.assertIn("@ExampleSupport",update.callback_query.edit_message_text.call_args.args[0])
        await self.command("support_off",user=456)
        self.assertEqual(retail.db_call(self.path,store.support_username),"ExampleSupport")
        await self.command("support_off")
        self.assertIsNone(retail.db_call(self.path,store.support_username))

    async def test_only_active_private_superadmin_can_add(self):
        args="add ssh 30 2 100 test"
        for kw in (dict(user=456),dict(user=789),dict(chat_type="group")):
            await self.command(args,**kw)
        self.assertEqual(self.catalog(),[])
        await self.command(args)
        self.assertEqual(len(self.catalog()),1)

    async def test_add_plan_generates_title_with_or_without_legacy_name(self):
        await self.command("add ssh 60 2 450000 پلن یکماهه")
        await self.command("add v2ray_vol 0 50 200000")
        plans = self.catalog()
        self.assertEqual(plans[0]["title"],"SSH | 60 روز | 2 کاربر")
        self.assertEqual(plans[0]["duration_days"],60)
        self.assertEqual(plans[1]["title"],"V2Ray حجمی | بدون محدودیت زمانی | 50 گیگابایت")
        self.assertEqual(plans[1]["duration_days"],0)

    async def test_change_options_only_configured_by_superadmin(self):
        import nvl_retail_changes as changes
        await self.command("renew ssh 30 75000",user=456)
        self.assertEqual(retail.db_call(self.path,changes.options,service_type="ssh"),[])
        await self.command("renew ssh 30 75000")
        await self.command("volume 20 50000")
        option=retail.db_call(self.path,changes.options,service_type="ssh")[0]
        self.assertEqual(option["price_toman"],75000)
        self.assertEqual(retail.db_call(self.path,changes.options,service_type="v2ray_vol")[0]["quantity"],20)
        await self.command(f"retire_change {option['id']}")
        self.assertEqual(retail.db_call(self.path,changes.options,service_type="ssh"),[])

    async def test_revocation_rechecked_on_every_callback(self):
        update=self.update()
        await self.ui.callback(update,None)
        self.assertIn("گزارش",update.callback_query.edit_message_text.call_args.args[0])
        with sqlite3.connect(self.master) as conn:
            conn.execute("UPDATE bot_access SET active=0 WHERE telegram_id=123")
        update=self.update()
        await self.ui.callback(update,None)
        update.callback_query.edit_message_text.assert_not_awaited()

    async def test_reprice_preserves_previous_order_and_retire(self):
        await self.command("add v2ray 30 2 100 test")
        old=self.catalog()[0]["id"]
        import uuid
        retail.db_call(self.path,store.create_order,telegram_user_id=800,
            product_id=old,order_id=str(uuid.uuid4()),payment_method="RECEIPT")
        await self.command(f"price {old} 200")
        new=self.catalog()[0]
        self.assertNotEqual(new["id"],old)
        self.assertEqual(new["price_toman"],200)
        orders=retail.db_call(self.path,store.customer_orders,telegram_user_id=800)
        self.assertEqual(orders[0]["price_toman"],100)
        await self.command(f"retire {new['id']}")
        self.assertEqual(self.catalog(),[])

    async def test_volume_and_bad_inputs(self):
        await self.command("add v2ray_vol 0 50 100 volume")
        self.assertEqual(self.catalog()[0]["quota_bytes"],50*1024**3)
        await self.command("add ssh 30 -1 100 invalid")
        self.assertEqual(len(self.catalog()),1)

    async def test_missing_database_does_not_create_file(self):
        self.ui.retail_path=self.path+".missing"
        update=await self.command("add ssh 30 2 100 test")
        self.assertIn("در دسترس نیست",update.effective_message.reply_text.call_args.args[0])
        self.assertFalse(Path(self.ui.retail_path).exists())

    async def test_receipt_review_authorization(self):
        await self.command("add ssh 30 1 125000 test")
        import uuid
        order=retail.db_call(self.path,store.create_order,telegram_user_id=800,
            product_id=self.catalog()[0]["id"],order_id=str(uuid.uuid4()),
            checkout_mode="LIVE",payment_method="RECEIPT")
        rid=retail.db_call(self.path,receipts.submit,telegram_user_id=800,
            order_id=order["id"],file_unique_id="photo",photo=b"\xff\xd8test\xff\xd9")
        data=f"nvlretailadmin:approve:{rid}"
        await self.ui.callback(self.update(user=456,data=data),None)
        self.assertEqual(len(retail.db_call(self.path,receipts.pending)),1)
        await self.ui.callback(self.update(data=data),None)
        self.assertEqual(retail.db_call(self.path,receipts.pending),[])
        self.assertEqual(retail.db_call(self.path,store.customer_orders,telegram_user_id=800)[0]["payment_state"],"PAID")

    def test_registration_is_namespaced_and_rejects_master_path(self):
        app=Mock()
        with self.assertRaises(ValueError):
            admin.register(app,master_path=self.master,retail_path=self.master)
        app.add_handler.assert_not_called()
        admin.register(app,master_path=self.master,retail_path=self.path)
        self.assertEqual(app.add_handler.call_count,2)


    async def test_inbound_access_and_opaque_callbacks(self):
        from nvl_retail_runtime import InboundManager
        manager=SimpleNamespace(snapshot=AsyncMock(return_value=({"a"*150:"vless","b":"vmess"},("b",))),
            token=InboundManager.token,set_tag=AsyncMock())
        context=SimpleNamespace(bot_data={"retail_inbound_manager":manager})
        forbidden=self.update(user=456,data="nvlretailadmin:inbounds:0")
        await self.ui.callback(forbidden,context)
        manager.snapshot.assert_not_awaited()
        update=self.update(data="nvlretailadmin:inbounds:0")
        await self.ui.callback(update,context)
        markup=update.callback_query.edit_message_text.call_args.kwargs["reply_markup"]
        callbacks=[b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertTrue(all(len(s.encode())<=64 for s in callbacks))
        self.assertTrue(any(s.startswith("nvlretailadmin:it:") for s in callbacks))


if __name__ == "__main__":
    unittest.main()
