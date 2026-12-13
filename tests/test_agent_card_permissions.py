"""Offline regression tests for agent payment routing and card permissions."""
import ast
import asyncio
import contextlib
import re
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

SOURCE = Path(__file__).resolve().parents[1] / "bot_final_v49-2.py"
NAMES = {
    "_db_set_agent_card", "_db_clear_agent_card", "_db_get_agent_card",
    "_db_get_agent_card_permission", "_db_set_agent_card_permission",
    "_db_get_agent_card_status", "_agent_card_valid",
    "_db_get_effective_card_for_agent", "_start_agent_c2c_payment",
    "_show_nav_agent_card", "_show_admin_agent_card",
}


class AgentCardTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE agents(id INTEGER PRIMARY KEY, parent_id INTEGER,
                custom_card_number TEXT, custom_card_name TEXT, card_permission INTEGER);
            INSERT INTO agents VALUES(1,0,'1111222233334444','Root name',1);
            INSERT INTO agents VALUES(2,1,'2222333344445555','Child name',1);
            INSERT INTO agents VALUES(3,2,NULL,NULL,0);
            INSERT INTO agents VALUES(4,4,'4444555566667777','Self name',1);
            INSERT INTO agents VALUES(5,99,NULL,NULL,0);
        """)
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source)
        nodes = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and node.name in NAMES]
        self.assertEqual({node.name for node in nodes}, NAMES)
        # Extract the production functions without starting the Telegram application.
        self.ns = dict(db_conn=lambda: self.db, re=re,
                       _db_get_setting=lambda key, default: "system card",
                       asyncio=SimpleNamespace(to_thread=self.inline_thread),
                       esc=str, is_auth=lambda ctx: ctx.user_data.get("logged_in"),
                       _nav_render=AsyncMock(), _db_get_agent_info=lambda aid: ("Agent",))
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), self.ns)

    async def inline_thread(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def invoke(self, name, *args, **kwargs):
        return self.ns[name](*args, **kwargs)

    def card(self, aid):
        return self.invoke("_db_get_effective_card_for_agent", aid)

    def test_only_direct_parent_never_self(self):
        self.assertEqual(self.card(1), ("system card", None, None))
        self.assertEqual(self.card(2), ("1111222233334444", "Root name", 1))
        self.assertEqual(self.card(3), ("2222333344445555", "Child name", 2))
        for aid in (0, 4, 5, 999):
            self.assertEqual(self.card(aid), ("system card", None, None))

    def test_revoke_retains_card_and_no_grandparent_fallback(self):
        self.assertTrue(self.invoke("_db_set_agent_card_permission", 2, False))
        self.assertTrue(self.invoke("_db_set_agent_card_permission", 2, False))
        self.assertEqual(self.card(3), ("system card", None, None))
        self.assertEqual(self.invoke("_db_get_agent_card", 2)[0], "2222333344445555")
        self.assertFalse(self.invoke("_db_clear_agent_card", 2, require_permission=True))
        self.assertFalse(self.invoke("_db_set_agent_card", 2, "1234567890123456", "Other name",
                                     require_permission=True))
        self.assertTrue(self.invoke("_db_set_agent_card_permission", 2, True))
        self.assertEqual(self.card(3)[2], 2)

    def test_missing_invalid_and_removed_card(self):
        self.invoke("_db_set_agent_card", 2, "invalid", "Child name")
        self.assertEqual(self.card(3)[2], None)
        self.invoke("_db_set_agent_card", 2, "2222333344445555", "")
        self.assertEqual(self.card(3)[2], None)
        self.assertTrue(self.invoke("_db_set_agent_card", 2, "2222333344445555", "Child name",
                                    require_permission=True))
        self.assertEqual(self.card(3)[2], 2)
        self.assertTrue(self.invoke("_db_clear_agent_card", 2, require_permission=True))
        self.assertEqual(self.card(3)[2], None)

    def test_two_agent_cycle(self):
        self.db.execute("UPDATE agents SET parent_id=2 WHERE id=1")
        self.assertIsNone(self.card(1)[2])
        self.assertIsNone(self.card(2)[2])

    def test_card_ui_permission_and_explicit_admin_actions(self):
        target = object()
        ctx = SimpleNamespace(user_data={"role":"agent", "agent_id":2, "logged_in":True})
        asyncio.run(self.invoke("_show_nav_agent_card", target, ctx))
        text, rows = self.ns["_nav_render"].await_args.args[1:]
        self.assertIn("فعال", text)
        self.assertIn("agself_card_set", str(rows))
        self.invoke("_db_set_agent_card_permission", 2, False)
        asyncio.run(self.invoke("_show_nav_agent_card", target, ctx))
        text, rows = self.ns["_nav_render"].await_args.args[1:]
        self.assertNotIn("2222333344445555", text)
        self.assertNotIn("agself_card_set", str(rows))
        asyncio.run(self.invoke("_show_admin_agent_card", target, 2))
        text, rows = self.ns["_nav_render"].await_args.args[1:]
        self.assertIn("غیرفعال", text)
        self.assertIn("fin_agent_card_perm_2_1", str(rows))


if __name__ == "__main__":
    unittest.main()
