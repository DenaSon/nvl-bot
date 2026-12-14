"""Offline onboarding tests against temporary SQLite and synthetic Telegram messages."""
import contextlib
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram.error import Forbidden

import nvl_daily_business
from nvl_agent_applications import Applications, Unavailable, install_schema, mark_funded, needs_credit, validate_payment_owner, telegram_profile_for_agent
from nvl_agent_signup import Signup, welcome
from nvl_retail_signup import RetailSignup, serve, request
from nvl_superadmin_access import active_superadmin_ids, is_private_superadmin


class Database:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "test.db")
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE receipts(id INTEGER PRIMARY KEY, agent_id INTEGER, status TEXT, amount REAL, card_owner_agent_id INTEGER);
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE bot_access(telegram_id INTEGER,role TEXT,active INTEGER);
                INSERT INTO bot_access VALUES(11,'super_admin',1),(12,'super_admin',1),
                                             (13,'super_admin',0),(14,'admin',1);
                CREATE TABLE agents(id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE,
                    password TEXT,name TEXT,telegram_id INTEGER,referral_code TEXT UNIQUE,
                    parent_id INTEGER,balance REAL DEFAULT 0,username_prefix TEXT);
                INSERT INTO agents VALUES(1,'parent','hash','parent',101,'REF-ABC123',0,123,'example');
            """)
            nvl_daily_business.install_schema(db)
            install_schema(db)
            install_schema(db)
        self.store = Applications(self.connect, "master")

    @contextlib.contextmanager
    def connect(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db, db:
            yield db

    def credit(self, amount, aid=2):
        with self.connect() as db:
            db.execute("UPDATE agents SET balance=balance+? WHERE id=?", (amount, aid))
            mark_funded(db, aid)

    def prepare(self, uid=42, parent=0):
        return self.store.prepare(uid, "name", "+12025550123", parent)["id"]

    def legacy_request(self, uid=42, parent=0):
        # A committed pre-phase-5 application must still be serviceable.
        with self.connect() as db:
            return db.execute("""INSERT INTO agent_applications
                (telegram_id,name,phone,parent_id,parent_name,status,created_at,minimum)
                VALUES(?,'name','+12025550123',?,'parent','pending',1,200000)""",
                (uid,parent)).lastrowid

    def settle(self, amount, aid=2, owner=None):
        with self.connect() as db:
            if owner is not None:
                db.execute("UPDATE agents SET balance=balance-? WHERE id=?", (amount, owner))
            receipt = db.execute("INSERT INTO receipts(agent_id,status,amount,card_owner_agent_id) VALUES(?,'approved',?,?)",
                                 (aid,amount,owner)).lastrowid
            db.execute("UPDATE agents SET balance=balance+? WHERE id=?", (amount,aid))
            nvl_daily_business.record_event(db,kind="PARTNER_TRANSFER" if owner else "BANK_TOPUP",
                agent_id=aid,amount=amount,card_owner_agent_id=owner,source_key=f"receipt:{receipt}")
            mark_funded(db,aid)
            return receipt

    def funded_request(self, uid=42, parent=0):
        rid = self.prepare(uid,parent)
        aid = self.store.latest(uid)["agent_id"]
        self.settle(self.store.quote(parent),aid)
        return self.store.submit(uid,rid)["id"]


class StoreTests(Database, unittest.TestCase):
    def test_minimum_snapshot_and_legacy_migration(self):
        with self.connect() as db:
            for column in ("minimum", "funded_at", "waived_by"):
                db.execute("ALTER TABLE agent_applications DROP COLUMN " + column)
            db.execute("""INSERT INTO agent_applications(telegram_id,name,phone,parent_name,status,created_at)
                          VALUES(100,'legacy','12345678','','pending',1)""")
            install_schema(db)
            install_schema(db)
        self.assertEqual(self.store.latest(100)["minimum"], 0)
        self.assertEqual(self.store.quote(0), 200000)
        self.prepare()
        self.store.policy(11, "minimum", 350000)
        self.assertEqual(self.store.latest(42)["minimum"], 200000)
        self.assertEqual(self.store.quote(0), 350000)
        with self.assertRaises(Unavailable):
            self.store.prepare(43, "name", "+12025550123", 0, quoted=200000)

    def test_settings_access_channels_and_no_new_exemptions(self):
        for actor in (13, 14, 101):
            with self.assertRaises(Unavailable):
                self.store.policy(actor, "minimum", 1)
        for key in ("required","direct","referred"):
            with self.assertRaises(Unavailable):
                self.store.policy(11,key,"0")
            with self.connect() as db:
                db.execute("INSERT INTO settings VALUES(?, '0')", ("signup_"+key,))
        self.assertEqual(self.store.quote(1),200000)
        self.assertEqual(self.store.quote(0),200000)
        rid = self.prepare()
        for decision in ("approve","exempt","waive"):
            with self.assertRaises(Unavailable):
                self.store.review(11,rid,decision)
        self.assertTrue(needs_credit(self.store.latest(42)))

    def test_receipt_keeps_original_payment_after_balance_change(self):
        rid = self.legacy_request()
        self.store.review(11, rid, "approve")
        aid, amount = self.store.due(42, rid)
        self.assertEqual(amount, 200000)
        self.credit(10000)
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            validate_payment_owner(db, 42, rid, aid)
            with self.assertRaises(Unavailable):
                validate_payment_owner(db, 43, rid, aid)
            db.execute("INSERT INTO receipts(agent_id,status) VALUES(2,'pending')")
            with self.assertRaises(Unavailable):
                validate_payment_owner(db, 42, rid, aid)

    def test_partial_credit_pending_receipt_and_one_time_gate(self):
        rid = self.legacy_request(parent=1)
        self.store.review(11, rid, "approve")
        self.credit(199999)
        with self.assertRaises(Unavailable):
            self.store.activate(42, rid, "hash")
        with self.assertRaises(Unavailable):
            self.store.due(43, rid)
        self.assertEqual(self.store.due(42, rid), (2, 1))
        with self.connect() as db:
            db.execute("INSERT INTO receipts(agent_id,status) VALUES(2,'pending')")
        with self.assertRaises(Unavailable):
            self.store.due(42, rid)
        self.credit(1)
        self.assertEqual(self.store.latest(42)["balance"], 200000)
        self.store.activate(42, rid, "hash")
        self.credit(-150000)
        self.assertFalse(needs_credit(self.store.latest(42)))
        self.assertEqual(self.store.latest(42)["balance"], 50000)


    def test_submit_once_then_concurrent_decisions_create_only_one_account(self):
        rid = self.prepare(parent=1)
        with self.assertRaises(Unavailable):
            self.prepare()
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agents").fetchone()[0], 2)
        self.assertFalse(self.store.queue(11,False,0))
        with self.assertRaises(Unavailable):
            self.store.submit(42,rid)
        self.settle(200000)
        self.store.submit(42,rid)
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(self.store.review, actor, rid, "approve") for actor in (11, 12)]
        self.assertCountEqual([type(job.exception()) for job in jobs], [type(None), Unavailable])
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT parent_id,balance,password FROM agents WHERE telegram_id=42").fetchall(),
                             [(1, 200000, None)])
            self.assertEqual(db.execute("SELECT kind FROM nvl_business_events").fetchall(), [("BANK_TOPUP",), ("AGENT_CREATED",)])
        self.assertFalse(self.store.queue(11, False, 0))
        self.assertEqual(self.store.queue(12, True, 0)[0]["id"], rid)

    def test_activation_bound_to_applicant_once(self):
        rid = self.legacy_request()
        with self.assertRaises(Unavailable):
            self.store.activate(42, rid, "hash")
        self.store.review(11, rid, "approve")
        with self.assertRaises(Unavailable):
            self.store.activate(43, rid, "hash")
        self.credit(200000)
        self.store.activate(42, rid, "hash")
        with self.assertRaises(Unavailable):
            self.store.activate(42, rid, "another")
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT password FROM agents WHERE telegram_id=42").fetchone()[0], "hash")

    def test_brand_required_before_inviting(self):
        rid = self.funded_request()
        aid = self.store.review(11, rid, "approve")["agent_id"]
        self.store.activate(42, rid, "digest")
        with self.assertRaises(Unavailable):
            self.store.invite_code(aid, 42)
        with self.assertRaises(Unavailable):
            self.prepare(uid=43, parent=aid)
        with self.connect() as db:
            db.execute("UPDATE agents SET username_prefix='demo' WHERE id=?", (aid,))
        code = self.store.invite_code(aid, 42)
        self.assertEqual(self.store.inviter(43, code)[0], aid)

    def test_deleted_inviter_never_becomes_public_signup(self):
        rid = self.funded_request(parent=1)
        with self.connect() as db:
            db.execute("DELETE FROM agents WHERE id=1")
        with self.assertRaises(Unavailable):
            self.store.review(11, rid, "approve")
        self.assertEqual(self.store.latest(42)["status"], "pending")
        with self.assertRaises(Unavailable):
            self.store.inviter(42, "REF-ABC123")

    def test_toggle_on_existing_form_and_recheck_admin(self):
        self.assertEqual(self.store.inviter(42, "REF-ABC123")[0], 1)
        self.store.channels(11, "invite", "0")
        with self.assertRaises(Unavailable):
            self.prepare(parent=1)
        rid = self.prepare()
        for actor in (13, 14, 101):
            with self.assertRaises(Unavailable):
                self.store.review(actor, rid, "approve")
            with self.assertRaises(Unavailable):
                self.store.channels(actor, "invite", "1")
        with self.assertRaises(Unavailable):
            self.prepare(uid=101, parent=1)

    def test_rejection_and_resubmission_after_cooldown(self):
        rid = self.funded_request()
        row = self.store.review(12, rid, "info")
        self.assertEqual(row["reviewer"], 12)
        with self.assertRaises(Unavailable):
            self.prepare()
        self.assertFalse(row["refund_at"])
        with self.assertRaises(Unavailable):
            self.store.review(14,rid,"refund")
        row = self.store.review(12,rid,"refund")
        self.assertTrue(row["refund_at"])
        with self.assertRaises(Unavailable):
            self.store.review(12,rid,"refund")
        with patch("nvl_agent_applications.time.time", return_value=row["reviewed_at"] + 7*86400):
            self.assertGreater(self.prepare(), rid)
        with self.assertRaises(Unavailable):
            self.store.review(11, rid, "approve")

    def test_partial_and_unverified_balance_cannot_submit(self):
        rid = self.prepare(parent=1)
        self.assertEqual(self.store.drafts(11,0)[0]["id"],rid)
        self.credit(200000)
        with self.assertRaises(Unavailable):
            self.store.submit(42,rid)
        self.credit(-200000)
        self.settle(199999)
        self.assertEqual(self.store.due(42,rid),(2,1))
        with self.assertRaises(Unavailable):
            self.store.submit(42,rid)
        self.settle(1)
        with self.connect() as db:
            db.execute("INSERT INTO receipts(agent_id,status) VALUES(2,'pending')")
        with self.assertRaises(Unavailable):
            self.store.submit(42,rid)
        with self.connect() as db:
            db.execute("DELETE FROM receipts WHERE status='pending'")
        with self.assertRaises(Unavailable):
            self.store.submit(43,rid)
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(self.store.submit,42,rid) for _ in range(2)]
        self.assertCountEqual([type(job.exception()) for job in jobs], [type(None),Unavailable])
        self.assertEqual(self.store.queue(11,False,0)[0]["id"],rid)
        self.assertFalse(self.store.drafts(11,0))

    def test_refund_reverses_partner_credit_exactly_once(self):
        with self.connect() as db:
            db.execute("UPDATE agents SET balance=500000 WHERE id=1")
        rid = self.prepare(parent=1)
        self.settle(120000,owner=1)
        self.settle(80000)
        self.store.submit(42,rid)
        rejected = self.store.review(11,rid,"info")
        self.assertEqual(rejected["balance"],200000)
        row, receipts = self.store.refund_details(12,rid)
        self.assertEqual(len(receipts),2)
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT balance FROM agents WHERE id=1").fetchone()[0],380000)
        self.store.review(12,rid,"refund")
        with self.assertRaises(Unavailable):
            self.store.review(12,rid,"refund")
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT balance FROM agents WHERE id=1").fetchone()[0],500000)
            self.assertEqual(db.execute("SELECT balance,telegram_id,parent_id,password FROM agents WHERE id=2").fetchone(),(0,0,0,None))
            self.assertEqual(db.execute("SELECT amount_toman,card_owner_agent_id FROM nvl_business_events WHERE kind='SIGNUP_REFUND' ORDER BY id").fetchall(),
                             [(120000,1),(80000,None)])
            report = nvl_daily_business.summarize(db,nvl_daily_business.datetime.now(nvl_daily_business.TEHRAN).date())
            self.assertEqual(report["signup_central_refunds"],80000)
            self.assertEqual(report["signup_partner_refunds"],120000)

    def test_draft_rejection_waits_for_receipt_and_refund(self):
        rid = self.prepare()
        with self.connect() as db:
            db.execute("INSERT INTO receipts(agent_id,status) VALUES(2,'pending')")
        with self.assertRaises(Unavailable):
            self.store.review(11,rid,"info")
        with self.connect() as db:
            db.execute("DELETE FROM receipts WHERE status='pending'")
        row = self.store.review(11,rid,"info")
        self.assertTrue(row["refund_at"])
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT balance,telegram_id FROM agents WHERE id=2").fetchone(),(0,0))

    def test_ledger_failure_rolls_back_approval(self):
        rid = self.funded_request()
        with patch.object(nvl_daily_business, "record_event", side_effect=sqlite3.IntegrityError):
            with self.assertRaises(sqlite3.IntegrityError):
                self.store.review(11, rid, "approve")
        self.assertEqual(self.store.latest(42)["status"], "pending")
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM agents").fetchone()[0], 2)


class TelegramTests(Database, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.bot = NS(username="sample_bot", send_message=AsyncMock())
        self.login = AsyncMock()
        self.ui = Signup(self.store, lambda: active_superadmin_ids(self.path),
                         lambda u, c: c.user_data.get("role") == "admin" and is_private_superadmin(
                             self.path, u.effective_user.id, u.effective_chat.id, u.effective_chat.type),
                         lambda _: "digest", self.login)
        self.user = NS(user_data={}, bot=self.bot, args=None)
        self.admin = NS(user_data=dict(logged_in=True, role="admin"), bot=self.bot, args=None)

        self.sales = NS(user_data={}, bot=NS(username="sales_bot", send_message=AsyncMock()), args=None)
        self.ui.retail = self.sales.bot
        self.intake = RetailSignup(lambda payload: self.ui.intake(self.bot, payload))

    async def sale(self, action=None, **kw):
        return await self.event(action, ctx=self.sales, **kw)

    async def event(self, action=None, uid=42, ctx=None, contact=None, text=None, group=False, telegram_username="Real_Applicant"):
        retail = ctx is self.sales
        msg = NS(contact=contact, text=text, reply_text=AsyncMock(), delete=AsyncMock())
        query = NS(data=("apply:" if retail else "join:") + action, answer=AsyncMock(), edit_message_text=AsyncMock()) if action else None
        update = NS(effective_user=NS(id=uid, full_name="A <B>", username=telegram_username), callback_query=query,
                    effective_message=msg, message=msg,
                    effective_chat=NS(id=uid, type="group" if group else "private"))
        await (self.intake if retail else self.ui).handle(update, ctx or self.user)
        return update

    async def test_change_amount_in_bot_and_recheck_identity(self):
        await self.event("amount", 11, self.admin)
        await self.event(uid=11, ctx=self.admin, text="-500")
        self.assertEqual(self.store.quote(0), 200000)
        await self.event(uid=11, ctx=self.admin, text="۳۵۰٬۰۰۰")
        self.assertEqual(self.store.quote(0), 350000)
        await self.event("amount", 11, self.admin)
        with self.connect() as db:
            db.execute("UPDATE bot_access SET active=0 WHERE telegram_id=11")
        await self.event(uid=11, ctx=self.admin, text="1000")
        self.assertEqual(self.store.quote(0), 350000)

    async def test_payment_uses_shortfall_and_blocks_early_password(self):
        self.ui.payment = AsyncMock()
        self.legacy_request()
        await self.event("approve:1", 11, self.admin)
        self.credit(50000)
        await self.event("activate:1")
        self.assertNotEqual(self.user.user_data["state"], "JOIN_PASSWORD")
        await self.event("pay:1")
        self.assertEqual(self.ui.payment.await_args.args[2], 150000)
        self.assertEqual(self.ui.payment.await_args.kwargs["signup"], (1, 2))
        self.credit(150000)
        await self.event("pay:1")
        self.ui.payment.assert_awaited_once()
        await self.event("activate:1")
        self.assertEqual(self.user.user_data["state"], "JOIN_PASSWORD")

    async def test_only_private_storefront_can_apply(self):
        message = NS(reply_text=AsyncMock())
        await welcome(message)
        self.assertNotIn("join:apply", str(message.reply_text.await_args))
        for action in ("apply", "send:abc", "name:abc"):
            self.user.user_data.update(state="JOIN_REVIEW", token="abc")
            await self.event(action)
            self.assertEqual(self.user.user_data, {"state": "LOGIN_USER"})
        await self.sale("begin", group=True)
        await self.sale("begin", uid=11)
        self.assertFalse(self.sales.user_data)
        self.assertIsNone(self.store.latest(42))
        self.intake.exchange = AsyncMock(side_effect=ConnectionRefusedError)
        failed = await self.sale("begin")
        self.assertIn("apply:status", str(failed.message.reply_text.await_args))

    async def test_local_transport(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "signup.sock")
            try:
                server = await serve(self.intake.exchange, path)
            except PermissionError:
                self.skipTest("local socket unavailable")
            async with server:
                self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
                reply = await request(dict(op="begin", uid=42), path)
                self.assertEqual(reply["minimum"], 200000)
                Path(path).chmod(0o666)
                with self.assertRaises(PermissionError):
                    await request(dict(op="status", uid=42), path)

    async def test_invite_to_first_login(self):
        reseller = NS(user_data=dict(logged_in=True, role="agent", agent_id=1), bot=self.bot)
        invitation = await self.event("invite", 101, reseller)
        link = "https://t.me/sales_bot?start=ref_REF-ABC123"
        self.assertIn(link, invitation.callback_query.edit_message_text.await_args.args[0])
        self.user.args = ["ref_REF-ABC123"]
        legacy = await self.event()
        self.assertEqual(legacy.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url, link)
        self.user.args = None
        self.sales.args = ["ref_REF-ABC123"]
        await self.sale(text="/start ref_REF-ABC123")
        self.sales.args = None
        await self.sale(contact=NS(user_id=99, phone_number="+12025550123"))
        self.assertEqual(self.sales.user_data["application"]["state"], "contact")
        await self.sale(contact=NS(user_id=42, phone_number="+12025550123"))
        token = self.sales.user_data["application"]["token"]
        draft = await self.sale("send:" + token)
        with self.connect() as db:
            self.assertEqual(telegram_profile_for_agent(db,2)["telegram_username"],"Real_Applicant")
        await self.sale("send:" + token)
        self.bot.send_message.assert_not_awaited()
        self.assertFalse(self.store.queue(11,False,0))
        self.assertEqual(self.store.latest(42)["parent_id"], 1)
        self.assertEqual(draft.callback_query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url,
                         "https://t.me/sample_bot?start=agent_status")
        self.user.args = ["agent_status"]
        panel = await self.event(text="/start agent_status")
        self.user.args = None
        self.assertEqual(panel.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
                         "join:pay:1")
        await self.event("submit:1")
        self.bot.send_message.assert_not_awaited()
        self.settle(200000)
        await self.event("submit:1")
        self.assertEqual([x.kwargs["chat_id"] for x in self.bot.send_message.await_args_list], [11, 12])
        self.assertIn("&lt;B&gt;", self.bot.send_message.await_args.kwargs["text"])
        await self.event("approve:1", 11, self.admin)
        sent = self.sales.bot.send_message.await_args.kwargs
        self.assertEqual(sent["chat_id"], 42)
        self.assertEqual(sent["reply_markup"].inline_keyboard[0][0].url,
                         "https://t.me/sample_bot?start=agent_status")
        await self.event("activate:1")
        password = await self.event(text="test-long-password")
        password.message.delete.assert_awaited_once()
        self.login.assert_awaited_once()
        self.assertNotIn("test-long-password", str(self.user.user_data))

    async def test_public_edit_invalidates_old_confirmation_and_retries_via_status(self):
        await self.sale("begin")
        await self.sale(contact=NS(user_id=42, phone_number="+12025550123"))
        token = self.sales.user_data["application"]["token"]
        await self.sale("name:" + token)
        await self.sale(text="نام جدید")
        await self.sale("send:" + token)
        self.assertIsNone(self.store.latest(42))
        self.sales.bot.send_message.side_effect = Forbidden("blocked")
        self.bot.send_message.side_effect = Forbidden("unavailable")
        await self.sale("send:" + self.sales.user_data["application"]["token"])
        self.assertEqual(self.store.latest(42)["name"], "نام جدید")
        self.settle(200000)
        await self.event("submit:1")
        await self.event("approve:1", 11, self.admin)
        self.user.user_data.clear()
        status = await self.event("status")
        kb = status.message.reply_text.await_args.kwargs["reply_markup"]
        self.assertEqual(kb.inline_keyboard[0][0].callback_data, "join:activate:1")

    async def test_status_recovers_username_after_interrupted_first_login(self):
        rid = self.legacy_request()
        self.store.review(11, rid, "approve")
        # Simulate a restart between the activation commit and the first reply.
        self.credit(200000)
        aid, username = self.store.activate(42, rid, "digest")
        status = await self.event("status")
        reply = status.message.reply_text.await_args
        self.assertIn(username, reply.args[0])
        self.assertEqual(reply.kwargs["reply_markup"].inline_keyboard[0][0].callback_data, "join:login")
        other = await self.event("status", uid=43)
        self.assertNotIn(username, other.message.reply_text.await_args.args[0])
        with self.connect() as db:
            db.execute("UPDATE agents SET telegram_id=43 WHERE id=?", (aid,))
        stale = await self.event("status")
        self.assertNotIn(username, stale.message.reply_text.await_args.args[0])

    async def test_no_group_or_shared_admin_access(self):
        self.prepare()
        await self.event("approve:1", 11, self.admin, group=True)
        await self.event("approve:1", 14, self.admin)
        await self.event("approve:1")
        self.assertEqual(self.store.latest(42)["status"], "pending")
        self.bot.send_message.assert_not_awaited()
