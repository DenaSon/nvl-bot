"""Phase 3: Rich UI navigation and live Quick Switch callback acceptance."""
import ast
import asyncio
import os
from contextlib import contextmanager
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from manual_quick_switch_ui import ManualQuickSwitchUI
from manual_edge_rich import render_manual_card

ROOT=Path(__file__).resolve().parents[1]


class FakeHtml:
    cards=[]

    def __init__(self,bot):
        assert bot.token=="test-token"

    async def show(self,*,chat,context,text,rows):
        self.cards.append((text,rows))
        return 1


class FakeEngine:
    def __init__(self):
        self.events=[]
        self.rec=None
        self.plan={
            "source":"153.75.87.190","target":"45.59.126.73",
            "count":446,"issued_at":100,"users":[("not-persisted","")],
        }

    async def preview(self,target):
        self.events.append(("preview",target))
        assert target==self.plan["target"]
        return self.plan

    async def start(self,plan,*,actor,client_witness):
        self.events.append(("start",actor,client_witness))
        assert plan is self.plan

    async def resume(self,job,*,actor,retry_dns=False):
        self.events.append(("resume",job,actor,retry_dns))

    def get(self,job):
        return self.rec if self.rec and self.rec["id"]==job else None

    def latest(self):
        return self.rec

    def force_abort(self,job,*,actor):
        self.events.append(("force_abort",job,actor))
        assert self.rec and self.rec["id"]==job and self.rec["actor"]==str(actor)
        assert self.rec["status"] in ("HOLD", "DNS_INTENT")
        self.rec["status"]="ABORTED"
        self.rec["error_code"]="ADMIN_FORCE_ABORT_UNRECONCILED"
        return "ABORTED"

    async def record_external_cutover(self,**kwargs):
        self.events.append(("attest",kwargs))
        return "external-receipt-123"


