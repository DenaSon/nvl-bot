"""Regression coverage for the agent wallet amount picker without starting the bot."""
import ast
import asyncio
import html
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock


SOURCE = Path(__file__).resolve().parents[1] / "bot_final_v49-2.py"
NAMES = {
    "fa_to_en_digits", "_agent_c2c_amount_markup", "_parse_agent_c2c_amount",
    "_show_agent_c2c_amount", "_start_agent_c2c_payment", "_handle_agent_c2c_pick",
}


def load_helpers():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    nodes = [
        n for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in NAMES
        or isinstance(n, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_AGENT_C2C_PRESETS" for t in n.targets
        )
    ]
    ns = {
        "asyncio": asyncio,
        "esc": html.escape,
        "InlineKeyboardButton": lambda text, callback_data: SimpleNamespace(
            text=text, callback_data=callback_data
        ),
        "InlineKeyboardMarkup": lambda rows: SimpleNamespace(inline_keyboard=rows),
        "_db_get_effective_card_for_agent": Mock(return_value=("123456", "Owner & Co", 8)),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), ns)
    return ns


class AgentWalletTopupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ns = load_helpers()
        self.context = SimpleNamespace(user_data={
            "state": "C2C_AMOUNT", "agent_id": 12, "c2c_picker_message_id": 42,
        })
        self.message = SimpleNamespace(
            message_id=42, reply_text=AsyncMock(return_value=SimpleNamespace(message_id=42))
        )
        self.query = SimpleNamespace(
            message=self.message, data="c2c_pick:300000", edit_message_text=AsyncMock()
        )

    def test_six_presets_in_two_columns_and_manual_back(self):
        rows = self.ns["_agent_c2c_amount_markup"]().inline_keyboard
        self.assertEqual([len(row) for row in rows], [2, 2, 2, 1, 1])
        self.assertEqual(
            [b.callback_data for row in rows[:3] for b in row],
            ["c2c_pick:" + str(n) for n in (300000, 500000, 1000000, 2000000, 5000000, 10000000)],
        )
        self.assertEqual(rows[3][0].callback_data, "c2c_pick:manual")
        self.assertEqual(rows[4][0].callback_data, "uact_back_to_menu")

    def test_positive_manual_amounts_only(self):
        parse = self.ns["_parse_agent_c2c_amount"]
        for text, expected in ((" ۳۰۰۰۰۰ ", 300000), ("500000", 500000), ("١٢٣", 123)):
            self.assertEqual(parse(text), expected)
        for text in ("0", "۰۰", "-1", "1.5", "1,000", "", "abc", "²", str(2**53)):
            self.assertIsNone(parse(text), text)

    async def test_open_picker_records_message(self):
        self.context.user_data.clear()
        await self.ns["_show_agent_c2c_amount"](self.message, self.context)
        self.assertEqual(self.context.user_data["state"], "C2C_AMOUNT")
        self.assertEqual(self.context.user_data["c2c_picker_message_id"], 42)

    async def test_presets_use_effective_card_and_existing_photo_state(self):
        for amount in (300000, 500000, 1000000, 2000000, 5000000, 10000000):
            self.context.user_data.update(state="C2C_AMOUNT", c2c_picker_message_id=42)
            self.query.data = "c2c_pick:" + str(amount)
            await self.ns["_handle_agent_c2c_pick"](self.query, self.context, "agent")
            self.assertEqual(self.context.user_data["c2c_amount"], float(amount))
            self.assertEqual(self.context.user_data["c2c_card_owner_agent_id"], 8)
            self.assertEqual(self.context.user_data["state"], "C2C_PHOTO")
            self.assertNotIn("c2c_picker_message_id", self.context.user_data)
            self.ns["_db_get_effective_card_for_agent"].assert_called_with(12)
            text = self.query.edit_message_text.call_args.args[0]
            self.assertIn(f"{amount:,}", text)
            self.assertIn("123456", text)
            self.assertIn("Owner &amp; Co", text)

    async def test_manual_choice_and_shared_payment(self):
        self.query.data = "c2c_pick:manual"
        await self.ns["_handle_agent_c2c_pick"](self.query, self.context, "agent")
        self.assertEqual(self.context.user_data["state"], "C2C_AMOUNT")
        self.assertNotIn("c2c_picker_message_id", self.context.user_data)
        self.ns["_db_get_effective_card_for_agent"].assert_not_called()
        self.ns["_db_get_effective_card_for_agent"].return_value = ("123456", "", None)
        await self.ns["_start_agent_c2c_payment"](self.message, self.context, 750000)
        self.assertEqual(self.context.user_data["c2c_amount"], 750000.0)
        self.assertIsNone(self.context.user_data["c2c_card_owner_agent_id"])
        self.assertEqual(self.context.user_data["state"], "C2C_PHOTO")
        self.assertIn("750,000", self.message.reply_text.call_args.args[0])

    async def test_unauthorized_forged_and_stale_callbacks_do_not_change_state(self):
        handle = self.ns["_handle_agent_c2c_pick"]
        original = dict(self.context.user_data)
        await handle(self.query, self.context, "admin")
        await handle(self.query, self.context, "accountant")
        self.query.data = "c2c_pick:123"
        await handle(self.query, self.context, "agent")
        self.query.data = "c2c_pick:300000"
        self.message.message_id = 41
        await handle(self.query, self.context, "agent")
        self.assertEqual(self.context.user_data, original)
        self.query.edit_message_text.assert_not_awaited()
        self.ns["_db_get_effective_card_for_agent"].assert_not_called()

    async def test_second_click_after_selection_cannot_overwrite_amount(self):
        handle = self.ns["_handle_agent_c2c_pick"]
        await handle(self.query, self.context, "agent")
        self.query.data = "c2c_pick:10000000"
        await handle(self.query, self.context, "agent")
        self.assertEqual(self.context.user_data["c2c_amount"], 300000.0)
        self.query.edit_message_text.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
