"""Regression coverage for atomic partner receipt settlement."""
import ast
import contextlib
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import nvl_agent_applications
import nvl_daily_business

SOURCE = Path(__file__).resolve().parents[1] / "bot_final_v49-2.py"


class ReceiptSettlementTests(unittest.TestCase):
    @contextlib.contextmanager
    def connect(self):
        with contextlib.closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            yield db

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "db.sqlite")
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE agents(id INTEGER PRIMARY KEY, parent_id INTEGER,
                    name TEXT, telegram_id INTEGER, card_permission INTEGER,
                    balance REAL, emergency_used REAL DEFAULT 0,
                    emergency_request_count INTEGER DEFAULT 0);
                INSERT INTO agents VALUES(1,0,'Parent',101,1,1000,0,0);
                INSERT INTO agents VALUES(2,1,'Child',102,0,50,100,1);
                INSERT INTO agents VALUES(3,0,'Other',103,1,500,0,0);
                CREATE TABLE receipts(id INTEGER PRIMARY KEY, agent_id INTEGER,
                    amount REAL, status TEXT, card_owner_agent_id INTEGER,
                    reviewer_role TEXT, reviewer_id INTEGER);
                INSERT INTO receipts VALUES(1,2,300,'pending',1,NULL,NULL);
                INSERT INTO receipts VALUES(2,2,800,'pending',1,NULL,NULL);
                INSERT INTO receipts VALUES(3,2,200,'pending',NULL,NULL,NULL);
                INSERT INTO receipts VALUES(4,2,100,'pending',2,NULL,NULL);
                INSERT INTO receipts VALUES(5,2,100,'pending',99,NULL,NULL);
            """)
            nvl_daily_business.install_schema(db)
            nvl_agent_applications.install_schema(db)
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        names = {"_db_review_agent_receipt", "_apply_emergency_repayment"}
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        ns = dict(db_conn=self.connect, sqlite3=sqlite3, nvl_daily_business=nvl_daily_business,
                  nvl_agent_applications=nvl_agent_applications)
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), ns)
        self.review = ns["_db_review_agent_receipt"]

    def approve(self, rid=1, amount=300, role="agent", actor=1, uid=101):
        return self.review(rid, 2, amount, approve=True, role=role,
                           actor_aid=actor, actor_uid=uid)[0]

    def balances(self):
        with self.connect() as db:
            return tuple(r[0] for r in db.execute("SELECT balance FROM agents ORDER BY id"))

    def test_transfer_conserves_credit_and_audit(self):
        self.assertEqual(self.approve(), "approved")
        self.assertEqual(self.balances(), (700,350,500))
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT status,reviewer_role,reviewer_id FROM receipts WHERE id=1").fetchone(),
                             ("approved","agent",101))
            self.assertEqual(db.execute("SELECT emergency_used,emergency_request_count FROM agents WHERE id=2").fetchone(), (0,0))
            self.assertEqual(db.execute("SELECT kind,agent_id,amount_toman,card_owner_agent_id FROM nvl_business_events").fetchone(),
                             ("PARTNER_TRANSFER",2,300,1))
            report = nvl_daily_business.summarize(db, datetime.now(nvl_daily_business.TEHRAN).date())
            self.assertEqual(report["partner_bank"],300)
            self.assertEqual(report["central_bank"],0)
            self.assertEqual(report["totals"]["PARTNER_TRANSFER"],300)

    def test_insufficient_credit_even_for_admin(self):
        self.assertEqual(self.approve(), "approved")
        self.assertEqual(self.approve(2,800,role="admin",actor=0,uid=900), "insufficient")
        self.assertEqual(self.balances(), (700,350,500))
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM receipts WHERE id=2").fetchone()[0], "pending")

    def test_central_bank_only_admin(self):
        self.assertEqual(self.approve(3,200), "denied")
        self.assertEqual(self.approve(3,200,role="admin",actor=0,uid=900), "approved")
        self.assertEqual(self.balances(), (1000,250,500))

    def test_wrong_owner_wrong_user_wrong_amount_and_revocation(self):
        self.assertEqual(self.approve(actor=3,uid=103), "denied")
        self.assertEqual(self.approve(uid=103), "denied")
        self.assertEqual(self.approve(amount=1), "invalid")
        with self.connect() as db:
            db.execute("UPDATE agents SET card_permission=0 WHERE id=1")
        self.assertEqual(self.approve(), "denied")
        self.assertEqual(self.approve(role="admin",actor=0,uid=900), "approved")
        self.assertEqual(self.balances(), (700,350,500))

    def test_legacy_self_or_missing_owner_requires_reconciliation(self):
        for rid in (4,5):
            self.assertEqual(self.approve(rid,100,role="admin",actor=0,uid=900), "reconcile")
        self.assertEqual(self.balances(), (1000,50,500))

    def test_concurrent_confirmation_only_once(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(lambda _: self.approve(), range(2)))
        self.assertCountEqual(result, ["approved","reviewed"])
        self.assertEqual(self.balances(), (700,350,500))

    def test_ledger_failure_rolls_back_everything(self):
        with patch.object(nvl_daily_business,"record_event",return_value=0):
            with self.assertRaises(sqlite3.IntegrityError):
                self.approve()
        self.assertEqual(self.balances(), (1000,50,500))
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM receipts WHERE id=1").fetchone()[0], "pending")

    def test_real_receipt_flow_unlocks_prepaid_application_only_after_settlement(self):
        with self.connect() as db:
            db.executescript("""
                ALTER TABLE agents ADD COLUMN username TEXT;
                ALTER TABLE agents ADD COLUMN password TEXT;
                ALTER TABLE agents ADD COLUMN username_prefix TEXT;
                ALTER TABLE agents ADD COLUMN referral_code TEXT;
                UPDATE agents SET username='parent',username_prefix='demo',password='hash' WHERE id=1;
                UPDATE agents SET username='draft',balance=0,emergency_used=0,emergency_request_count=0 WHERE id=2;
                CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE bot_access(telegram_id INTEGER,role TEXT,active INTEGER);
                INSERT INTO bot_access VALUES(900,'super_admin',1);
                INSERT INTO agent_applications(telegram_id,name,phone,parent_id,parent_name,status,created_at,minimum,agent_id,prepaid)
                  VALUES(102,'Child','12345678',1,'Parent','pending',1,300,2,1);
                DELETE FROM receipts WHERE id<>1;
            """)
        store = nvl_agent_applications.Applications(self.connect,"master")
        with self.assertRaises(nvl_agent_applications.Unavailable):
            store.submit(102,1)
        self.assertEqual(self.approve(),"approved")
        self.assertEqual(self.balances(),(700,300,500))
        row = store.submit(102,1)
        self.assertIsNotNone(row["submitted_at"])
        self.assertEqual(store.review(900,1,"approve")["agent_id"],2)
        self.assertEqual(store.activate(102,1,"hash"),(2,"draft"))
        self.assertEqual(self.balances(),(700,300,500))

    def test_rejection_does_not_move_credit(self):
        status, _ = self.review(1,2,None,approve=False,role="agent",actor_aid=1,actor_uid=101)
        self.assertEqual(status,"rejected")
        self.assertEqual(self.approve(),"reviewed")
        self.assertEqual(self.balances(), (1000,50,500))


if __name__ == "__main__":
    unittest.main()
