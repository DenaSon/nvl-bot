import sqlite3
import tempfile
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import nvl_retail_bot as bot
import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_runtime as runtime
import nvl_retail_fulfillment as orders
import nvl_retail_master_adapter as master
import nvl_retail_ssh_fulfillment as ssh
import nvl_shared_account_fence as fence


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.rp=str(Path(directory.name)/"retail.db")
        self.mp=str(Path(directory.name)/"master.db")
        with sqlite3.connect(self.rp) as conn:
            store.initialize(conn)
        with sqlite3.connect(self.mp) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("""CREATE TABLE ssh_accounts (
                username TEXT PRIMARY KEY,password TEXT,expire_date TEXT,creation_date TEXT,
                users_limit INTEGER,status TEXT,agent_id INTEGER DEFAULT 0,conn_mode TEXT,
                service_type TEXT,data_limit REAL,sub_url TEXT,host TEXT,hold_active INTEGER,
                hold_deadline TEXT,hold_duration_days INTEGER)""")
            for table in ("settings","host_pool","failover_operations"):
                conn.execute(f"CREATE TABLE {table}(id INTEGER)")
            conn.execute("BEGIN IMMEDIATE")
            master.install_schema(conn)
            ssh.install_schema(conn)
            fence.install_schema(conn)
        self.sw=Mock()
        self.vw=Mock()
        self.sw.process=AsyncMock()
        self.vw.process=AsyncMock()
        self.sw.deliver=AsyncMock()
        self.vw.deliver=AsyncMock()
        self.send=AsyncMock(return_value=True)
        self.port=object()
        self.runner=runtime.Runtime(retail_path=self.rp,master_connection=self.master_connection,
            customer_id=123,ssh_worker=self.sw,v2ray_worker=self.vw,port=self.port,
            send_ssh=self.send,send_v2ray=self.send)

    @contextmanager
    def master_connection(self):
        db=sqlite3.connect(self.mp)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            yield db
        finally:
            db.close()

    def order(self,kind="ssh",uid=123,state="WAITING",paid=True):
        pid=bot.db_call(self.rp,store.publish_product,title="test",service_type=kind,
            duration_days=30,users_limit=1,price_toman=125000)
        oid=str(uuid.uuid4())
        bot.db_call(self.rp,store.create_order,telegram_user_id=uid,product_id=pid,
            order_id=oid,checkout_mode="LIVE",payment_method="RECEIPT")
        if paid:
            rid=bot.db_call(self.rp,receipts.submit,telegram_user_id=uid,order_id=oid,
                file_unique_id=oid,photo=b"\xff\xd8"+oid.encode()+b"\xff\xd9")
            bot.db_call(self.rp,receipts.review,receipt_id=rid,reviewer_id=7,approve=True)
        with sqlite3.connect(self.rp) as conn:
            conn.execute("UPDATE orders SET fulfillment_state=? WHERE id=?",(state,oid))
        return oid

    def test_preflight_valid_and_missing_paths(self):
        runtime.preflight(self.rp,self.mp)
        with self.assertRaises((ValueError,RuntimeError,sqlite3.Error)):
            runtime.preflight(self.rp,self.rp)
        absent=self.mp+".missing"
        with self.assertRaises(sqlite3.Error):
            runtime.preflight(self.rp,absent)
        self.assertFalse(Path(absent).exists())

    def test_preflight_refuses_unmigrated_core(self):
        with sqlite3.connect(self.mp) as conn:
            conn.execute("DROP TABLE retail_ssh_ownership")
        with self.assertRaises(RuntimeError):
            runtime.preflight(self.rp,self.mp)
        with sqlite3.connect(self.mp) as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='retail_ssh_ownership'").fetchone())

    def test_config_default_off_and_distinct_token(self):
        self.assertIsNone(runtime.config({},"legacy"))
        env={"NVL_RETAIL_ENABLED":"1","NVL_RETAIL_TOKEN":"legacy"}
        with self.assertRaises(ValueError):
            runtime.config(env,"legacy")
        env.update(NVL_RETAIL_TOKEN="retail",
            NVL_RETAIL_INBOUND_TAGS='["a"]',NVL_RETAIL_BACKEND_ID="mb:stage",
            NVL_RETAIL_SUBSCRIPTION_BASE="https://sub.example.test",NVL_RETAIL_DB=self.rp)
        self.assertNotIn("customer_id",runtime.config(env,"legacy"))
        self.assertIsNone(runtime.config({"NVL_RETAIL_STAGE_ENABLED":"1"},"legacy"))
        env["NVL_RETAIL_INBOUND_TAGS"]="[]"
        with self.assertRaises(ValueError):
            runtime.config(env,"legacy")

    async def test_redelivery_only_selected_customer_and_without_provisioning(self):
        import nvl_retail_redelivery as resend
        own=self.order(state="DELIVERED")
        other=self.order(uid=456,state="DELIVERED")
        with sqlite3.connect(self.rp) as conn:
            for oid in (own,other):
                conn.execute("UPDATE orders SET service_ref=? WHERE id=?",("retail:"+oid,oid))
        for uid,oid in ((123,own),(456,other)):
            self.assertEqual(bot.db_call(self.rp,resend.request,telegram_user_id=uid,order_id=oid),"QUEUED")
        self.sw.redeliver=AsyncMock(return_value=True)
        self.runner.redelivery_enabled=True
        await self.runner.tick()
        await self.runner.tick()
        self.sw.redeliver.assert_awaited_once()
        self.assertEqual(self.sw.redeliver.await_args.args[2],own)
        self.sw.process.assert_not_awaited()
        self.vw.process.assert_not_awaited()
        with sqlite3.connect(self.rp) as conn:
            self.assertEqual(dict(conn.execute("SELECT order_id,state FROM retail_redelivery")),
                             {own:"SENT",other:"PENDING"})

    async def test_typed_redelivery_dispatches_only_verified_owner_and_kind(self):
        import nvl_retail_redelivery as resend
        oid=self.order(kind="v2ray",state="DELIVERED")
        with sqlite3.connect(self.rp) as conn:
            conn.execute("UPDATE orders SET service_ref=? WHERE id=?",("retail:"+oid,oid))
        self.assertEqual(bot.db_call(self.rp,resend.request,telegram_user_id=123,order_id=oid,kind="QR"),"QUEUED")
        async def redeliver(r,m,oid,sender):
            return await sender(123,"https://sub.example.test/fixture")
        self.vw.redeliver=AsyncMock(side_effect=redeliver)
        self.runner.redelivery_enabled=True
        self.runner.connection_sender=AsyncMock(return_value=True)
        await self.runner.tick()
        self.runner.connection_sender.assert_awaited_once_with(123,"https://sub.example.test/fixture",
            order_id=oid,service_type="v2ray",kind="QR")
        self.sw.process.assert_not_awaited()
        self.vw.process.assert_not_awaited()

    async def test_dispatch_only_paid_selected_customer(self):
        s=self.order()
        v=self.order(kind="v2ray")
        self.order(uid=456)
        self.order(paid=False)
        self.order(state="HOLD")
        await self.runner.tick()
        self.sw.process.assert_awaited_once()
        self.vw.process.assert_awaited_once()
        self.assertEqual(self.sw.process.await_args.args[2],s)
        self.assertEqual(self.vw.process.await_args.args[2:],(v,self.port))

    async def test_running_recovery_and_ready_delivery_not_repurchase(self):
        running=self.order(state="RUNNING")
        ready=self.order(kind="v2ray",state="READY")
        self.order(state="READY",uid=456)
        await self.runner.tick()
        self.sw.recover_completed.assert_called_once()
        self.assertEqual(self.sw.recover_completed.call_args.args[2],running)
        self.sw.process.assert_not_awaited()
        self.vw.process.assert_not_awaited()
        self.vw.deliver.assert_awaited_once()
        self.assertEqual(self.vw.deliver.await_args.args[2:],(ready,self.send))

    async def test_v2ray_change_dispatch_only_selected_customer(self):
        import nvl_retail_changes as changes
        import uuid
        opt=bot.db_call(self.rp,changes.publish_option,service_type="v2ray",action="renew",
                        quantity=30,price_toman=75000)
        ids=[]
        for uid in (123,456):
            source=self.order(kind="v2ray",uid=uid,state="DELIVERED")
            with sqlite3.connect(self.rp) as conn:
                op=conn.execute("SELECT operation_id FROM orders WHERE id=?",(source,)).fetchone()[0]
                conn.execute("UPDATE orders SET service_ref=? WHERE id=?",("retail:"+op,source))
            row=bot.db_call(self.rp,changes.create_change_order,telegram_user_id=uid,
                source_order_id=source,option_id=opt,order_id=str(uuid.uuid4()),
                checkout_mode="LIVE",live_ready=True)
            rid=bot.db_call(self.rp,receipts.submit,telegram_user_id=uid,order_id=row["id"],
                file_unique_id=row["id"],photo=b"\xff\xd8"+row["id"].encode()+b"\xff\xd9")
            bot.db_call(self.rp,receipts.review,receipt_id=rid,reviewer_id=7,approve=True)
            ids.append(row["id"])
        change=Mock()
        change.process=AsyncMock()
        await self.runner.tick()
        change.process.assert_not_awaited()
        self.runner.change_worker=change
        self.runner.send_change=self.send
        await self.runner.tick()
        change.process.assert_awaited_once()
        self.assertEqual(change.process.await_args.args[2:],(ids[0],123,self.port))
        self.vw.process.assert_not_awaited()
        self.sw.process.assert_not_awaited()

    async def test_ssh_renewal_dispatch_separate_from_v2ray_and_creation(self):
        import nvl_retail_changes as changes
        opt=bot.db_call(self.rp,changes.publish_option,service_type="ssh",action="renew",
                        quantity=30,price_toman=75000)
        ids=[]
        for uid in (123,456):
            source=self.order(kind="ssh",uid=uid,state="DELIVERED")
            with sqlite3.connect(self.rp) as conn:
                op=conn.execute("SELECT operation_id FROM orders WHERE id=?",(source,)).fetchone()[0]
                conn.execute("UPDATE orders SET service_ref=? WHERE id=?",("retail:"+op,source))
            row=bot.db_call(self.rp,changes.create_change_order,telegram_user_id=uid,
                source_order_id=source,option_id=opt,order_id=str(uuid.uuid4()),
                checkout_mode="LIVE",live_ready=True)
            rid=bot.db_call(self.rp,receipts.submit,telegram_user_id=uid,order_id=row["id"],
                file_unique_id=row["id"],photo=b"\xff\xd8"+row["id"].encode()+b"\xff\xd9")
            bot.db_call(self.rp,receipts.review,receipt_id=rid,reviewer_id=7,approve=True)
            ids.append(row["id"])
        ssh_change=Mock()
        ssh_change.process=AsyncMock()
        v2_change=Mock()
        v2_change.process=AsyncMock()
        await self.runner.tick()
        ssh_change.process.assert_not_awaited()
        self.runner.ssh_change_worker=ssh_change
        self.runner.change_worker=v2_change
        self.runner.send_change=self.send
        await self.runner.tick()
        ssh_change.process.assert_awaited_once()
        self.assertEqual(ssh_change.process.await_args.args[2:],(ids[0],123))
        v2_change.process.assert_not_awaited()
        self.vw.process.assert_not_awaited()
        self.sw.process.assert_not_awaited()

    async def test_one_failed_order_does_not_stop_cycle(self):
        self.order()
        v=self.order(kind="v2ray")
        self.sw.process.side_effect=RuntimeError("test")
        await self.runner.tick()
        self.assertEqual(self.vw.process.await_args.args[2],v)

    async def test_unrestricted_runtime_processes_two_customers_without_unpaid_orders(self):
        self.runner.customer_id=None
        first=self.order(uid=123)
        second=self.order(uid=456)
        self.order(uid=789,paid=False)
        self.order(uid=789,state="HOLD")
        await self.runner.tick()
        self.assertEqual({call.args[2] for call in self.sw.process.await_args_list},{first,second})

    async def test_unrestricted_runtime_resends_for_each_order_owner(self):
        import nvl_retail_redelivery as resend
        self.runner.customer_id=None
        self.runner.redelivery_enabled=True
        self.sw.redeliver=AsyncMock(return_value=True)
        ids=[]
        for uid in (123,456):
            oid=self.order(uid=uid,state="DELIVERED")
            ids.append(oid)
            with sqlite3.connect(self.rp) as conn:
                op=conn.execute("SELECT operation_id FROM orders WHERE id=?",(oid,)).fetchone()[0]
                conn.execute("UPDATE orders SET service_ref=? WHERE id=?",("retail:"+op,oid))
            self.assertEqual(bot.db_call(self.rp,resend.request,telegram_user_id=uid,order_id=oid),"QUEUED")
        await self.runner.tick()
        self.assertEqual({call.args[2] for call in self.sw.redeliver.await_args_list},set(ids))
        self.sw.process.assert_not_awaited()
        with sqlite3.connect(self.rp) as conn:
            self.assertEqual(dict(conn.execute("SELECT order_id,state FROM retail_redelivery")),
                             {oid:"SENT" for oid in ids})

    async def test_unrestricted_change_uses_owner_from_database(self):
        import nvl_retail_changes as changes
        self.runner.customer_id=None
        worker=Mock()
        worker.process=AsyncMock()
        self.runner.change_worker=worker
        self.runner.send_change=self.send
        opt=bot.db_call(self.rp,changes.publish_option,service_type="v2ray",action="renew",
                        quantity=30,price_toman=75000)
        expected=set()
        for uid in (123,456):
            source=self.order(kind="v2ray",uid=uid,state="DELIVERED")
            with sqlite3.connect(self.rp) as conn:
                op=conn.execute("SELECT operation_id FROM orders WHERE id=?",(source,)).fetchone()[0]
                conn.execute("UPDATE orders SET service_ref=? WHERE id=?",("retail:"+op,source))
            row=bot.db_call(self.rp,changes.create_change_order,telegram_user_id=uid,
                source_order_id=source,option_id=opt,order_id=str(uuid.uuid4()),
                checkout_mode="LIVE",live_ready=True)
            rid=bot.db_call(self.rp,receipts.submit,telegram_user_id=uid,order_id=row["id"],
                file_unique_id=row["id"],photo=b"\xff\xd8"+row["id"].encode()+b"\xff\xd9")
            bot.db_call(self.rp,receipts.review,receipt_id=rid,reviewer_id=7,approve=True)
            expected.add((row["id"],uid))
        await self.runner.tick()
        self.assertEqual({call.args[2:4] for call in worker.process.await_args_list},expected)
        self.sw.process.assert_not_awaited()
        self.vw.process.assert_not_awaited()


class ConnectionSenderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from ssh_credential_ui import SSHConnection, SSHDelivery
        self.bot=Mock()
        self.bot.send_message=AsyncMock()
        self.bot.send_photo=AsyncMock()
        self.bot.send_document=AsyncMock()
        self.sender=runtime.ConnectionSender(self.bot)
        self.oid=str(uuid.uuid4())
        self.delivery=SSHDelivery("fixture invoice",SSHConnection(
            "relay.example",2252,"fixture-user","fixture-pass","direct",7300,True))

    async def test_ssh_delivery_keyboard_only_contains_opaque_callback_ids(self):
        self.assertTrue(await self.sender.send(123,self.delivery,order_id=self.oid,service_type="ssh"))
        kw=self.bot.send_message.await_args.kwargs
        self.assertEqual(kw["chat_id"],123)
        self.assertTrue(kw["protect_content"])
        buttons=[b for row in kw["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(buttons[0].callback_data,"retail:qr:"+self.oid)
        self.assertEqual(buttons[1].callback_data,"retail:link:"+self.oid)
        self.assertEqual([b.copy_text.text for b in buttons if b.copy_text],
                         ["fixture-user","fixture-pass","relay.example","2252"])
        self.assertTrue(all("fixture-pass" not in (b.callback_data or "") for b in buttons))
        self.bot.send_photo.assert_not_awaited()

    async def test_ssh_qr_and_fallback_send_to_same_private_chat(self):
        from unittest.mock import patch
        self.assertTrue(await self.sender.send(123,self.delivery,order_id=self.oid,service_type="ssh",kind="QR"))
        self.assertEqual(self.bot.send_photo.await_args.kwargs["chat_id"],123)
        self.assertTrue(self.bot.send_photo.await_args.kwargs["protect_content"])
        self.bot.send_message.assert_not_awaited()
        with patch.object(runtime,"napsternet_qr_png",side_effect=ValueError("test")):
            self.assertTrue(await self.sender.send(123,self.delivery,order_id=self.oid,service_type="ssh",kind="QR"))
        kw=self.bot.send_message.await_args.kwargs
        self.assertIn(self.delivery.connection.npv_uri(),kw["text"])
        self.assertTrue(kw["protect_content"])

    async def test_validity_details_preserve_link_and_privacy(self):
        link="https://sub.example.test/fixture"
        label=runtime.v2ray_validity_text(1800000000+30*86400,1800000001)
        self.assertIn("30 روز",label)
        self.assertIn("تهران",label)
        self.assertIn("منقضی",runtime.v2ray_validity_text(1800000000,1800000000))
        self.assertIn("بدون محدودیت",runtime.v2ray_validity_text(0,1800000000))
        self.assertTrue(await self.sender.send(123,link,order_id=self.oid,
            service_type="v2ray",validity_text=label))
        kw=self.bot.send_message.await_args.kwargs
        self.assertIn(link,kw["text"])
        self.assertIn(label,kw["text"])
        self.assertTrue(kw["protect_content"])
        self.assertTrue(await self.sender.send(123,link+"x"*5000,order_id=self.oid,
            service_type="v2ray",validity_text=label))
        self.assertIn(label,self.bot.send_document.await_args.kwargs["caption"])

    async def test_admin_status_fenced_commit_and_uncertain_hold(self):
        import asyncio
        from types import SimpleNamespace
        source={"id":self.oid,"service_type":"v2ray"}
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("""CREATE TABLE ssh_accounts(username TEXT PRIMARY KEY,agent_id INTEGER,
            conn_mode TEXT,service_type TEXT,status TEXT)""")
        db.execute("INSERT INTO ssh_accounts VALUES('nvl1_01',0,'v2ray','v2ray','🟢 فعال')")
        fence.install_schema(db)
        db.commit()
        worker=Mock()
        worker.reader.backend_id="fixture"
        def owner(conn,row):
            status=conn.execute("SELECT status FROM ssh_accounts").fetchone()[0]
            return ("nvl1_01","ref",{"expiry_epoch":1800000000,"quota_bytes":0,"status":status})
        worker._owner.side_effect=owner
        port=Mock()
        port.backend_id="fixture"
        payload={"username":"nvl1_01","expire":1800000000,"data_limit":0,"status":"active"}
        async def read(username):
            return SimpleNamespace(kind="PRESENT",payload=dict(payload))
        async def set_status(username,status):
            self.assertEqual(db.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0],1)
            payload["status"]=status
            return True
        port.read=AsyncMock(side_effect=read)
        port.set_status=AsyncMock(side_effect=set_status)
        @contextmanager
        def connection():
            yield db
        manager=runtime.AdminStatusManager(path="/unused",master_connection=connection,
            worker=worker,port=port,ready=lambda:True,guard=lambda conn:None,
            lock=asyncio.Lock(),clock=lambda:1700000000)
        manager.source=Mock(return_value=source)
        manager.reserve=Mock(return_value="fixture")
        manager.finish_reservation=Mock()
        allowed=AsyncMock(return_value=True)
        self.assertEqual(await manager.set_status(self.oid,"disabled",123,allowed),"DONE")
        self.assertEqual(db.execute("SELECT status FROM ssh_accounts").fetchone()[0],"🔴 غیرفعال")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0],0)
        self.assertEqual(await manager.set_status(self.oid,"disabled",123,allowed),"STALE")
        self.assertEqual(port.set_status.await_count,1)
        self.assertEqual(await manager.set_status(self.oid,"active",123,allowed),"DONE")
        self.assertEqual(db.execute("SELECT status FROM ssh_accounts").fetchone()[0],"🟢 فعال")
        port.set_status.side_effect=TimeoutError("fixture")
        self.assertEqual(await manager.set_status(self.oid,"disabled",123,allowed),"HOLD")
        self.assertEqual(db.execute("SELECT status FROM ssh_accounts").fetchone()[0],"🟢 فعال")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0],1)
        self.assertEqual(await manager.set_status(self.oid,"disabled",123,allowed),"UNAVAILABLE")
        self.assertEqual(port.set_status.await_count,3)

    async def test_admin_ssh_status_checks_linux_and_preserves_expiry(self):
        import asyncio
        import nvl_retail_ssh_changes as sshchanges
        from types import SimpleNamespace
        source={"id":self.oid,"service_type":"ssh"}
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("""CREATE TABLE ssh_accounts(username TEXT PRIMARY KEY,agent_id INTEGER,
            conn_mode TEXT,service_type TEXT,status TEXT)""")
        db.execute("INSERT INTO ssh_accounts VALUES('nvl1_01',0,'direct','ssh','🟢 فعال')")
        fence.install_schema(db)
        db.commit()
        worker=Mock()
        worker.route.return_value="relay"
        def owner(conn,row):
            status=conn.execute("SELECT status FROM ssh_accounts").fetchone()[0]
            return SimpleNamespace(username="nvl1_01",host="relay",hold=0,status=status,expiry="2099-01-01")
        worker._owner.side_effect=owner
        password_status="P"
        async def read(username):
            return sshchanges.LinuxAccount(1001,"2099-01-01",password_status)
        async def command(*args):
            nonlocal password_status
            if args[2]=="usermod":
                password_status="L" if args[3]=="-L" else "P"
            return True,"",""
        worker.read_account=AsyncMock(side_effect=read)
        worker.run_cmd=AsyncMock(side_effect=command)
        @contextmanager
        def connection():
            yield db
        manager=runtime.AdminStatusManager(path="/unused",master_connection=connection,
            worker=Mock(),ssh_worker=worker,port=Mock(),ready=lambda:True,guard=lambda conn:None,
            lock=asyncio.Lock())
        manager.source=Mock(return_value=source)
        manager.reserve=Mock(return_value="fixture")
        manager.finish_reservation=Mock()
        allowed=AsyncMock(return_value=True)
        self.assertEqual(await manager.set_status(self.oid,"disabled",123,allowed),"DONE")
        worker.run_cmd.assert_any_await("sudo","-n","pkill","-u","1001")
        self.assertEqual(password_status,"L")
        self.assertEqual(await manager.set_status(self.oid,"active",123,allowed),"DONE")
        self.assertEqual(password_status,"P")
        self.assertEqual(db.execute("SELECT status FROM ssh_accounts").fetchone()[0],"🟢 فعال")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0],0)

    async def test_admin_usage_reader_rechecks_ownership_and_authority(self):
        from types import SimpleNamespace
        source={"id":self.oid,"service_type":"v2ray_vol"}
        worker=Mock()
        worker.reader.backend_id="fixture"
        owned=("nvl1_01","ref",{"expiry_epoch":0,"quota_bytes":100})
        worker._owner.return_value=owned
        port=Mock()
        port.backend_id="fixture"
        port.read=AsyncMock(return_value=SimpleNamespace(kind="PRESENT",
            payload={"username":"nvl1_01","expire":None,"data_limit":100,"used_traffic":20}))
        @contextmanager
        def master_connection():
            yield Mock()
        reader=runtime.AdminUsageReader(path="/unused",master_connection=master_connection,
            worker=worker,port=port,ready=lambda:True)
        reader.source=Mock(return_value=source)
        allowed=AsyncMock(return_value=True)
        self.assertEqual(await reader.read(self.oid,allowed),{"used":20,"quota":100,"expiry":0})
        port.read.assert_awaited_once_with("nvl1_01")
        port.read.return_value.payload["used_traffic"]=True
        self.assertIsNone(await reader.read(self.oid,allowed))
        port.read.return_value.payload["used_traffic"]=20
        allowed.side_effect=[True,False]
        self.assertIsNone(await reader.read(self.oid,allowed))
        allowed.side_effect=None
        worker._owner.side_effect=[owned,None]
        self.assertIsNone(await reader.read(self.oid,allowed))
        port.modify.assert_not_called()

    async def test_validity_read_is_owner_bound_and_read_only(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        req=SimpleNamespace(customer_id=1)
        order={"service_ref":"fixture"}
        link="https://sub.example.test/fixture"
        expiry=1800000000+30*86400
        worker=Mock()
        worker.ready.return_value=True
        worker.reader.backend_id="fixture"
        worker._verified_link.return_value=link
        worker.reader.owned_service.return_value={"expiry_epoch":expiry}
        port=Mock()
        port.backend_id="fixture"
        port.read=AsyncMock(return_value=SimpleNamespace(kind="PRESENT",
            payload={"username":"nvl1_01","expire":expiry}))
        with patch.object(orders,"_request",return_value=req), patch.object(
                orders,"_stored_v2ray_identity",return_value=("nvl1_01","fixture")):
            async def read():
                return await runtime.verified_v2ray_validity(worker,port,Mock(),order,
                    link,clock=lambda:1800000001)
            self.assertIn("30 روز",await read())
            port.read.assert_awaited_once_with("nvl1_01")
            port.read.return_value.payload["expire"]+=1
            self.assertEqual(await read(),runtime._VALIDITY_UNAVAILABLE)
            port.read.side_effect=TimeoutError("fixture")
            self.assertEqual(await read(),runtime._VALIDITY_UNAVAILABLE)
            worker._verified_link.side_effect=[link,None]
            self.assertIsNone(await read())
            port.modify.assert_not_called()

    async def test_validity_recheck_failure_blocks_delivery(self):
        runner=runtime.Runtime(retail_path="/unused",master_connection=Mock(),
            ssh_worker=Mock(),v2ray_worker=Mock(),port=Mock(),send_ssh=AsyncMock(),
            send_v2ray=AsyncMock(),connection_sender=AsyncMock(return_value=True),
            validity_reader=AsyncMock(return_value=None))
        sender=runner._sender(runner.send_v2ray,self.oid,"v2ray",expected_uid=123,
            master_db=Mock(),order={"service_ref":"fixture"})
        self.assertFalse(await sender(123,"https://sub.example.test/fixture"))
        runner.connection_sender.assert_not_awaited()
        runner.validity_reader.return_value=runtime._VALIDITY_UNAVAILABLE
        self.assertTrue(await sender(123,"https://sub.example.test/fixture"))
        self.assertEqual(runner.connection_sender.await_args.kwargs["validity_text"],
            runtime._VALIDITY_UNAVAILABLE)

    async def test_v2ray_copy_limit_and_link_fallback(self):
        for kind in ("v2ray","v2ray_vol"):
            for suffix in ("short","x"*300):
                link="https://sub.example.test/"+suffix
                self.assertTrue(await self.sender.send(123,link,order_id=self.oid,service_type=kind))
                kw=self.bot.send_message.await_args.kwargs
                self.assertIn(link,kw["text"])
                b=kw["reply_markup"].inline_keyboard[1][0]
                if len(link)<=256:
                    self.assertEqual(b.copy_text.text,link)
                else:
                    self.assertEqual(b.callback_data,"retail:link:"+self.oid)
        self.assertTrue(await self.sender.send(123,link,order_id=self.oid,service_type="v2ray",kind="LINK"))
        self.assertIn(link,self.bot.send_message.await_args.kwargs["text"])
        self.assertFalse(self.bot.send_message.await_args.kwargs["protect_content"])
        self.assertTrue(self.bot.send_message.await_args.kwargs["disable_web_page_preview"])

    async def test_explicit_ssh_export_copyable_but_qr_fallback_protected(self):
        self.assertTrue(await self.sender.send(123,self.delivery,order_id=self.oid,service_type="ssh",kind="LINK"))
        kw=self.bot.send_message.await_args.kwargs
        self.assertFalse(kw["protect_content"])
        self.assertTrue(kw["disable_web_page_preview"])
        self.assertIn(self.delivery.connection.npv_uri(),kw["text"])
        self.assertIn("محرمانه",kw["text"])

    async def test_oversized_subscription_sent_as_complete_memory_file(self):
        link="https://sub.example.test/"+"x"*5000
        captured=[]
        async def read_document(**kwargs):
            captured.append((kwargs["document"].read(),kwargs))
        self.bot.send_document.side_effect=read_document
        self.assertTrue(await self.sender.send(123,link,order_id=self.oid,service_type="v2ray"))
        self.assertEqual(captured[0][0],link.encode())
        self.assertTrue(captured[0][1]["protect_content"])
        self.assertTrue(captured[0][1]["document"].closed)
        self.assertTrue(await self.sender.send(123,link,order_id=self.oid,service_type="v2ray",kind="LINK"))
        self.assertEqual(captured[1][0],link.encode())
        self.assertFalse(captured[1][1]["protect_content"])
        self.bot.send_message.assert_not_awaited()

    async def test_rich_sender_rejects_mismatched_recipient(self):
        runner=runtime.Runtime(retail_path="/unused",master_connection=Mock(),
            ssh_worker=Mock(),v2ray_worker=Mock(),port=Mock(),send_ssh=AsyncMock(),
            send_v2ray=AsyncMock(),connection_sender=AsyncMock(return_value=True))
        sender=runner._sender(runner.send_ssh,self.oid,"ssh",expected_uid=123)
        self.assertFalse(await sender(456,self.delivery))
        runner.connection_sender.assert_not_awaited()
        self.assertTrue(await sender(123,self.delivery))
        runner.connection_sender.assert_awaited_once_with(123,self.delivery,
            order_id=self.oid,service_type="ssh",kind="DETAILS")


    async def test_v2ray_qr_and_transport_failure_preserve_private_fallback(self):
        for service_type in ("v2ray","v2ray_vol"):
            link="https://sub.example.test/sub/fixture"
            self.bot.send_photo.reset_mock()
            self.bot.send_message.reset_mock()
            self.bot.send_photo.side_effect=None
            self.assertTrue(await self.sender.send(123,link,order_id=self.oid,
                service_type=service_type,kind="QR"))
            kw=self.bot.send_photo.await_args.kwargs
            self.assertEqual(kw["chat_id"],123)
            self.assertTrue(kw["protect_content"])
            self.bot.send_message.assert_not_awaited()
            self.bot.send_photo.side_effect=TimeoutError("fixture")
            self.assertTrue(await self.sender.send(123,link,order_id=self.oid,
                service_type=service_type,kind="QR"))
            kw=self.bot.send_message.await_args.kwargs
            self.assertIn(link,kw["text"])
            self.assertTrue(kw["protect_content"])
            self.assertTrue(kw["disable_web_page_preview"])
            self.assertEqual(kw["reply_markup"].inline_keyboard[0][0].callback_data,
                             "retail:link:"+self.oid)


class InboundPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_persisted_selection_and_no_restart(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
        db.commit()
        @contextmanager
        def connection():
            yield db
        port=SimpleNamespace(backend_id="mb:test",list_inbounds=AsyncMock(return_value={"a":"vless","b":"vmess"}))
        manager=runtime.InboundManager(port=port,fallback=["a"],master_connection=connection,
            ready=lambda:True,guard=lambda conn:None)
        self.assertEqual(manager.selected(db),("a",))
        self.assertEqual(await manager.snapshot(),({"a":"vless","b":"vmess"},("a",)))
        allow=AsyncMock(return_value=True)
        await manager.set_tag(manager.token("b","vmess"),True,allow)
        self.assertEqual(manager.selected(db),("a","b"))
        await manager.set_tag(manager.token("a","vless"),False,allow)
        self.assertEqual(manager.selected(db),("b",))
        with self.assertRaises(ValueError):
            await manager.set_tag(manager.token("b","vmess"),False,allow)
        with self.assertRaises(RuntimeError):
            await manager.set_tag(manager.token("a","vless"),True,AsyncMock(return_value=False))
        self.assertEqual(manager.selected(db),("b",))
        port.backend_id="mb:other"
        with self.assertRaises(ValueError):
            manager.selected(db)
