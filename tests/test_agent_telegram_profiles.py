"""Telegram identity is observed, not inferred from credentials or callback data."""
import ast
import asyncio
import contextlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from nvl_agent_applications import (Applications, install_schema, observe_telegram_profile,
                                    telegram_profile_for_agent)
import nvl_daily_business


class TelegramProfileTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE agents(id INTEGER PRIMARY KEY, telegram_id INTEGER,
                username TEXT,password TEXT,name TEXT,referral_code TEXT,
                parent_id INTEGER,balance REAL DEFAULT 0,username_prefix TEXT);
            INSERT INTO agents VALUES(1,101,'login_name','hash','A','REF-A',0,0,'brand');
            INSERT INTO agents VALUES(2,102,'other_login','hash','B','REF-B',1,0,'brand');
            INSERT INTO agents VALUES(3,0,'unbound','hash','C','REF-C',0,0,'brand');
        """)
        install_schema(self.db)
        install_schema(self.db)

    def test_existing_unknown_identity_never_inferred_from_login(self):
        self.assertEqual(telegram_profile_for_agent(self.db,1),
                         dict(telegram_id=101,telegram_username=None,observed_at_ms=None))
        self.assertIsNone(telegram_profile_for_agent(self.db,3))
        self.assertFalse(observe_telegram_profile(self.db,999,"Unknown",observed_at_ms=100))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM agent_telegram_profiles").fetchone()[0],0)

    def test_update_rename_and_explicit_removal(self):
        self.assertTrue(observe_telegram_profile(self.db,101,"Real_Name",observed_at_ms=100))
        self.assertTrue(observe_telegram_profile(self.db,101,"New_Name",observed_at_ms=200))
        self.assertFalse(observe_telegram_profile(self.db,101,"Old_Name",observed_at_ms=150))
        self.assertFalse(observe_telegram_profile(self.db,101,"https://t.me/fake",observed_at_ms=250))
        self.assertEqual(telegram_profile_for_agent(self.db,1)["telegram_username"],"New_Name")
        self.assertTrue(observe_telegram_profile(self.db,101,None,observed_at_ms=300))
        self.assertIsNone(telegram_profile_for_agent(self.db,1)["telegram_username"])
        self.assertEqual(self.db.execute("SELECT username,password FROM agents WHERE id=1").fetchone(),("login_name","hash"))

    def test_case_insensitive_handle_reassignment_and_stale_observation(self):
        observe_telegram_profile(self.db,101,"Shared_Name",observed_at_ms=100)
        observe_telegram_profile(self.db,102,"shared_name",observed_at_ms=200)
        self.assertIsNone(telegram_profile_for_agent(self.db,1)["telegram_username"])
        self.assertEqual(telegram_profile_for_agent(self.db,2)["telegram_username"],"shared_name")
        self.assertFalse(observe_telegram_profile(self.db,101,"SHARED_NAME",observed_at_ms=150))

    def test_current_binding_not_previous_agent_identity(self):
        observe_telegram_profile(self.db,101,"First_Account",observed_at_ms=100)
        self.db.execute("UPDATE agents SET telegram_id=103 WHERE id=1")
        self.assertIsNone(telegram_profile_for_agent(self.db,1)["telegram_username"])
        self.assertFalse(observe_telegram_profile(self.db,101,"Old_Account",observed_at_ms=200))
        observe_telegram_profile(self.db,103,"New_Account",observed_at_ms=300)
        self.assertEqual(telegram_profile_for_agent(self.db,1)["telegram_username"],"New_Account")


class ProfileHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_real_private_user_updates_are_forwarded(self):
        source = Path(__file__).resolve().parents[1] / "bot_final_v49-2.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef)
                    and n.name == "_sync_agent_telegram_profile")
        observer = Mock(return_value=True)
        scope = dict(asyncio=asyncio,sqlite3=sqlite3,log=Mock(),
                     _signup=NS(store=NS(observe_profile=observer)))
        exec(compile(ast.Module(body=[node],type_ignores=[]),str(source),"exec"),scope)
        handler = scope["_sync_agent_telegram_profile"]
        for user,chat in (
            (NS(id=10,username="Group_Name"),NS(id=10,type="group")),
            (NS(id=10,username="Wrong_Chat"),NS(id=11,type="private")),
            (NS(id=10,username="Bot_Name",is_bot=True),NS(id=10,type="private")),
            (NS(id=10),NS(id=10,type="private")),
        ):
            await handler(NS(effective_user=user,effective_chat=chat),NS())
        observer.assert_not_called()
        await handler(NS(effective_user=NS(id=10,username="Real_Name"),
                         effective_chat=NS(id=10,type="private")),NS())
        observer.assert_called_once_with(10,"Real_Name")
        await handler(NS(effective_user=NS(id=10,username=None),
                         effective_chat=NS(id=10,type="private")),NS())
        observer.assert_called_with(10,None)


if __name__ == "__main__":
    unittest.main()
