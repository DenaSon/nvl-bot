"""Exercise the small Legacy ownership check without importing the bot runtime."""
import ast
import contextlib
import logging
import sqlite3
import unittest
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "bot_final_v49-2.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))
NAMES = {"_legacy_account_is_retail", "_legacy_account_mutation_allowed"}


class LegacyOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.sql = []
        self.conn.set_trace_callback(self.sql.append)
        nodes = [node for node in TREE.body
                 if isinstance(node, ast.FunctionDef) and node.name in NAMES]
        self.assertEqual(len(nodes), 2)
        self.namespace = {"log": logging.getLogger(__name__), "db_conn": self.connect}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), self.namespace)
        self.allowed = self.namespace["_legacy_account_mutation_allowed"]

    @contextlib.contextmanager
    def connect(self):
        yield self.conn

    def test_existing_database_needs_no_migration_or_write(self):
        self.assertTrue(self.allowed("legacy"))
        self.assertTrue(all(s.lstrip().upper().startswith("SELECT") for s in self.sql))
        self.assertFalse(self.conn.in_transaction)

    def test_each_ownership_table_protects_only_its_accounts(self):
        for table in ("retail_master_ownership", "retail_ssh_ownership"):
            with self.conn:
                self.conn.execute(f"CREATE TABLE {table}(username TEXT)")
                self.conn.execute(f"INSERT INTO {table} VALUES ('Retail_One')")
            self.assertFalse(self.allowed("RETAIL_ONE"))
            self.assertTrue(self.allowed("ordinary"))

    def test_existing_retail_reservation_is_protected_without_new_lock(self):
        with self.conn:
            self.conn.execute("CREATE TABLE nvl_shared_account_fence(username_key TEXT, actor TEXT)")
            self.conn.executemany("INSERT INTO nvl_shared_account_fence VALUES (?,?)",
                                  [("reserved","retail"),("old","legacy")])
        self.sql.clear()
        self.assertFalse(self.allowed("Reserved"))
        self.assertTrue(self.allowed("old"))
        self.assertTrue(self.allowed("other"))
        self.assertTrue(all(s.lstrip().upper().startswith("SELECT") for s in self.sql))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM nvl_shared_account_fence").fetchone()[0], 2)

    def test_optional_schema_does_not_block_unrelated_accounts(self):
        with self.conn:
            self.conn.execute("CREATE TABLE retail_ssh_ownership(username TEXT)")
        self.assertTrue(self.allowed("ordinary"))

    def test_corrupt_schema_denies_only_requested_operation_and_logs(self):
        with self.conn:
            self.conn.execute("CREATE TABLE retail_master_ownership(broken TEXT)")
        with self.assertLogs(level="ERROR"):
            self.assertFalse(self.allowed("ordinary"))
        self.assertFalse(self.conn.in_transaction)

    def test_manual_marzban_routes_use_single_guard(self):
        text = SOURCE.read_text(encoding="utf-8")
        for marker in ("mza_resetyes_", "mza_renewyes_", "mza_addvolyes_",
                       'v2rnyes", "v2rn_emergency_yes', "v2act_ul_", "v2act_lim_",
                       'v2addvol_conf_yes", "v2addvol_emergency_yes', "v2decvol_conf_yes"):
            # Only inspect confirmation/action branches, not menu callbacks.
            if marker == "mza_resetyes_" or marker == "mza_renewyes_" or marker == "mza_addvolyes_":
                start = text.index("    elif d.startswith('" + marker + "'):")
            elif marker in ("v2act_ul_", "v2act_lim_"):
                start = text.index('    elif d.startswith("' + marker + '"):')
            elif marker == "v2decvol_conf_yes":
                start = text.index('    elif d == "v2decvol_conf_yes"')
            else:
                start = text.index('    elif d in ("' + marker + '"):' )
            end = text.index("\n    elif ", start + 1)
            block = text[start:end]
            self.assertEqual(block.count("await asyncio.to_thread(_legacy_account_mutation_allowed,"), 1)
        delete = next(n for n in TREE.body if isinstance(n, ast.AsyncFunctionDef)
                      and n.name == "_delete_marzban_user_consistent")
        self.assertIn("_legacy_account_mutation_allowed", ast.unparse(delete.body[1]))
        self.assertNotIn("guard.mark_dispatched()", text)
        self.assertNotIn("guard.verify_user(", text)


    def test_manual_ssh_routes_and_seat_changes_check_ownership(self):
        text = SOURCE.read_text(encoding="utf-8")
        for marker in ('    elif d.startswith("udelconf_yes_"):', 
                       '    elif d.startswith("uact_tg_"):',
                       '    elif d == "pwconf_yes":',
                       '    elif d in ("rnyes", "rnyes_emergency"):'):
            start = text.index(marker)
            end = text.index("\n    elif ", start + 1)
            block = text[start:end]
            self.assertEqual(block.count("await asyncio.to_thread(_legacy_account_mutation_allowed,"), 1)
        for name in ("_apply_user_limit_increase", "_apply_user_limit_decrease"):
            fn = next(n for n in TREE.body if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
            self.assertIn("_legacy_account_mutation_allowed", ast.unparse(fn))


if __name__ == "__main__":
    unittest.main()