class Phase3UITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        legacy=patch.dict(os.environ, {"NVL_LEGACY_WG_UI_ENABLED":"1"})
        legacy.start()
        self.addCleanup(legacy.stop)
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"ui.db"
        with sqlite3.connect(self.path) as db:
            db.executescript("""
                CREATE TABLE host_pool(
                  host TEXT PRIMARY KEY,active INTEGER,is_default INTEGER,
                  is_standby INTEGER,provider TEXT,provider_instance_id TEXT
                );
                CREATE TABLE manual_edge_operations(
                  ip TEXT,status TEXT
                );
                CREATE TABLE ssh_accounts(
                  username TEXT,service_type TEXT,status TEXT
                );
            """)
            db.executemany("INSERT INTO host_pool VALUES (?,?,?,?,?,?)",[
                ("153.75.87.190",1,1,0,"cloudzy","old"),
                ("45.59.126.73",1,0,1,"manual",None),
            ])
            db.execute("INSERT INTO manual_edge_operations VALUES (?,?)",
                       ("45.59.126.73","STANDBY"))
            db.execute("INSERT INTO ssh_accounts VALUES (?,?,?)",
                       ("alice","ssh","🟢 فعال"))
        @contextmanager
        def connect():
            db=sqlite3.connect(self.path)
            try:
                yield db
            finally:
                db.close()
        self.engine=FakeEngine()
        self.ui=ManualQuickSwitchUI(
            engine=self.engine,db=connect,admin_ids=lambda:[7],
            now=lambda:100,enabled=lambda:True)
        self.context=SimpleNamespace(
            application=SimpleNamespace(bot=SimpleNamespace(token="test-token")),
            user_data={})
        self.patch=patch("manual_quick_switch_ui.ManualHtmlDelivery",FakeHtml)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        FakeHtml.cards=[]

    async def cb(self,data,role="admin",actor=7,chat=7,private=True):
        return await self.ui.handle(None,self.context,data,
                                    role=role,actor=actor,chat=chat,
                                    is_private=private)

    async def test_awg_preview_refuses_missing_independent_witness(self):
        with patch("nvl_awg_target.target_backend", return_value="amneziawg"), \
             patch.object(self.ui, "_awg_witness_ready", return_value=False):
            await self.cb("apps_edge_quick_select_45.59.126.73")
        self.assertIn("تأیید Limiter", FakeHtml.cards[-1][0])
        self.assertFalse(any(e[0]=="preview" for e in self.engine.events))

    async def test_awg_expired_witness_rejects_old_confirm(self):
        with patch("nvl_awg_target.target_backend", return_value="amneziawg"), \
             patch.object(self.ui, "_awg_witness_ready", side_effect=[True,False]):
            await self.cb("apps_edge_quick_select_45.59.126.73")
            confirm=next(d for row in FakeHtml.cards[-1][1] for _,d in row
                         if d.startswith("apps_edge_quick_confirm_"))
            await self.cb(confirm)
        self.assertIn("تأیید Limiter", FakeHtml.cards[-1][0])
        self.assertFalse(any(e[0]=="start" for e in self.engine.events))

    async def test_awg_worker_rechecks_witness_before_side_effects(self):
        with patch("nvl_awg_target.target_backend", return_value="amneziawg"), \
             patch.object(self.ui, "_awg_witness_ready", return_value=False):
            await self.ui._execute(plan=self.engine.plan,actor=7)
        self.assertEqual(self.ui.last_errors["7"], "AWG_LIMITER_WITNESS_PENDING")
        self.assertFalse(any(e[0]=="start" for e in self.engine.events))

    async def test_auto_relay_toggle_selects_only_existing_standby(self):
        class FakeAuto:
            def __init__(self):
                self.cfg = {}
                self.calls = []
            def status(self):
                return self.cfg
            def arm(self, target, actor):
                self.calls.append(("arm", target, actor))
                self.cfg = {"enabled":True,"target":target}
            def disarm(self, actor):
                self.calls.append(("off", actor))
                self.cfg["enabled"] = False

        self.ui.auto = FakeAuto()
        await self.cb("apps_edge_quick_home")
        callbacks=[d for row in FakeHtml.cards[-1][1] for _,d in row]
        self.assertIn("apps_edge_quick_auto_on_45.59.126.73",callbacks)
        await self.cb("apps_edge_quick_auto_on_192.0.2.99")
        self.assertEqual(self.ui.auto.calls, [])
        await self.cb("apps_edge_quick_auto_on_45.59.126.73",role="member")
        self.assertEqual(self.ui.auto.calls, [])
        await self.cb("apps_edge_quick_auto_on_45.59.126.73")
        self.assertEqual(self.ui.auto.calls, [("arm","45.59.126.73",7)])
        callbacks=[d for row in FakeHtml.cards[-1][1] for _,d in row]
        self.assertIn("apps_edge_quick_auto_off",callbacks)
        await self.cb("apps_edge_quick_auto_off")
        self.assertEqual(self.ui.auto.calls[-1],("off",7))
        self.assertEqual(self.engine.events, [])

    async def test_home_contains_only_manual_edge_navigation(self):
        await self.cb("apps_edge_quick_home")
        text,rows=FakeHtml.cards[-1]
        self.assertIn("مدیریت Edge",text)
        callbacks=[d for row in rows for _,d in row]
        self.assertIn("apps_edge_manual_home",callbacks)
        self.assertIn("apps_edge_quick_select_45.59.126.73",callbacks)
        self.assertFalse(any(d.startswith("apps_cz") for d in callbacks))
        self.assertNotIn("Cloudzy",text)

    async def test_legacy_home_redirect_shows_new_ui(self):
        await self.cb("apps_cz_home")
        self.assertIn("مدیریت Edge",FakeHtml.cards[-1][0])
        self.assertNotIn("Cloudzy",FakeHtml.cards[-1][0])

    async def test_mutation_is_not_released_by_default(self):
        self.ui.enabled=lambda:False
        await self.cb("apps_edge_quick_select_45.59.126.73")
        confirm=next(d for row in FakeHtml.cards[-1][1] for _,d in row
                     if d.startswith("apps_edge_quick_confirm_"))
        await self.cb(confirm)
        self.assertIn("فعال نشده",FakeHtml.cards[-1][0])
        self.assertFalse(any(e[0]=="start" for e in self.engine.events))

    async def test_admin_must_be_active_and_private(self):
        for kwargs in ({"role":"member"},{"actor":8,"chat":8},
                       {"actor":7,"chat":8},{"private":False}):
            with self.subTest(kwargs=kwargs):
                await self.cb("apps_edge_quick_select_45.59.126.73",**kwargs)
                self.assertIn("فقط مدیر",FakeHtml.cards[-1][0])
        self.assertEqual(self.engine.events,[])

    async def test_disabled_release_blocks_resume_and_dns_retry(self):
        self.ui.enabled=lambda:False
        self.engine.rec={
            "id":"deadbeef","kind":"QUICK","status":"HOLD",
            "actor":"7","source":"old","target":"new","account_count":446,
            "error_code":"DNS_WRITE_RESULT_UNCERTAIN",
        }
        await self.cb("apps_edge_quick_resume_deadbeef")
        self.assertIn("فعال نشده",FakeHtml.cards[-1][0])
        await self.cb("apps_edge_quick_retry_review_deadbeef")
        yes=next(d for row in FakeHtml.cards[-1][1] for _,d in row
                 if d.startswith("apps_edge_quick_retry_yes_"))
        await self.cb(yes)
        self.assertIn("فعال نشده",FakeHtml.cards[-1][0])
        self.assertEqual(self.engine.events,[])

    async def test_preview_and_one_use_confirm_never_persist_roster(self):
        await self.cb("apps_edge_quick_select_45.59.126.73")
        text,rows=FakeHtml.cards[-1]
        self.assertIn("446",text)
        confirm=next(d for row in rows for _,d in row
                     if d.startswith("apps_edge_quick_confirm_"))
        self.assertNotIn("manual_quick",self.context.user_data)
        self.assertEqual(self.context.user_data,{})
        await self.cb(confirm)
        for _ in range(30):
            if any(e[0]=="start" for e in self.engine.events):
                break
            await asyncio.sleep(.01)
        self.assertEqual(sum(e[0]=="start" for e in self.engine.events),1)
        await self.cb(confirm)
        self.assertEqual(sum(e[0]=="start" for e in self.engine.events),1)
        self.assertIn("متوقف",FakeHtml.cards[-1][0])

    async def test_recovery_preserves_explicit_retry_confirmation(self):
        self.engine.rec={
            "id":"deadbeef","kind":"QUICK","status":"HOLD",
            "actor":"7","source":"old","target":"new","account_count":446,
            "error_code":"DNS_WRITE_RESULT_UNCERTAIN",
        }
        await self.cb("apps_edge_quick_status")
        rows=FakeHtml.cards[-1][1]
        self.assertIn("apps_edge_quick_resume_deadbeef",
                      [d for row in rows for _,d in row])
        await self.cb("apps_edge_quick_retry_review_deadbeef")
        confirm=next(d for row in FakeHtml.cards[-1][1] for _,d in row
                     if d.startswith("apps_edge_quick_retry_yes_"))
        self.assertEqual(self.engine.events,[])
        await self.cb(confirm)
        for _ in range(30):
            if self.engine.events:
                break
            await asyncio.sleep(.01)
        self.assertEqual(self.engine.events,[("resume","deadbeef",7,True)])


    async def test_force_abort_hold_from_status_requires_explicit_confirmation(self):
        self.engine.rec={
            "id":"deadbeef","kind":"QUICK","status":"HOLD",
            "actor":"7","source":"153.75.87.190",
            "target":"45.59.126.73","account_count":446,
            "error_code":"DB_COMMIT_REVIEW_REQUIRED",
        }
        await self.cb("apps_edge_quick_status")
        actions=[d for row in FakeHtml.cards[-1][1] for _,d in row]
        self.assertIn("apps_edge_quick_force_review_deadbeef",actions)
        await self.cb("apps_edge_quick_force_review_deadbeef")
        body,rows=FakeHtml.cards[-1]
        self.assertIn("فقط پرونده و Lease",body)
        yes=next(d for row in rows for _,d in row
                 if d.startswith("apps_edge_quick_force_yes_"))
        self.assertEqual(self.engine.events,[])
        await self.cb(yes)
        self.assertEqual(self.engine.events,[("force_abort","deadbeef",7)])
        self.assertEqual(self.engine.rec["status"],"ABORTED")
        self.assertIn("هیچ فرمانی برای تغییر DNS، کاربران یا رله ارسال نشد",
                      FakeHtml.cards[-1][0])
        await self.cb(yes)
        self.assertEqual(len(self.engine.events),1)
        self.assertIn("منقضی شده",FakeHtml.cards[-1][0])
        await self.cb("apps_edge_quick_status")
        self.assertIn("فقط پرونده و قفل عملیات آزاد شده‌اند",
                      FakeHtml.cards[-1][0])

    async def test_error_status_shows_job_id_persian_hint_and_code(self):
        self.engine.rec={
            "id":"diagnostic-01","kind":"QUICK","status":"HOLD",
            "actor":"7","source":"153.75.87.190",
            "target":"45.59.126.73","account_count":446,
            "error_code":"DB_COMMIT_REVIEW_REQUIRED",
        }
        await self.cb("apps_edge_quick_status")
        body=FakeHtml.cards[-1][0]
        self.assertIn("diagnostic-01",body)
        self.assertIn("کد پیگیری",body)
        self.assertIn("DB_COMMIT_REVIEW_REQUIRED",body)
        self.assertIn("دیتابیس",body)
        self.assertIn("لغو اجباری به معنی بازگرداندن",body)

    async def test_stale_dns_intent_exposes_force_recovery(self):
        self.engine.rec={
            "id":"stale-intent","kind":"QUICK","status":"DNS_INTENT",
            "actor":"7","source":"153.75.87.190",
            "target":"45.59.126.73","account_count":446,"error_code":"",
        }
        await self.cb("apps_edge_quick_status")
        actions=[d for row in FakeHtml.cards[-1][1] for _,d in row]
        self.assertIn(
            "apps_edge_quick_force_review_stale-intent",actions)
        await self.cb("apps_edge_quick_force_review_stale-intent")
        text,rows=FakeHtml.cards[-1]
        self.assertIn("DNS_INTENT",text)
        yes=next(d for row in rows for _,d in row
                 if d.startswith("apps_edge_quick_force_yes_"))
        await self.cb(yes)
        self.assertEqual(
            self.engine.events,[("force_abort","stale-intent",7)])
        self.assertEqual(self.engine.rec["status"],"ABORTED")

    async def test_force_abort_unauthorized_actor_and_non_hold_cannot_mutate(self):
        self.engine.rec={
            "id":"deadbeef","kind":"QUICK","status":"HOLD",
            "actor":"7","source":"old","target":"new",
            "account_count":2,"error_code":"DB_COMMIT_REVIEW_REQUIRED",
        }
        await self.cb("apps_edge_quick_force_review_deadbeef",
                      actor=8,chat=8)
        self.assertEqual(self.engine.events,[])
        self.engine.rec["status"]="DONE"
        await self.cb("apps_edge_quick_force_review_deadbeef")
        self.assertEqual(self.engine.events,[])
        self.assertIn("متوقف",FakeHtml.cards[-1][0])


