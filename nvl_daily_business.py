"""NVL Daily Business Report: immutable wallet/cash event ledger and Telegram digest.

Only transactions occurring AFTER installation are known. Never infer cash inflow
from wallet spending, or direct-admin credit from an actual bank transfer.
Every financial event is inserted in the SAME SQLite transaction as its source.
No Telegram APIs, network I/O, or existing balance/pricing policies here.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from html import escape
import sqlite3
import re
import uuid
from zoneinfo import ZoneInfo

TEHRAN = ZoneInfo("Asia/Tehran")
UTC = timezone.utc
TYPES = frozenset({
    "AGENT_CREATED", "BANK_TOPUP", "MANUAL_TOPUP", "PARTNER_TRANSFER",
    "PURCHASE", "PURCHASE_REFUND", "MANUAL_DEDUCT", "SIGNUP_REFUND",
    "REFERRAL_COMMISSION", "AGENT_CASHBACK", "WITHDRAWABLE_TRANSFER",
    "WITHDRAWAL_REQUEST", "WITHDRAWAL_PAID", "WITHDRAWAL_CANCELLED",
})


def _utc(value=None):
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        raise ValueError("timezone-aware datetime required")
    return value.astimezone(UTC)


def _ts(value=None):
    return _utc(value).isoformat(timespec="microseconds")


def install_schema(conn: sqlite3.Connection, *, now=None):
    """Idempotent schema; ledger starts NOW, never guesses historic activity."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS nvl_business_events (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          event_key TEXT NOT NULL UNIQUE,
          kind TEXT NOT NULL,
          agent_id INTEGER,
          amount_toman REAL NOT NULL DEFAULT 0,
          card_owner_agent_id INTEGER,
          occurred_at_utc TEXT NOT NULL
        )
    """)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(nvl_business_events)")}
    for name, spec in (("service_type", "TEXT"), ("operation", "TEXT"), ("source_agent_id", "INTEGER")):
        if name not in columns:
            conn.execute(f"ALTER TABLE nvl_business_events ADD COLUMN {name} {spec}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_business_agent_time ON nvl_business_events(agent_id, occurred_at_utc)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_business_commission_source ON nvl_business_events(agent_id, source_agent_id, occurred_at_utc)")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_nvl_business_events_time
        ON nvl_business_events (occurred_at_utc, kind)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS nvl_business_metadata (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS nvl_business_report_deliveries (
          report_day TEXT PRIMARY KEY,
          status TEXT NOT NULL,
          claimed_at_utc TEXT NOT NULL,
          completed_at_utc TEXT,
          telegram_message_id INTEGER,
          error_kind TEXT
        )
    """)
    conn.execute(
        "INSERT OR IGNORE INTO nvl_business_metadata(key,value) "
        "VALUES('started_at_utc',?)", (_ts(now),)
    )
    conn.execute("INSERT OR IGNORE INTO nvl_business_metadata(key,value) VALUES('team_detail_started_at_utc',?)", (_ts(now),))


def record_event(conn, *, kind, agent_id=None, amount=0,
                 source_key=None, card_owner_agent_id=None, now=None,
                 service_type=None, operation=None, source_agent_id=None):
    if kind not in TYPES:
        raise ValueError("unknown business event")
    value = Decimal(str(amount))
    if not value.is_finite() or value < 0:
        raise ValueError("invalid business amount")
    if service_type not in (None, "ssh", "v2ray", "v2ray_vol") or operation not in (None, "create", "renew", "add_seat", "add_volume"):
        raise ValueError("invalid purchase classification")
    key = source_key or f"{kind}:{uuid.uuid4().hex}"
    return conn.execute(
        "INSERT OR IGNORE INTO nvl_business_events"
        "(event_key,kind,agent_id,amount_toman,card_owner_agent_id,occurred_at_utc,service_type,operation,source_agent_id)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (key, kind, agent_id, float(value), card_owner_agent_id, _ts(now), service_type, operation, source_agent_id),
    ).rowcount


