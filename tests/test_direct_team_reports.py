"""Read-only direct team report, migration and attribution regression tests."""
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

import nvl_daily_business as business


class DirectTeamReportTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.now = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
        self.db.executescript("""
            CREATE TABLE agents(id INTEGER PRIMARY KEY,parent_id INTEGER,
                name TEXT,username TEXT,lifetime_accounts_sold INTEGER,balance REAL);
            INSERT INTO agents VALUES(1,0,'Parent','p',5,1000);
            INSERT INTO agents VALUES(2,1,'Child','c',9,1000);
            INSERT INTO agents VALUES(3,2,'Grandchild','g',4,1000);
            INSERT INTO agents VALUES(4,0,'Other','o',8,1000);
            CREATE TABLE nvl_business_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,event_key TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL,agent_id INTEGER,amount_toman REAL NOT NULL DEFAULT 0,
                card_owner_agent_id INTEGER,occurred_at_utc TEXT NOT NULL);
        """)
        business.install_schema(self.db, now=self.now-timedelta(days=40))
        business.install_schema(self.db, now=self.now)

    def event(self, kind, aid, amount, days=0, **kwargs):
        business.record_event(self.db, kind=kind,agent_id=aid,amount=amount,
                              now=self.now-timedelta(days=days,minutes=1),**kwargs)

    def report(self, period="all"):
        return business.summarize_direct_team(self.db,1,period,now=self.now)

    def test_scope_and_classification(self):
        self.event("PURCHASE",2,100,service_type="ssh",operation="create")
        self.event("PURCHASE",2,200,service_type="v2ray_vol",operation="create")
        self.event("PURCHASE",2,50,service_type="ssh",operation="renew")
        self.event("PURCHASE",2,30,service_type="v2ray_vol",operation="add_volume")
        self.event("PURCHASE",2,20)
        self.event("PURCHASE_REFUND",2,10)
        self.event("BANK_TOPUP",2,900)
        self.event("PARTNER_TRANSFER",2,500,card_owner_agent_id=1)
        self.event("PURCHASE",3,999,service_type="ssh",operation="create")
        self.event("PURCHASE",4,999)
        row, = self.report()["rows"]
        self.assertEqual(row["id"],2)
        self.assertEqual((row["created"],row["ssh"],row["v2ray"],row["renewed"],row["extras"],row["unclassified"]),(2,1,1,1,1,1))
        self.assertEqual((row["gross"],row["refunds"],row["net"],row["lifetime"]),(400,10,390,9))

    def test_periods_and_tehran_day(self):
        for days in (0,1,6,7,29,30):
            self.event("PURCHASE",2,10,days,service_type="ssh",operation="create")
        for period,count in (("today",1),("7d",3),("30d",5),("all",6)):
            self.assertEqual(self.report(period)["rows"][0]["created"],count)
        boundary = datetime(2026,12,12,20,30,tzinfo=timezone.utc)
        business.record_event(self.db,kind="PURCHASE",agent_id=2,amount=10,
                              now=boundary,service_type="ssh",operation="create")
        self.assertEqual(self.report("today")["rows"][0]["created"],2)

    def test_commission_attribution_never_guesses(self):
        self.event("REFERRAL_COMMISSION",1,15,source_agent_id=2)
        self.event("REFERRAL_COMMISSION",1,5,source_agent_id=3)
        self.event("REFERRAL_COMMISSION",1,7)
        self.event("REFERRAL_COMMISSION",2,100,source_agent_id=3)
        report = self.report()
        self.assertEqual(report["rows"][0]["commission"],15)
        self.assertEqual(report["unattributed_commission"],7)
        self.assertIsNotNone(report["detail_since"])

    def test_read_only_and_invalid_scope(self):
        before = self.db.total_changes
        self.report()
        self.assertEqual(self.db.total_changes,before)
        for aid,period in ((0,"all"),(1,"bad"),(True,"all")):
            with self.assertRaises(ValueError):
                business.summarize_direct_team(self.db,aid,period,now=self.now)
        self.assertEqual(business.summarize_direct_team(self.db,4,now=self.now)["rows"],[])

    def test_tagged_charge_atomic_with_ledger(self):
        business.charge_purchase(self.db,2,100,service_type="ssh",operation="create")
        self.assertEqual(self.db.execute("SELECT balance FROM agents WHERE id=2").fetchone()[0],900)
        self.assertEqual(self.db.execute("SELECT service_type,operation FROM nvl_business_events").fetchone(),("ssh","create"))

    def test_network_hub_hides_card_without_permission(self):
        report = self.report()
        text, keys = business.render_direct_team(report, view="home")
        callbacks = {cb for group in keys for _,cb in group}
        self.assertIn("mysubs_30d_1", callbacks)
        self.assertIn("join:invite", callbacks)
        self.assertNotIn("nav:agent_card", callbacks)
        _, keys = business.render_direct_team(report, view="home", card_allowed=True)
        self.assertIn("nav:agent_card", {cb for group in keys for _,cb in group})

    def test_detail_rejects_non_direct_members_and_escapes_names(self):
        self.db.execute("UPDATE agents SET name='<Child & test>' WHERE id=2")
        report = self.report()
        text, keys = business.render_direct_team(report,view="detail",child_id=2,page=1)
        self.assertIn("&lt;Child &amp; test&gt;", text)
        self.assertIn("team_list_all_1", {cb for group in keys for _,cb in group})
        for aid in (1,3,4,999):
            text, keys = business.render_direct_team(report,view="detail",child_id=aid)
            self.assertIn("نیست", text)
            self.assertEqual(keys, [[("🔙 شبکه نمایندگان","nav:agent_team")]])

    def test_paginated_list_and_overview(self):
        for aid in range(10,17):
            self.db.execute("INSERT INTO agents VALUES(?,1,?,?,0,0)", (aid, f"Agent {aid}",f"u{aid}"))
        report = self.report("30d")
        text, keys = business.render_direct_team(report,view="overview")
        self.assertIn("team_list_30d_1", {cb for group in keys for _,cb in group})
        text, keys = business.render_direct_team(report,view="list",page=999)
        callbacks = {cb for group in keys for _,cb in group}
        self.assertIn("team_list_30d_1", callbacks)
        self.assertIn("team_detail_30d_2_16", callbacks)
        self.assertNotIn("team_detail_30d_2_2", callbacks)
        self.assertTrue(all(len(cb.encode()) <= 64 for cb in callbacks))


if __name__ == "__main__":
    unittest.main()
