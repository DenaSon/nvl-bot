"""Private team contact navigation: real storage, synthetic Telegram transport."""
import ast
import asyncio
import contextlib
import re
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telegram import InlineKeyboardButton
from telegram.error import BadRequest
import nvl_agent_applications as applications
import nvl_daily_business as business


class TeamContactTests(unittest.IsolatedAsyncioTestCase):
    @contextlib.contextmanager
    def connect(self):
        with contextlib.closing(sqlite3.connect(self.path,timeout=10)) as db, db:
            yield db

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name)/"test.db")
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE agents(id INTEGER PRIMARY KEY, parent_id INTEGER,
                    name TEXT, username TEXT, telegram_id INTEGER, card_permission INTEGER,
                    lifetime_accounts_sold INTEGER);
                INSERT INTO agents VALUES
                  (1,0,'Parent','parent_login',101,1,0),
                  (2,1,'Child','child_login',102,0,10),
                  (3,2,'Grandchild','grandchild_login',103,0,0),
                  (4,0,'Other','other_login',104,0,0),
                  (5,1,'Draft','draft_login',105,0,0),
                  (6,1,'No handle','no_handle_login',106,0,0),
                  (7,1,'Unbound','unbound_login',0,0,0);
            """)
            business.install_schema(db)
            applications.install_schema(db)
            db.execute("""INSERT INTO agent_applications
                (telegram_id,name,phone,parent_id,parent_name,status,created_at,agent_id,prepaid,minimum)
                VALUES(105,'Draft','12345678',1,'Parent','pending',1,5,1,200000)""")
            applications.observe_telegram_profile(db,102,"Old_Handle",observed_at_ms=100)
            applications.observe_telegram_profile(db,103,"Grandchild_Handle",observed_at_ms=100)
            applications.observe_telegram_profile(db,105,"Draft_Handle",observed_at_ms=100)
        source = Path(__file__).resolve().parents[1]/"bot_final_v49-2.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        names = {"_nav_button","_resolve_team_telegram_contact","_show_nav_agent_team"}
        nodes = [n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in names]
        self.render = AsyncMock()
        scope = dict(asyncio=asyncio,time=time,re=re,InlineKeyboardButton=InlineKeyboardButton,
                     db_conn=self.connect,nvl_agent_applications=applications,nvl_daily_business=business,
                     is_auth=lambda ctx: ctx.user_data.get("logged_in"),_nav_render=self.render)
        exec(compile(ast.Module(body=nodes,type_ignores=[]),str(source),"exec"),scope)
        self.show = scope["_show_nav_agent_team"]
        self.button = scope["_nav_button"]
        self.bot = NS(get_chat=AsyncMock(return_value=NS(id=102,type="private",username="New_Handle",
                                                         has_private_forwards=False)))
        self.ctx = NS(user_data={"role":"agent","agent_id":1,"logged_in":True},bot=self.bot)
        self.query = NS(from_user=NS(id=101),message=NS(chat=NS(id=101,type="private")))

    def actions(self):
        return [action for row in self.render.await_args.args[2] for _,action in row]

    def text(self):
        return self.render.await_args.args[1]

    async def test_list_shows_cached_handle_without_creating_unverified_link(self):
        await self.show(self.query,self.ctx,view="list")
        self.bot.get_chat.assert_not_awaited()
        self.assertIn("@Old_Handle",self.text())
        self.assertNotIn("@Grandchild_Handle",self.text())
        self.assertNotIn("@Draft_Handle",self.text())
        self.assertNotIn("child_login",self.text())
        self.assertNotIn("<a href=",self.text())
        self.assertTrue(all(not action.startswith(("tg://","https://")) for action in self.actions()))

    async def test_live_handle_and_stable_id_link(self):
        await self.show(self.query,self.ctx,view="detail",child_id=2)
        self.bot.get_chat.assert_awaited_once_with(102)
        self.assertIn('@New_Handle</a>',self.text())
        self.assertNotIn("@Old_Handle",self.text())
        self.assertIn("tg://user?id=102",self.actions())
        btn = self.button("contact","tg://user?id=102").to_dict()
        self.assertEqual(btn["url"],"tg://user?id=102")
        self.assertNotIn("callback_data",btn)
        with self.connect() as db:
            self.assertEqual(applications.telegram_profile_for_agent(db,2)["telegram_username"],"New_Handle")

    async def test_public_handle_when_private_id_link_restricted(self):
        self.bot.get_chat.return_value = NS(id=102,type="private",username="Public_Name",has_private_forwards=True)
        await self.show(self.query,self.ctx,view="detail",child_id=2)
        self.assertIn("https://t.me/Public_Name",self.actions())
        self.assertIn("@Public_Name</a>",self.text())
        self.assertNotIn("tg://user?id=102",self.actions())
        self.assertEqual(self.button("contact","https://t.me/Public_Name").to_dict()["url"],"https://t.me/Public_Name")
        for bad in ("https://t.me/../other","https://t.me/name?start=x","tg://user?id=-102"):
            with self.assertRaises(ValueError):
                self.button("bad",bad)

    async def test_no_handle_respects_privacy_and_removes_old_handle(self):
        self.bot.get_chat.return_value = NS(id=102,type="private",username=None,has_private_forwards=True)
        await self.show(self.query,self.ctx,view="detail",child_id=2)
        self.assertIn("محدود",self.text())
        self.assertNotIn("@Old_Handle",self.text())
        self.assertTrue(all(not a.startswith(("tg://","https://")) for a in self.actions()))
        with self.connect() as db:
            self.assertIsNone(applications.telegram_profile_for_agent(db,2)["telegram_username"])
        self.bot.get_chat.return_value = NS(id=106,type="private",username=None,has_private_forwards=False)
        await self.show(self.query,self.ctx,view="detail",child_id=6)
        self.assertIn("tg://user?id=106",self.actions())

    async def test_no_contact_for_non_children_drafts_or_unbound_accounts(self):
        for aid in (1,3,4,5,7,999):
            await self.show(self.query,self.ctx,view="detail",child_id=aid)
            self.assertTrue(all(not a.startswith(("tg://","https://")) for a in self.actions()))
        self.bot.get_chat.assert_not_awaited()

    async def test_stale_session_and_non_private_request_denied(self):
        self.query.from_user.id = 104
        self.query.message.chat.id = 104
        await self.show(self.query,self.ctx,view="detail",child_id=2)
        self.assertIn("دسترسی",self.text())
        self.assertNotIn("Child",self.text())
        self.query.from_user.id = 101
        self.query.message.chat.id = 101
        self.query.message.chat.type = "group"
        self.render.reset_mock()
        await self.show(self.query,self.ctx,view="detail",child_id=2)
        self.render.assert_not_awaited()
        self.bot.get_chat.assert_not_awaited()

    async def test_telegram_failure_and_wrong_identity_never_use_stale_link(self):
        self.bot.get_chat.side_effect = BadRequest("not found")
        await self.show(self.query,self.ctx,view="detail",child_id=2)
        self.assertIn("team_detail_all_1_2",self.actions())
        self.assertNotIn("@Old_Handle",self.text())
        self.assertTrue(all(not a.startswith(("tg://","https://")) for a in self.actions()))
        self.bot.get_chat.side_effect = None
        self.bot.get_chat.return_value = NS(id=103,type="private",username="Wrong_Handle")
        await self.show(self.query,self.ctx,view="detail",child_id=2)
        self.assertNotIn("Wrong_Handle",self.text())
        self.assertTrue(all(not a.startswith(("tg://","https://")) for a in self.actions()))

    async def test_rejected_link_delivery_preserves_financial_detail(self):
        self.render.side_effect = [False,True]
        await self.show(self.query,self.ctx,view="detail",child_id=2)
        self.assertEqual(self.render.await_count,2)
        self.assertIn("tg://user?id=102",[a for row in self.render.await_args_list[0].args[2] for _,a in row])
        self.assertTrue(all(not a.startswith(("tg://","https://")) for a in self.actions()))
        self.assertIn("خالص خرید",self.text())
        self.assertIn("team_detail_all_1_2",self.actions())

    async def test_reparent_or_rebind_during_network_lookup(self):
        async def changed(tid):
            with self.connect() as db:
                db.execute("UPDATE agents SET parent_id=4 WHERE id=2")
            return NS(id=tid,type="private",username="Changed_Handle")
        self.bot.get_chat.side_effect = changed
        await self.show(self.query,self.ctx,view="detail",child_id=2)
        self.assertIn("نیست",self.text())
        self.assertNotIn("Changed_Handle",self.text())
        with self.connect() as db:
            db.execute("UPDATE agents SET parent_id=1 WHERE id=2")
        async def rebound(tid):
            with self.connect() as db:
                db.execute("UPDATE agents SET telegram_id=107 WHERE id=2")
            return NS(id=tid,type="private",username="Former_Handle")
        self.bot.get_chat.side_effect = rebound
        await self.show(self.query,self.ctx,view="detail",child_id=2)
        self.assertNotIn("Former_Handle",self.text())
        self.assertTrue(all(not a.startswith(("tg://","https://")) for a in self.actions()))

    async def test_newer_identity_observation_wins_over_delayed_response(self):
        async def newer(tid):
            with self.connect() as db:
                applications.observe_telegram_profile(db,tid,"Latest_Handle",observed_at_ms=time.time_ns()//1_000_000+1000)
            return NS(id=tid,type="private",username="Delayed_Handle")
        self.bot.get_chat.side_effect = newer
        await self.show(self.query,self.ctx,view="detail",child_id=2)
        self.assertNotIn("Delayed_Handle",self.text())
        self.assertTrue(all(not a.startswith(("tg://","https://")) for a in self.actions()))
        with self.connect() as db:
            self.assertEqual(applications.telegram_profile_for_agent(db,2)["telegram_username"],"Latest_Handle")


if __name__ == "__main__":
    unittest.main()