def charge_purchase(conn, agent_id, amount, *, service_type=None, operation=None):
    """Use at existing wallet debit sites; debit and ledger are atomic."""
    if conn.execute(
        "UPDATE agents SET balance = balance - ? WHERE id=?",
        (amount, agent_id),
    ).rowcount != 1:
        raise ValueError("agent not found for purchase")
    if Decimal(str(amount)) > 0:
        record_event(conn, kind="PURCHASE", agent_id=agent_id, amount=amount,
                     service_type=service_type, operation=operation)


def refund_purchase(conn, agent_id, amount):
    """Use at existing wallet refund sites, preserving refund accounting."""
    if conn.execute(
        "UPDATE agents SET balance = balance + ? WHERE id=?",
        (amount, agent_id),
    ).rowcount != 1:
        raise ValueError("agent not found for refund")
    if Decimal(str(amount)) > 0:
        record_event(conn, kind="PURCHASE_REFUND", agent_id=agent_id, amount=amount)


def summarize_direct_team(conn, parent_id, period="all", *, now=None):
    """Read only, current direct children; historical unknown details stay unknown."""
    if type(parent_id) is not int or parent_id <= 0 or period not in ("today", "7d", "30d", "all"):
        raise ValueError("invalid team report scope")
    instant = _utc(now)
    day = instant.astimezone(TEHRAN).date()
    start = None if period == "all" else _bounds(day - timedelta(days={"today":0,"7d":6,"30d":29}[period]))[0]
    stop = _ts(instant)
    lower = _ts(start) if start else ""
    # Keep temporary, unactivated signup accounts out of the reseller network.
    application_columns = {r[1] for r in conn.execute("PRAGMA table_info(agent_applications)")}
    exclusion = (" AND NOT EXISTS (SELECT 1 FROM agent_applications r "
                 "WHERE r.agent_id=agents.id AND r.prepaid=1 AND r.activated_at IS NULL)"
                 if "prepaid" in application_columns else "")
    children = conn.execute(
        "SELECT id,name,username,COALESCE(lifetime_accounts_sold,0) FROM agents "
        "WHERE parent_id=? AND id<>?" + exclusion + " ORDER BY id", (parent_id,parent_id)).fetchall()
    rows = {aid: dict(id=aid, name=name, username=username, lifetime=lifetime, created=0,
                      renewed=0, extras=0, ssh=0, v2ray=0, gross=0, refunds=0,
                      commission=0, unclassified=0) for aid,name,username,lifetime in children}
    # A cached username is display-only, never a link or an identity proof.
    profile_columns = {r[1] for r in conn.execute("PRAGMA table_info(agent_telegram_profiles)")}
    agent_columns = {r[1] for r in conn.execute("PRAGMA table_info(agents)")}
    if "telegram_id" in agent_columns and "telegram_username" in profile_columns:
        active_only = (" AND NOT EXISTS (SELECT 1 FROM agent_applications r "
                       "WHERE r.agent_id=a.id AND r.activated_at IS NULL)"
                       if "activated_at" in application_columns else "")
        for aid, handle in conn.execute(
                "SELECT a.id,p.telegram_username FROM agents a JOIN agent_telegram_profiles p "
                "ON p.telegram_id=a.telegram_id WHERE a.parent_id=? AND a.id<>? AND a.telegram_id>0"
                + active_only,(parent_id,parent_id)):
            if aid in rows and isinstance(handle,str) and re.fullmatch(r"[A-Za-z0-9_]{1,32}",handle):
                rows[aid]["telegram_username"] = handle
    for aid,kind,service,op,amount,count in conn.execute(
        "SELECT e.agent_id,e.kind,e.service_type,e.operation,SUM(e.amount_toman),COUNT(*) "
        "FROM nvl_business_events e JOIN agents a ON a.id=e.agent_id "
        "WHERE a.parent_id=? AND a.id<>? AND e.kind IN ('PURCHASE','PURCHASE_REFUND') "
        "AND e.occurred_at_utc>=? AND e.occurred_at_utc<? "
        "GROUP BY e.agent_id,e.kind,e.service_type,e.operation",
        (parent_id,parent_id,lower,stop)):
        row = rows.get(aid)
        if row is None:
            continue
        if kind == "PURCHASE_REFUND":
            row["refunds"] += amount
            continue
        row["gross"] += amount
        if op == "create":
            row["created"] += count
            if service == "ssh":
                row["ssh"] += count
            elif service in ("v2ray","v2ray_vol"):
                row["v2ray"] += count
        elif op == "renew":
            row["renewed"] += count
        elif op in ("add_seat","add_volume"):
            row["extras"] += count
        else:
            row["unclassified"] += count
    for aid,amount in conn.execute(
        "SELECT e.source_agent_id,SUM(e.amount_toman) FROM nvl_business_events e "
        "JOIN agents a ON a.id=e.source_agent_id "
        "WHERE e.kind='REFERRAL_COMMISSION' AND e.agent_id=? AND a.parent_id=? "
        "AND a.id<>? AND e.occurred_at_utc>=? AND e.occurred_at_utc<? GROUP BY e.source_agent_id",
        (parent_id,parent_id,parent_id,lower,stop)):
        if aid in rows:
            rows[aid]["commission"] = amount
    meta = dict(conn.execute("SELECT key,value FROM nvl_business_metadata WHERE key IN "
                             "('started_at_utc','team_detail_started_at_utc')"))
    unattributed = conn.execute(
        "SELECT COALESCE(SUM(amount_toman),0) FROM nvl_business_events WHERE kind='REFERRAL_COMMISSION' "
        "AND agent_id=? AND source_agent_id IS NULL AND occurred_at_utc>=? AND occurred_at_utc<?",
        (parent_id,lower,stop)).fetchone()[0]
    for row in rows.values():
        row["net"] = row["gross"] - row["refunds"]
    return dict(rows=list(rows.values()), period=period, ledger_since=meta.get("started_at_utc"),
                detail_since=meta.get("team_detail_started_at_utc"), unattributed_commission=unattributed)