class Phase3RichCardTests(unittest.TestCase):
    def test_quick_callback_stays_native_rich_without_cloudzy_actions(self):
        card=render_manual_card(
            "🌐 <b>مدیریت سرورها</b>\\nانتقال SSH",
            [[("🔁 تغییر IP", "apps_edge_quick_home")],
             [("↩️ برنامه‌ها", "apps_home")]],
        )
        self.assertTrue(card["is_rtl"])
        buttons=[b["callback_data"] for block in card["blocks"]
                 if block["type"]=="buttons" for b in block["buttons"]]
        self.assertEqual(buttons,["apps_edge_quick_home","apps_home"])


class Phase3StaticIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot=(ROOT/"bot_final_v49-2.py").read_text(encoding="utf-8")
        cls.manual=(ROOT/"manual_edge_wizard.py").read_text(encoding="utf-8")

    def test_programs_menu_no_cloudzy_entry(self):
        tree=ast.parse(self.bot)
        method=next(n for n in tree.body if isinstance(n,ast.FunctionDef)
                    and n.name=="_build_admin_programs_kb")
        text=ast.get_source_segment(self.bot,method)
        self.assertNotIn("apps_edge_quick_home",text)
        infra=next(n for n in tree.body if isinstance(n,ast.FunctionDef)
                   and n.name=="_build_server_settings_kb")
        self.assertIn("apps_edge_quick_home",ast.get_source_segment(self.bot,infra))
        self.assertNotIn("apps_cz_home",text)
        self.assertNotIn("apps_cz_rich_home",text)
        self.assertNotIn("Cloudzy",text)

    def test_handlers_route_old_manual_and_cloudzy_home_to_new_ui(self):
        self.assertIn('if d.startswith("apps_cz_") or d.startswith("u7:") or d.startswith("apps_cz7_"):',
                      self.bot)
        self.assertIn('if d.startswith("apps_edge_quick_"):',self.bot)
        self.assertIn('_manual_quick_ui.handle(',self.bot)
        self.assertIn('d.startswith(("apps_edge_manual_review_","apps_edge_manual_go_"))',
                      self.bot)

    def test_manual_standby_routes_to_quick_switch_not_cz07(self):
        self.assertIn('"apps_edge_quick_select_"+op["ip"]',self.manual)
        stage=self.manual.split('if data.startswith("apps_edge_manual_standby_")')[1]
        stage=stage.split('if data.startswith("apps_edge_manual_review_")')[0]
        self.assertIn('"apps_edge_quick_select_"+op["ip"]',stage)
        self.assertNotIn('"apps_edge_manual_review_"+opid',stage)


if __name__=="__main__":
    unittest.main()
