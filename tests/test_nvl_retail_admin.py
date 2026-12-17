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

    def install_subscription_schema(self):
        import nvl_retail_master_adapter as master
        import nvl_retail_ssh_fulfillment as ssh
        with sqlite3.connect(self.master) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("""CREATE TABLE ssh_accounts (
                username TEXT PRIMARY KEY,password TEXT,expire_date TEXT,creation_date TEXT,
                users_limit INTEGER,status TEXT,agent_id INTEGER DEFAULT 0,conn_mode TEXT,
                service_type TEXT,data_limit REAL,sub_url TEXT,host TEXT,hold_active INTEGER,
                hold_deadline TEXT,hold_duration_days INTEGER)""")
            conn.execute("BEGIN IMMEDIATE")
            master.install_schema(conn)
            ssh.install_schema(conn)

    def subscription(self,uid=123,kind="ssh",status=admin._ACTIVE,hold=0,seq=1):
        import uuid
        import nvl_retail_fulfillment as fulfillment
        pid=retail.db_call(self.path,store.publish_product,title="fixture",service_type=kind,
            duration_days=0 if kind=="v2ray_vol" else 30,
            users_limit=None if kind=="v2ray_vol" else 2,
            quota_bytes=10*1024**3 if kind=="v2ray_vol" else None,price_toman=100000)
        oid=str(uuid.uuid4())
        retail.db_call(self.path,store.create_order,telegram_user_id=uid,product_id=pid,
            order_id=oid,checkout_mode="LIVE",payment_method="RECEIPT")
        rid=retail.db_call(self.path,receipts.submit,telegram_user_id=uid,order_id=oid,
            file_unique_id=oid,photo=b"\xff\xd8"+oid.encode()+b"\xff\xd9")
        retail.db_call(self.path,receipts.review,receipt_id=rid,reviewer_id=123,approve=True)
        with retail.connect(self.path) as conn:
            req=fulfillment._request(fulfillment._load(conn,oid,
                fulfillment._SSH if kind=="ssh" else fulfillment._V2RAY))
            _,ref=fulfillment._identity(req)
            with conn:
                conn.execute("UPDATE orders SET service_ref=?,fulfillment_state='DELIVERED' WHERE id=?",(ref,oid))
        username=f"nvl{req.customer_id}_{seq:02d}"
        with sqlite3.connect(self.master) as conn:
            conn.execute("""INSERT INTO retail_core_operations
                (operation_id,order_id,customer_id,request_json,fingerprint,state,target_ref,service_ref)
                VALUES(?,?,?,?,?,'SUCCEEDED',?,?)""",
                (req.operation_id,oid,req.customer_id,req.canonical_json(),req.fingerprint(),ref,ref))
            conn.execute("""INSERT INTO ssh_accounts
                (username,password,expire_date,creation_date,users_limit,status,agent_id,conn_mode,
                service_type,sub_url,host,hold_active,hold_deadline,hold_duration_days)
                VALUES(?,'fixture-secret','2030-01-30','2030-01-01',?,?,0,?,?,
                'https://secret.test/fixture','relay1',?,'2030-01-04 00:00:00',30)""",
                (username,req.users_limit or 0,status,"direct" if kind=="ssh" else "v2ray",kind,hold))
            if kind=="ssh":
                conn.execute("INSERT INTO retail_ssh_ownership VALUES(?,?,?,?,'ACTIVE')",
                    (ref,username,req.operation_id,req.customer_id))
            else:
                conn.execute("""INSERT INTO retail_master_ownership
                    (service_ref,username,backend_id,customer_id,service_type,first_operation_id,state,expiry_epoch,quota_bytes)
                    VALUES(?,?,'backend',?,?,?,'ACTIVE',?,?)""",
                    (ref,username,req.customer_id,kind,req.operation_id,
                     0 if kind=="v2ray_vol" else 1896000000,req.quota_bytes or 0))
                conn.execute("""INSERT INTO retail_marzban_execution
                    (operation_id,customer_id,backend_id,username,service_ref,intent_json,state)
                    VALUES(?,?,'backend',?,?,'{}','FINALIZED')""",
                    (req.operation_id,req.customer_id,username,ref))
        return oid,username

    async def test_subscription_management_filters_and_authorization(self):
        self.install_subscription_schema()
        ssh_id,ssh_name=self.subscription(hold=1)
        v2_id,v2_name=self.subscription(uid=456,kind="v2ray_vol",status=admin._INACTIVE)
        with sqlite3.connect(self.master) as conn:
            conn.execute("INSERT INTO ssh_accounts(username,agent_id,service_type,status) VALUES('legacy',0,'ssh',?)",(admin._ACTIVE,))
        rows,more=admin.subscription_rows(self.master,self.path)
        self.assertEqual({r["order_id"] for r in rows},{ssh_id,v2_id})
        self.assertFalse(more)
        self.assertEqual(admin.subscription_rows(self.master,self.path,kind="s",state="h")[0][0]["order_id"],ssh_id)
        self.assertEqual(admin.subscription_rows(self.master,self.path,search="456")[0][0]["order_id"],v2_id)
        self.assertEqual(admin.subscription_rows(self.master,self.path,search=ssh_name.upper())[0][0]["order_id"],ssh_id)
        self.assertEqual(admin.subscription_rows(self.master,self.path,state="d")[0][0]["order_id"],v2_id)
        for row in rows:
            self.assertNotIn("password",row)
            self.assertNotIn("sub_url",row)
        self.assertLessEqual(len(admin._sub_callback("a","a",100000,"x"*32).encode()),64)
        update=self.update(data=admin._sub_callback())
        await self.ui.callback(update,None)
        buttons=update.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn(admin._PREFIX+"sub:"+ssh_id,[b.callback_data for row in buttons for b in row])
        for uid in (456,789):
            denied=self.update(user=uid,data=admin._PREFIX+"sub:"+ssh_id)
            await self.ui.callback(denied,None)
            denied.callback_query.edit_message_text.assert_not_awaited()
        update=self.update(data=admin._PREFIX+"sub:"+v2_id)
        await self.ui.callback(update,None)
        text=update.callback_query.edit_message_text.call_args.args[0]
        self.assertIn("10 گیگابایت",text)
        self.assertNotIn("fixture-secret",text)
        self.assertNotIn("secret.test",text)
        with sqlite3.connect(self.master) as conn:
            conn.execute("UPDATE retail_core_operations SET fingerprint='tampered' WHERE order_id=?",(ssh_id,))
        self.assertIsNone(admin.subscription_detail(self.master,self.path,ssh_id))

    async def test_subscription_polish_preserves_filter_navigation(self):
        self.install_subscription_schema()
        oid,username=self.subscription(uid=456)
        ctx=SimpleNamespace(user_data={})
        original=admin._sub_callback("s","l",0,"456")
        update=self.update(data=original)
        await self.ui.callback(update,ctx)
        call=update.callback_query.edit_message_text.call_args
        self.assertIn("صفحه 1",call.args[0])
        self.assertIn("جستجو: <code>456</code>",call.args[0])
        self.assertEqual(call.kwargs["parse_mode"],"HTML")
        buttons=[b for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertTrue(any(username in b.text and "SSH" in b.text for b in buttons))
        self.assertEqual(ctx.user_data["retail_subscription_back"],original)
        detail=self.update(data=admin._PREFIX+"sub:"+oid)
        await self.ui.callback(detail,ctx)
        call=detail.callback_query.edit_message_text.call_args
        self.assertIn("اعتبار و ظرفیت ثبت‌شده",call.args[0])
        self.assertIn("مالک و سفارش",call.args[0])
        buttons=[b for row in call.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertIn(original,[b.callback_data for b in buttons])
        self.assertEqual([b.copy_text.text for b in buttons if b.copy_text],[username,"456"])
        search=self.update(data=admin._PREFIX+"subsearch")
        await self.ui.callback(search,ctx)
        buttons=[b for row in search.callback_query.edit_message_text.call_args.kwargs[
            "reply_markup"].inline_keyboard for b in row]
        self.assertIn(original,[b.callback_data for b in buttons])
        self.assertEqual([b.copy_text.text for b in buttons if b.copy_text],["/retail search "])

    async def test_customer_management_and_usage_are_superadmin_only(self):
        self.install_subscription_schema()
        oid,username=self.subscription(uid=456,kind="v2ray_vol")
        rows,_=retail.db_call(self.path,admin.customer_rows,telegram_user_id=456)
        self.assertEqual((rows[0]["orders"],rows[0]["delivered"],rows[0]["paid"]),(1,1,100000))
        update=self.update(data=admin._PREFIX+"user:456")
        await self.ui.callback(update,None)
        call=update.callback_query.edit_message_text.call_args
        self.assertIn("100,000 تومان",call.args[0])
        self.assertIn(admin._sub_callback(search="456"),[b.callback_data for row in
            call.kwargs["reply_markup"].inline_keyboard for b in row])
        update=self.update(data=admin._PREFIX+"purchases:456:0")
        await self.ui.callback(update,None)
        self.assertIn("100,000 تومان",update.callback_query.edit_message_text.call_args.args[0])
        reader=SimpleNamespace(read=AsyncMock(return_value={"used":2*1024**3,"quota":10*1024**3,"expiry":0}))
        ctx=SimpleNamespace(bot_data={"retail_admin_usage":reader})
        data=admin._PREFIX+"usage:"+oid
        denied=self.update(user=456,data=data)
        await self.ui.callback(denied,ctx)
        reader.read.assert_not_awaited()
        update=self.update(data=data)
        await self.ui.callback(update,ctx)
        self.assertIn("8.00 گیگابایت",update.callback_query.edit_message_text.call_args.args[0])
        self.assertIn("20.0٪",update.callback_query.edit_message_text.call_args.args[0])
        reader.read.return_value=None
        await self.ui.callback(update,ctx)
        self.assertIn("در دسترس نیست",update.callback_query.edit_message_text.call_args.args[0])

    async def test_status_reservation_blocks_checkout_until_activation(self):
        import nvl_retail_runtime as runtime
        import nvl_retail_changes as changes
        import uuid
        self.install_subscription_schema()
        oid,_=self.subscription(uid=456,kind="v2ray")
        option=retail.db_call(self.path,changes.publish_option,service_type="v2ray",
            action="renew",quantity=30,price_toman=100000)
        manager=runtime.AdminStatusManager(path=self.path,master_connection=Mock(),
            worker=Mock(),port=Mock(),ready=lambda:True,guard=Mock(),lock=Mock())
        token=manager.reserve(oid,"disabled",123)
        self.assertIsNotNone(token)
        self.assertIsNone(manager.reserve(oid,"disabled",123))
        def purchase():
            return retail.db_call(self.path,changes.create_change_order,
                telegram_user_id=456,source_order_id=oid,option_id=option,
                order_id=str(uuid.uuid4()),checkout_mode="LIVE",live_ready=True)
        with self.assertRaises(ValueError):
            purchase()
        manager.finish_reservation(oid,token,True)
        source,options=retail.db_call(self.path,retail.customer_change_options,
            telegram_user_id=456,source_order_id=oid)
        self.assertIsNone(source)
        self.assertEqual(options,[])
        with self.assertRaises(ValueError):
            purchase()
        token=manager.reserve(oid,"active",123)
        manager.finish_reservation(oid,token,False)
        with self.assertRaises(ValueError):
            purchase()
        token=manager.reserve(oid,"active",123)
        manager.finish_reservation(oid,token,True)
        self.assertEqual(purchase()["source_order_id"],oid)
        self.assertIsNone(manager.reserve(oid,"disabled",123))

    async def test_status_confirmation_is_explicit_and_single_use(self):
        self.install_subscription_schema()
        oid,_=self.subscription(uid=456,kind="v2ray")
        manager=SimpleNamespace(set_status=AsyncMock(return_value="DONE"))
        ctx=SimpleNamespace(bot_data={"retail_admin_status":manager},user_data={})
        update=self.update(data=admin._PREFIX+"sd:"+oid)
        await self.ui.callback(update,ctx)
        buttons=[b for row in update.callback_query.edit_message_text.call_args.kwargs[
            "reply_markup"].inline_keyboard for b in row]
        confirm=next(b.callback_data for b in buttons if b.callback_data.startswith(admin._PREFIX+"sc:"))
        manager.set_status.assert_not_awaited()
        denied=self.update(user=456,data=confirm)
        await self.ui.callback(denied,ctx)
        manager.set_status.assert_not_awaited()
        update=self.update(data=confirm)
        await self.ui.callback(update,ctx)
        self.assertEqual(manager.set_status.await_args.args[:3],(oid,"disabled",123))
        self.assertIn("تغییر کرد",update.callback_query.edit_message_text.call_args.args[0])
        await self.ui.callback(update,ctx)
        manager.set_status.assert_awaited_once()

    async def test_subscription_resend_only_queues_for_verified_owner(self):
        self.install_subscription_schema()
        oid,_=self.subscription(uid=456)
        data=admin._PREFIX+"sr:"+oid
        update=self.update(data=data)
        await self.ui.callback(update,None)
        self.assertIn("تأیید ارسال",[b.text for row in
            update.callback_query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row])
        with sqlite3.connect(self.path) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM retail_redelivery").fetchone()[0],0)
        denied=self.update(user=456,data=admin._PREFIX+"sy:"+oid)
        await self.ui.callback(denied,None)
        denied.callback_query.edit_message_text.assert_not_awaited()
        update=self.update(data=admin._PREFIX+"sy:"+oid)
        await self.ui.callback(update,None)
        self.assertIn("ثبت شد",update.callback_query.edit_message_text.call_args.args[0])
        with retail.connect(self.path) as conn:
            import nvl_retail_redelivery as resend
            pending=resend.pending(conn)
            self.assertEqual([(r["order_id"],r["telegram_user_id"]) for r in pending],[(oid,456)])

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
        self.assertEqual(app.add_handler.call_count,3)


    async def test_notice_preview_confirmation_and_replay(self):
        import asyncio
        from telegram.error import Forbidden
        for uid in (101, 102, 103):
            retail.db_call(self.path, store.register_customer, telegram_user_id=uid)
        sender=SimpleNamespace(id=77,send_message=AsyncMock(side_effect=[None, Forbidden("blocked"), None]))
        tasks=[]
        def schedule(coro, **kwargs):
            tasks.append(asyncio.create_task(coro))
        ctx=SimpleNamespace(user_data={},bot_data={"retail_sender":sender},
            bot=SimpleNamespace(id=99,send_message=AsyncMock()),
            application=SimpleNamespace(create_task=schedule))
        forbidden=self.update(user=456,data="nvlretailadmin:notice")
        await self.ui.callback(forbidden,ctx)
        self.assertNotIn(admin._NOTICE_DRAFT,ctx.user_data)
        start=self.update(data="nvlretailadmin:notice")
        start.callback_query.message=SimpleNamespace(reply_text=AsyncMock(return_value=SimpleNamespace(message_id=1)))
        await self.ui.callback(start,ctx)
        def reply(text,mid,next_id):
            up=self.update()
            up.effective_message=SimpleNamespace(text=text,
                reply_to_message=SimpleNamespace(message_id=mid,from_user=SimpleNamespace(id=99)),
                reply_text=AsyncMock(return_value=SimpleNamespace(message_id=next_id)))
            return up
        await self.ui.notice_input(reply("عنوان",1,2),ctx)
        await self.ui.notice_input(reply("متن",2,3),ctx)
        draft=ctx.user_data[admin._NOTICE_DRAFT]
        sender.send_message.assert_not_awaited()
        self.assertEqual(draft["recipients"],(101,102,103))
        confirm=self.update(data="nvlretailadmin:notice_send:"+draft["nonce"])
        await self.ui.callback(confirm,ctx)
        await self.ui.callback(confirm,ctx)
        await asyncio.gather(*tasks)
        self.assertEqual(len(tasks),1)
        self.assertEqual(sender.send_message.await_count,3)
        self.assertEqual(sender.send_message.await_args_list[0].kwargs["text"],"📢 عنوان\n\nمتن")
        self.assertIn("موفق: 2",ctx.bot.send_message.await_args.kwargs["text"])
        self.assertIn("ناموفق: 1",ctx.bot.send_message.await_args.kwargs["text"])

    async def test_notice_cannot_send_using_admin_bot_or_stale_confirmation(self):
        sender=SimpleNamespace(id=99,send_message=AsyncMock())
        ctx=SimpleNamespace(user_data={},bot_data={"retail_sender":sender},
            bot=SimpleNamespace(id=99,send_message=AsyncMock()))
        await self.ui.callback(self.update(data="nvlretailadmin:notice_send:fake"),ctx)
        ctx.user_data[admin._NOTICE_DRAFT]=dict(phase="confirm",nonce="valid",actor=123,
            expires=admin.time.monotonic()+60,text="notice",recipients=(101,))
        await self.ui.callback(self.update(data="nvlretailadmin:notice_send:valid"),ctx)
        sender.send_message.assert_not_awaited()
        self.assertFalse(self.ui.notice_running)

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



    async def test_storefront_stats_counts_registered_users_and_verified_payments(self):
        import uuid
        from datetime import datetime, timedelta, timezone
        from zoneinfo import ZoneInfo
        import nvl_retail_payments as payments

        for uid in (1001, 1002, 1003):
            retail.db_call(self.path, store.register_customer, telegram_user_id=uid)
        toman_product = retail.db_call(
            self.path, store.publish_product, title="اشتراک ریالی",
            service_type="ssh", duration_days=30, users_limit=1, price_toman=100000)
        stars_product = retail.db_call(
            self.path, store.publish_product, title="اشتراک استارز",
            service_type="ssh", duration_days=30, users_limit=1, price_stars=30)

        def receipt_order(uid):
            order = retail.db_call(
                self.path, store.create_order, telegram_user_id=uid,
                product_id=toman_product, order_id=str(uuid.uuid4()),
                checkout_mode="LIVE", payment_method="RECEIPT")
            receipt_id = retail.db_call(
                self.path, receipts.submit, telegram_user_id=uid, order_id=order["id"],
                file_unique_id=order["id"],
                photo=bytes((255, 216))+order["id"].encode()+bytes((255, 217)))
            self.assertTrue(retail.db_call(
                self.path, receipts.review, receipt_id=receipt_id,
                reviewer_id=123, approve=True))
            return order["id"]

        old_receipt_order = receipt_order(1001)
        today_receipt_order = receipt_order(1001)
        stars_order = retail.db_call(
            self.path, store.create_order, telegram_user_id=1002,
            product_id=stars_product, order_id=str(uuid.uuid4()),
            checkout_mode="LIVE", payment_method="STARS")
        invoice = retail.db_call(
            self.path, payments.issue_invoice, telegram_user_id=1002,
            order_id=stars_order["id"], ready=True)
        self.assertTrue(retail.db_call(
            self.path, payments.approve_checkout, telegram_user_id=1002,
            payload=invoice["payload"], amount=invoice["amount"],
            currency=invoice["currency"], checkout_id="checkout-"+stars_order["id"],
            ready=True))
        disposition, reason = retail.db_call(
            self.path, payments.record_receipt, telegram_user_id=1002,
            payload=invoice["payload"], amount=invoice["amount"],
            currency=invoice["currency"], charge_id="charge-"+stars_order["id"])
        self.assertEqual((disposition, reason), ("ACCEPTED", "MATCHED"))

        pending_order = retail.db_call(
            self.path, store.create_order, telegram_user_id=1003,
            product_id=toman_product, order_id=str(uuid.uuid4()),
            checkout_mode="LIVE", payment_method="RECEIPT")
        retail.db_call(
            self.path, receipts.submit, telegram_user_id=1003,
            order_id=pending_order["id"], file_unique_id=pending_order["id"],
            photo=bytes((255, 216))+pending_order["id"].encode()+bytes((255, 217)))
        preview_order = retail.db_call(
            self.path, store.create_order, telegram_user_id=1003,
            product_id=toman_product, order_id=str(uuid.uuid4()),
            checkout_mode="PREVIEW", payment_method="RECEIPT")

        now = datetime(2026, 12, 17, 12, 0, tzinfo=ZoneInfo("Asia/Tehran"))
        local_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        today = local_start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        yesterday = (local_start-timedelta(days=1)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with retail.connect(self.path) as conn:
            conn.executemany(
                "UPDATE customers SET created_at=? WHERE telegram_user_id=?",
                [(today, 1001), (today, 1002), (yesterday, 1003)])
            # Payment time, not order creation time, determines today's sales.
            conn.execute("UPDATE bank_receipts SET reviewed_at=? WHERE order_id=?",
                         (yesterday, old_receipt_order))
            conn.execute("UPDATE bank_receipts SET reviewed_at=? WHERE order_id=?",
                         (today, today_receipt_order))
            conn.execute("UPDATE payments SET created_at=? WHERE order_id=?",
                         (today, stars_order["id"]))
            conn.execute(
                """UPDATE orders SET fulfillment_state='DELIVERED',
                    service_ref='fixture-service' WHERE id=?""", (today_receipt_order,))
            conn.execute("UPDATE orders SET created_at=? WHERE id=?", (today, old_receipt_order))
            conn.execute("UPDATE orders SET created_at=? WHERE id=?", (yesterday, today_receipt_order))
            conn.execute("UPDATE orders SET created_at=? WHERE id=?", (yesterday, stars_order["id"]))
            conn.execute("UPDATE orders SET created_at=? WHERE id=?", (today, pending_order["id"]))
            conn.execute("UPDATE orders SET created_at=? WHERE id=?", (today, preview_order["id"]))
            conn.commit()

        stats = retail.db_call(self.path, admin.storefront_stats, now=now)
        self.assertEqual(stats["USERS_TOTAL"], 3)
        self.assertEqual(stats["USERS_TODAY"], 2)
        self.assertEqual(stats["BUYERS_TOTAL"], 2)
        self.assertEqual(stats["BUYERS_TODAY"], 2)
        self.assertEqual(stats["PAID_ORDERS_TOTAL"], 3)
        self.assertEqual(stats["PAID_ORDERS_TODAY"], 2)
        self.assertEqual(stats["RECEIPT_TOMAN_TOTAL"], 200000)
        self.assertEqual(stats["RECEIPT_TOMAN_TODAY"], 100000)
        self.assertEqual(stats["STARS_TOTAL"], 30)
        self.assertEqual(stats["STARS_TODAY"], 30)
        self.assertEqual(stats["DELIVERED_TOTAL"], 1)
        self.assertEqual(stats["RECEIPTS_PENDING"], 1)
        self.assertEqual(stats["DAY"], "2026-12-17")

    async def test_storefront_stats_dashboard_is_superadmin_only_and_refreshable(self):
        stats = {
            "DAY": "2026-12-17", "USERS_TOTAL": 10, "BUYERS_TOTAL": 4,
            "PAID_ORDERS_TOTAL": 5, "DELIVERED_TOTAL": 3,
            "RECEIPT_TOMAN_TOTAL": 200000, "RECEIPT_ORDERS_TOTAL": 4,
            "STARS_TOTAL": 30, "STARS_ORDERS_TOTAL": 1,
            "USERS_TODAY": 2, "BUYERS_TODAY": 1, "PAID_ORDERS_TODAY": 1,
            "RECEIPT_TOMAN_TODAY": 50000, "STARS_TODAY": 0,
            "RECEIPTS_PENDING": 1,
        }
        self.ui.call = AsyncMock(return_value=stats)
        self.assertIn(
            admin._PREFIX+"stats",
            [button.callback_data for row in admin.menu().inline_keyboard for button in row])

        for uid in (456, 789):
            denied = self.update(user=uid, data=admin._PREFIX+"stats")
            await self.ui.callback(denied, None)
            self.ui.call.assert_not_awaited()

        update = self.update(data=admin._PREFIX+"stats")
        await self.ui.callback(update, None)
        self.ui.call.assert_awaited_once_with(admin.storefront_stats)
        message = update.callback_query.edit_message_text.call_args.args[0]
        self.assertIn("کاربران ثبت‌شده: 10", message)
        self.assertIn("فروش ریالی: 200,000 تومان", message)
        self.assertEqual(
            update.callback_query.edit_message_text.call_args.kwargs["parse_mode"], "HTML")
        buttons = update.callback_query.edit_message_text.call_args.kwargs[
            "reply_markup"].inline_keyboard
        callbacks = [button.callback_data for row in buttons for button in row]
        self.assertIn(admin._PREFIX+"stats", callbacks)
        self.assertIn(admin._PREFIX+"home", callbacks)

        self.ui.call.reset_mock()
        refresh = self.update(data=admin._PREFIX+"stats")
        await self.ui.callback(refresh, None)
        self.ui.call.assert_awaited_once_with(admin.storefront_stats)


if __name__ == "__main__":
    unittest.main()