TEAM_PERIODS = (("today", "امروز"), ("7d", "۷ روز"), ("30d", "۳۰ روز"), ("all", "کل"))
TEAM_LABELS = dict(TEAM_PERIODS)


def render_direct_team(report, *, view="overview", page=1, child_id=None, card_allowed=False, contact=None):
    """Pure presentation: never trust a callback's child ID outside scoped rows."""
    period = report["period"]
    if period not in TEAM_LABELS or view not in ("home", "overview", "list", "detail"):
        raise ValueError("invalid team view")
    members = report["rows"]
    def name(row):
        return " ".join(str(row["name"] or "—").split())[:64] or "—"
    def total(key):
        return sum(row[key] for row in members)
    def cash(value):
        return _money(value) + " تومان"
    def date_label(value):
        return datetime.fromisoformat(value).astimezone(TEHRAN).strftime("%Y-%m-%d") if value else "نامشخص"
    filters = [[(("✓ " if key == period else "") + label, f"mysubs_{key}_1")
                for key, label in TEAM_PERIODS]]
    home = [("🔙 شبکه نمایندگان", "nav:agent_team")]
    if view == "home":
        text = ("🤝 <b>شبکه نمایندگان</b>\n\n"
                f"نمایندگان مستقیم: <b>{len(members):,} نفر</b>\n"
                f"شمارنده تاریخی فروش: <b>{total('lifetime'):,}</b>\n\n"
                "مدیریت زیرمجموعه‌ها و مشاهده عملکرد فروش.")
        keys = [[("📊 گزارش فروش", "mysubs_30d_1")],
                [("👥 فهرست زیرمجموعه‌ها", "team_list_all_1")]]
        if card_allowed:
            keys.append([("💳 کارت اختصاصی", "nav:agent_card")])
        keys.extend([[("➕ دعوت نماینده", "join:invite")],
                     [("🏠 منوی اصلی", "uact_back_to_menu")]])
        return text, keys
    if view == "detail":
        row = next((row for row in members if row["id"] == child_id), None)
        if row is None:
            return "⛔️ این نماینده در زیرمجموعه مستقیم شما نیست.", [home]
        lines = [f"👤 <b>{escape(name(row))}</b> | {TEAM_LABELS[period]}"]
        contact_keys = []
        if contact is not None:
            # Only the handler's fresh, scoped Telegram observation can create links.
            handle = contact.get("username")
            url = contact.get("url")
            safe_handle = isinstance(handle,str) and bool(re.fullmatch(r"[A-Za-z0-9_]{1,32}",handle))
            safe_url = isinstance(url,str) and bool(
                re.fullmatch(r"tg://user\?id=[1-9][0-9]{0,15}",url) or
                (safe_handle and url == "https://t.me/" + handle))
            if safe_url:
                label = "@" + handle if safe_handle else "مشاهده پروفایل تلگرام"
                lines.append(f'تلگرام: <a href="{escape(url,quote=True)}">{escape(label)}</a>')
                contact_keys.append([("💬 ارتباط مستقیم در تلگرام",url)])
                lines.append("ارتباط تابع تنظیمات حریم خصوصی تلگرام است.")
            elif contact.get("status") == "privacy":
                lines.append("تلگرام: نام کاربری عمومی ندارد؛ ارتباط مستقیم محدود است.")
            elif contact.get("status") == "unavailable":
                lines.append("تلگرام: تأیید هویت فعلاً ممکن نیست.")
                contact_keys.append([("🔄 بررسی دوباره تلگرام", f"team_detail_{period}_{page}_{row['id']}")])
            else:
                lines.append("تلگرام: هنوز امکان ارتباط مستقیم فراهم نیست.")
        lines.extend(["", "<b>فروش اولیه ثبت‌شده</b>",
                 f"کل: {row['created']:,} | SSH: {row['ssh']:,} | V2Ray: {row['v2ray']:,}",
                 f"تمدید: {row['renewed']:,} | افزایش حجم/کاربر: {row['extras']:,}",
                 "", "<b>عملکرد مالی</b>",
                 f"خرید ناخالص: {cash(row['gross'])}", f"بازگشت اعتبار: {cash(row['refunds'])}",
                 f"خالص خرید: <b>{cash(row['net'])}</b>",
                 f"پورسانت منتسب: {cash(row['commission'])}"])
        if period == "all":
            lines.append(f"شمارنده تاریخی فروش: {row['lifetime']:,}")
        if row["unclassified"]:
            lines.append(f"خرید بدون تفکیک قدیمی: {row['unclassified']:,}")
        lines.extend(["", f"دفتر مالی از: {date_label(report['ledger_since'])}",
                      f"تفکیک جدید از: {date_label(report['detail_since'])}",
                      "خرید ثبت‌شده در NVL؛ نه درآمد خرده‌فروشی."])
        return "\n".join(lines), contact_keys + [[("🔙 فهرست زیرمجموعه‌ها", f"team_list_{period}_{page}")], home]
    if view == "overview":
        lines = [f"📊 <b>گزارش شبکه | {TEAM_LABELS[period]}</b>", "",
                 f"نمایندگان مستقیم: <b>{len(members):,}</b>",
                 f"خالص خرید: <b>{cash(total('net'))}</b>",
                 f"پورسانت منتسب: {cash(total('commission'))}", "",
                 f"فروش اولیه ثبت‌شده: <b>{total('created'):,}</b>",
                 f"SSH: {total('ssh'):,} | V2Ray: {total('v2ray'):,}",
                 f"تمدید: {total('renewed'):,} | افزایش حجم/کاربر: {total('extras'):,}",
                 f"بازگشت اعتبار: {cash(total('refunds'))}"]
        if period == "all":
            lines.append(f"شمارنده تاریخی فروش: {total('lifetime'):,}")
        if total("unclassified"):
            lines.append(f"خرید بدون تفکیک قدیمی: {total('unclassified'):,}")
        if report["unattributed_commission"]:
            lines.append(f"پورسانت قدیمی بدون منشأ: {cash(report['unattributed_commission'])}")
        lines.extend(["", f"دفتر مالی از: {date_label(report['ledger_since'])}",
                      f"تفکیک جدید از: {date_label(report['detail_since'])}",
                      "خرید ثبت‌شده در NVL؛ نه درآمد خرده‌فروشی."])
        return "\n".join(lines), filters + [[("👥 جزئیات زیرمجموعه‌ها", f"team_list_{period}_1")], home]
    # Compact list: detail buttons carry only ID, period and page, never amounts.
    total_pages = max(1, (len(members) + 4) // 5)
    page = max(1, min(page, total_pages))
    lines = [f"👥 <b>زیرمجموعه‌های مستقیم | {TEAM_LABELS[period]}</b>",
             f"{len(members):,} نفر · صفحه {page} از {total_pages}",
             "برای ارتباط مستقیم، جزئیات نماینده را باز کنید."]
    keys = []
    for row in members[(page-1)*5:page*5]:
        lines.extend(["", f"<b>{escape(name(row))}</b>"])
        handle = row.get("telegram_username")
        if isinstance(handle,str) and re.fullmatch(r"[A-Za-z0-9_]{1,32}",handle):
            lines.append(f"تلگرام (آخرین مشاهده): <code>@{escape(handle)}</code>")
        lines.append(f"فروش ثبت‌شده: {row['created']:,} | خالص خرید: {cash(row['net'])}")
        keys.append([(name(row), f"team_detail_{period}_{page}_{row['id']}")])
    if not members:
        lines.append("\nهنوز زیرمجموعه مستقیمی ثبت نشده است.")
    nav = []
    if page > 1:
        nav.append(("◀️ قبلی", f"team_list_{period}_{page-1}"))
    if page < total_pages:
        nav.append(("بعدی ▶️", f"team_list_{period}_{page+1}"))
    if nav:
        keys.append(nav)
    keys.extend([[("📊 گزارش شبکه", f"mysubs_{period}_1")], home])
    return "\n".join(lines), keys


def _bounds(day):
    chosen = date.fromisoformat(str(day))
    start = datetime.combine(chosen, time.min, tzinfo=TEHRAN).astimezone(UTC)
    stop = datetime.combine(chosen + timedelta(days=1), time.min,
                            tzinfo=TEHRAN).astimezone(UTC)
    return start, stop


def _money(value):
    return f"{int(Decimal(str(value)).quantize(Decimal('1'))):,}"


def summarize(conn, day, *, now=None):
    """Precisely ONE Tehran calendar day, or today's elapsed period for preview."""
    start, stop = _bounds(day)
    cutoff = min(stop, _utc(now)) if now is not None else stop
    raw = conn.execute(
        "SELECT kind,agent_id,amount_toman,card_owner_agent_id "
        "FROM nvl_business_events WHERE occurred_at_utc>=? AND occurred_at_utc<?",
        (_ts(start), _ts(cutoff)),
    ).fetchall()
    total = {key: Decimal("0") for key in TYPES}
    counts = {key: 0 for key in TYPES}
    buyers, topuppers = set(), set()
    central_bank = partner_bank = Decimal("0")
    signup_central_refunds = signup_partner_refunds = Decimal("0")
    for kind, agent_id, amount, card_owner in raw:
        value = Decimal(str(amount))
        total[kind] += value
        counts[kind] += 1
        if kind == "PURCHASE" and agent_id:
            buyers.add(agent_id)
        if kind in ("BANK_TOPUP", "MANUAL_TOPUP", "PARTNER_TRANSFER") and agent_id:
            topuppers.add(agent_id)
        if kind == "BANK_TOPUP":
            if card_owner is None:
                central_bank += value
            else:
                partner_bank += value
        elif kind == "PARTNER_TRANSFER":
            partner_bank += value
        elif kind == "SIGNUP_REFUND":
            if card_owner is None:
                signup_central_refunds += value
            else:
                signup_partner_refunds += value
    started = conn.execute(
        "SELECT value FROM nvl_business_metadata WHERE key='started_at_utc'"
    ).fetchone()
    if started is None:
        raise RuntimeError("business ledger is not installed")
    started_at = datetime.fromisoformat(started[0])
    return {
        "day": str(day), "start_utc": start, "started_at_utc": started_at,
        "partial": started_at > start, "counts": counts,
        "totals": total, "buyers": len(buyers),
        "topuppers": len(topuppers), "central_bank": central_bank,
        "partner_bank": partner_bank,
        "signup_central_refunds": signup_central_refunds,
        "signup_partner_refunds": signup_partner_refunds,
        "wallet_topups": total["BANK_TOPUP"] + total["MANUAL_TOPUP"] + total["PARTNER_TRANSFER"],
        "net_purchases": total["PURCHASE"] - total["PURCHASE_REFUND"],
    }


def render_report(summary, *, previous=None, label=None, preview=False):
    day = escape(label or summary["day"])
    tag = "تا این لحظه" if preview else "روز بسته‌شده"
    partial = (
        "⚠️ <b>داده‌های ناقص:</b> ثبت مالی از میانه این روز شروع شده است.\n"
        if summary["partial"] else ""
    )
    counts, totals = summary["counts"], summary["totals"]
    rows = [
        "📊 <b>NVL | گزارش عملکرد روزانه</b>",
        f"📅 {day} | {tag} | Asia/Tehran",
        "🕛 بازه: ۰۰:۰۰ تا ۲۴:۰۰" if not preview else "🕛 بازه: امروز تا زمان درخواست",
        "",
        partial.rstrip(),
        "👥 <b>نمایندگان</b>",
        f"• نماینده جدید: <b>{counts['AGENT_CREATED']:,}</b>",
        f"• نماینده خریدار: <b>{summary['buyers']:,}</b>",
        f"• نماینده شارژکننده: <b>{summary['topuppers']:,}</b>",
        "",
        "🛒 <b>خرید با اعتبار کیف پول</b>",
        f"• تعداد عملیات خرید/تمدید: <b>{counts['PURCHASE']:,}</b>",
        f"• مبلغ ناخالص خرید: <b>{_money(totals['PURCHASE'])}</b> تومان",
        f"• بازگشت اعتبار خرید: <b>{_money(totals['PURCHASE_REFUND'])}</b> تومان",
        f"• خالص مصرف اعتبار: <b>{_money(summary['net_purchases'])}</b> تومان",
        "",
        "💳 <b>افزایش اعتبار نمایندگان</b>",
        f"• واریزی بانکی تأییدشده: <b>{_money(totals['BANK_TOPUP'])}</b> تومان",
        f"• شارژ دستی مدیر (غیرنقدی/نامشخص): <b>{_money(totals['MANUAL_TOPUP'])}</b> تومان",
        f"• انتقال اعتبار نمایندگان (بدون ایجاد اعتبار جدید): <b>{_money(totals.get('PARTNER_TRANSFER', 0))}</b> تومان",
        f"• مجموع شارژ کیف پول: <b>{_money(summary['wallet_topups'])}</b> تومان",
        "",
        "🏦 <b>تفکیک وجوه بانکی</b>",
        f"• حساب مرکزی NVL: <b>{_money(summary['central_bank'])}</b> تومان",
        f"• کارت اختصاصی نمایندگان: <b>{_money(summary['partner_bank'])}</b> تومان",
        "• خرید از کیف پول، دوباره به ورودی پول اضافه نشده است.",
    ]
    if totals.get("SIGNUP_REFUND", 0):
        rows.extend(["", "↩️ <b>بازپرداخت ثبت‌نام</b>",
                     f"• مرکزی: {_money(summary['signup_central_refunds'])} تومان",
                     f"• کارت نمایندگان: {_money(summary['signup_partner_refunds'])} تومان"])
    if previous is not None and not preview and not summary["partial"]:
        last = previous["net_purchases"]
        if not previous["partial"]:
            delta = summary["net_purchases"] - last
            direction = "⬆️" if delta > 0 else ("⬇️" if delta < 0 else "➡️")
            percent = (
                f"{abs(delta / last * 100):.1f}٪"
                if last != 0 else ("جدید" if delta else "بدون تغییر")
            )
            rows.extend(["", f"📈 تغییر خالص خرید نسبت به دیروز: {direction} {percent}"])
    rows.extend(["", "ℹ️ مبالغ فروش مستقیم مدیر بدون ثبت دریافت وجه، در گردش کیف پول نمایندگان منظور نشده‌اند."])
    return "\n".join(rows).replace("\n\n\n", "\n\n")


def _rich_table(rows):
    """Telegram Bot API 10.3 compact two-column InputRichBlockTable."""
    return {
        "type": "table", "is_compact": True,
        "cells": [
            [
                {"text": str(label)},
                {"text": {"type": "bold", "text": str(value)}},
            ]
            for label, value in rows
        ],
    }


def render_rich_report(summary, *, previous=None, label=None, preview=False):
    """Compact RTL Rich Message, shared by private preview and scheduled digest.

    Only renders a precomputed summary; no database access or financial mutation.
    Critical partial-day warning is outside the collapsed details block.
    """
    counts, totals = summary["counts"], summary["totals"]
    day = str(label or summary["day"])
    period = "امروز تا این لحظه" if preview else "روز بسته‌شده"
    overview = [
        ("👥 نماینده خریدار", f"{summary['buyers']:,} نفر"),
        ("🆕 نماینده جدید", f"{counts['AGENT_CREATED']:,} نفر"),
        ("🛒 خرید و تمدید", f"{counts['PURCHASE']:,} مورد"),
        ("💳 شارژ کیف پول", f"{_money(summary['wallet_topups'])} تومان"),
        ("📦 خالص مصرف اعتبار", f"{_money(summary['net_purchases'])} تومان"),
        ("🏦 ورودی بانکی مرکزی", f"{_money(summary['central_bank'])} تومان"),
    ]
    details = [
        ("نماینده شارژکننده", f"{summary['topuppers']:,} نفر"),
        ("مبلغ ناخالص خرید", f"{_money(totals['PURCHASE'])} تومان"),
        ("بازگشت اعتبار خرید", f"{_money(totals['PURCHASE_REFUND'])} تومان"),
        ("واریز بانکی تأییدشده", f"{_money(totals['BANK_TOPUP'])} تومان"),
        ("شارژ دستی مدیر", f"{_money(totals['MANUAL_TOPUP'])} تومان"),
        ("واریز به کارت نمایندگان", f"{_money(summary['partner_bank'])} تومان"),
    ]
    # Older summary payloads have no transfer dimension. Preserve their table contract.
    if "PARTNER_TRANSFER" in totals:
        details.insert(-1, ("انتقال اعتبار نمایندگان", f"{_money(totals['PARTNER_TRANSFER'])} تومان"))
    if totals.get("SIGNUP_REFUND", 0):
        details.extend([("بازپرداخت ثبت‌نام مرکزی", f"{_money(summary['signup_central_refunds'])} تومان"),
                        ("بازپرداخت ثبت‌نام از کارت نمایندگان", f"{_money(summary['signup_partner_refunds'])} تومان")])
    blocks = [
        {"type": "heading", "size": 3, "text": "📊 NVL | گزارش مالی روزانه"},
        {"type": "paragraph", "text": f"📅 {day} · {period} · تهران"},
    ]
    if summary["partial"]:
        blocks.append({
            "type": "paragraph",
            "text": "⚠️ داده‌های ناقص: ثبت رویدادها از میانه این روز شروع شده است.",
        })
    blocks.append(_rich_table(overview))
    if previous is not None and not preview and not summary["partial"] and not previous["partial"]:
        last = previous["net_purchases"]
        delta = summary["net_purchases"] - last
        direction = "⬆️" if delta > 0 else ("⬇️" if delta < 0 else "➡️")
        percent = (
            f"{abs(delta / last * 100):.1f}٪"
            if last != 0 else ("جدید" if delta else "بدون تغییر")
        )
        blocks.append({
            "type": "paragraph",
            "text": f"📈 خالص خرید نسبت به دیروز: {direction} {percent}",
        })
    blocks.append({
        "type": "details",
        "summary": "🔎 جزئیات مالی و توضیحات",
        "blocks": [
            _rich_table(details),
            {
                "type": "paragraph",
                "text": (
                    "واریز به کارت نمایندگان، ورودی حساب مرکزی نیست. انتقال اعتبار نمایندگان اعتبار جدید ایجاد نمی‌کند. "
                    "شارژ دستی الزاماً دریافت وجه نقدی نیست. "
                    "خرید با کیف پول دوباره ورودی نقدی حساب نمی‌شود. "
                    "فروش مستقیم مدیر بدون ثبت دریافت وجه منظور نشده است."
                ),
            },
        ],
    })
    blocks.append({
        "type": "footer",
        "text": "مبالغ به تومان · گزارش روزانه بر اساس رویدادهای ثبت‌شده",
    })
    return {"blocks": blocks, "is_rtl": True, "skip_entity_detection": True}


def claim_due_day(conn, *, now=None, send_time="00:05", max_backlog=7):
    """Claim oldest unsent closed calendar day. INTENT means no auto resend."""
    clock = _utc(now)
    hh, mm = map(int, send_time.split(":"))
    if not 0 <= hh <= 23 or not 0 <= mm <= 59:
        raise ValueError("invalid report time")
    local = clock.astimezone(TEHRAN)
    if local.time() < time(hour=hh, minute=mm):
        return None
    yesterday = local.date() - timedelta(days=1)
    started = conn.execute(
        "SELECT value FROM nvl_business_metadata WHERE key='started_at_utc'"
    ).fetchone()
    if not started:
        return None
    first_day = datetime.fromisoformat(started[0]).astimezone(TEHRAN).date()
    first = max(first_day, yesterday - timedelta(days=max(1, max_backlog) - 1))
    for offset in range((yesterday - first).days + 1):
        day = (first + timedelta(days=offset)).isoformat()
        claimed = conn.execute(
            "INSERT OR IGNORE INTO nvl_business_report_deliveries"
            "(report_day,status,claimed_at_utc) VALUES(?,'INTENT',?)",
            (day, _ts(clock)),
        ).rowcount
        if claimed:
            return day
    return None


def finish_delivery(conn, day, *, message_id=None, error_kind=None, now=None):
    status = "SENT" if message_id is not None else "UNCERTAIN"
    conn.execute(
        "UPDATE nvl_business_report_deliveries SET "
        "status=?,completed_at_utc=?,telegram_message_id=?,error_kind=? "
        "WHERE report_day=? AND status='INTENT'",
        (status, _ts(now), message_id, error_kind, day),
    )
