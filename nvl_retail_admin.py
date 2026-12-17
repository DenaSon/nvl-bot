"""Optional superadmin-only storefront management in the existing NVL bot.

No Legacy state or schema writes. All management operations use the separate
Retail database; the existing superadmin authority is read on every update.
"""
import asyncio
import logging
import time
import secrets
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from html import escape
from io import BytesIO
from pathlib import Path
import sqlite3

from telegram import CopyTextButton, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter, TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

import nvl_retail_bot as retail
import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_changes as changes
import nvl_retail_core_contract as core
import nvl_retail_fulfillment as fulfillment
import nvl_retail_fenced_adapter as names
import nvl_retail_redelivery as redelivery
from nvl_superadmin_access import is_private_superadmin

log = logging.getLogger(__name__)
_PREFIX = "nvlretailadmin:"
_HOME = "<b>🛍 مدیریت فروشگاه NVL</b>\n\nپلن‌ها، تعرفه‌ها، رسیدها و گزارش فروشگاه."
_HELP = "<b>⚙️ تنظیمات فروشگاه</b>\n\nبخش موردنظر را انتخاب کنید. نمونه دستور را کپی، ویرایش و ارسال کنید."
_HELP_SECTIONS = {
    "plans": ("📦 مدیریت پلن‌ها", (
        ("SSH", "مدت (روز)، تعداد کاربر، قیمت (تومان)",
         "/retail add ssh 30 2 100000"),
        ("V2Ray نامحدود", "مدت (روز)، تعداد کاربر، قیمت (تومان)",
         "/retail add v2ray 30 2 100000"),
        ("V2Ray حجمی", "مدت (روز؛ صفر یعنی بدون انقضای زمانی)، حجم (گیگابایت)، قیمت (تومان)",
         "/retail add v2ray_vol 30 50 100000"),
        ("تغییر قیمت", "شناسه پلن فعال، قیمت جدید (تومان)", "/retail price 1 120000"),
        ("توقف فروش", "شناسه پلن فعال", "/retail retire 1"),
    )),
    "changes": ("🔄 تعرفه تمدید و افزایش حجم", (
        ("تمدید SSH", "مدت تمدید (روز)، قیمت (تومان)", "/retail renew ssh 30 100000"),
        ("تمدید V2Ray نامحدود", "مدت تمدید (روز)، قیمت (تومان)", "/retail renew v2ray 30 100000"),
        ("افزایش حجم", "حجم افزوده (گیگابایت)، قیمت (تومان)", "/retail volume 20 100000"),
        ("توقف تعرفه", "شناسه تعرفه فعال", "/retail retire_change 1"),
    )),
    "support": ("💬 راهنما و پشتیبانی", (
        ("تنظیم پشتیبان", "نام کاربری عمومی تلگرام پشتیبان، بدون لینک؛ نمونه را جایگزین کنید.",
         "/retail support @SupportUsername"),
        ("حذف پشتیبان", "غیرفعال‌سازی دکمه تماس مستقیم", "/retail support_off"),
    )),
    "payment": ("💳 تنظیمات پرداخت", (
        ("کارت بانکی", "شماره کارت واقعی (۱۶ رقم)، نام صاحب کارت؛ جای‌نگهدار را حتماً جایگزین کنید.",
         "/retail card شماره‌کارت نام‌صاحب‌کارت"),
    )),
}


def help_screen(section=None):
    if section is None:
        rows = [[InlineKeyboardButton(title, callback_data=_PREFIX+"help:"+key, style="primary")]
                for key, (title, _) in _HELP_SECTIONS.items()]
        rows.append([InlineKeyboardButton("↩️ بازگشت", callback_data=_PREFIX+"home")])
        return _HELP, InlineKeyboardMarkup(rows)
    title, commands = _HELP_SECTIONS[section]
    lines = [f"<b>{escape(title)}</b>", "مقادیر نمونه‌اند؛ پیش از ارسال آن‌ها را متناسب با نیاز خود تغییر دهید."]
    if section == "plans":
        lines.append("نام پلن از مشخصات واقعی به‌صورت خودکار ساخته می‌شود.")
    rows = []
    for label, description, command in commands:
        lines.extend(["", f"<b>{escape(label)}</b>", escape(description),
                      f"<code>{escape(command)}</code>"])
        rows.append([InlineKeyboardButton("📋 کپی "+label, copy_text=CopyTextButton(text=command))])
    rows.append([InlineKeyboardButton("↩️ بازگشت به تنظیمات", callback_data=_PREFIX+"help")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📦 مدیریت اشتراک‌ها", style="primary", callback_data=_PREFIX+"subs:a:a:0:")],
        [InlineKeyboardButton("👥 مدیریت کاربران", style="primary", callback_data=_PREFIX+"users:0")],
        [InlineKeyboardButton("📦 پلن‌های فعال", style="primary", callback_data=_PREFIX+"plans:0")],
        [InlineKeyboardButton("📊 گزارش سفارش‌ها", style="primary", callback_data=_PREFIX+"report")],
        [InlineKeyboardButton("📈 آمار و عملکرد فروش", style="primary", callback_data=_PREFIX+"stats")],
        [InlineKeyboardButton("🧾 رسیدهای در انتظار", style="primary", callback_data=_PREFIX+"receipts")],
        [InlineKeyboardButton("🌐 پروتکل‌ها و ورودی‌ها", style="primary", callback_data=_PREFIX+"inbounds:0")],
        [InlineKeyboardButton("⚠️ سفارش‌های نیازمند بررسی", callback_data=_PREFIX+"holds")],
        [InlineKeyboardButton("📢 ارسال اطلاعیه", callback_data=_PREFIX+"notice")],
        [InlineKeyboardButton("⚙️ تنظیمات فروشگاه", style="primary", callback_data=_PREFIX+"help")],
    ])


_REASONS={
    "BACKEND_UNCERTAIN":"پاسخ نامطمئن مرزبان؛ نیازمند بررسی",
    "VERIFY_FAILED":"مغایرت اطلاعات اشتراک",
    "WORKER_INTERRUPTED":"پردازش متوقف شده",
    "USERNAME_EXISTS":"نام کاربری در مرزبان وجود دارد",
    "INBOUND_UNAVAILABLE":"دریافت ورودی‌های مرزبان ناموفق بود",
    "INBOUND_MISMATCH":"ورودی انتخاب‌شده حذف شده یا نامعتبر است",
    "CREATE_REJECTED":"درخواست ساخت توسط مرزبان رد شد",
    "PROTOCOL_MISMATCH":"پروتکل‌ها یا ورودی‌های اشتراک مغایرت دارند",
    "PREPARATION_FAILED":"رزرو یا آماده‌سازی سفارش ناموفق بود",
}

def held_orders(conn):
    store._check(conn)
    return conn.execute("""SELECT id,operation_id,customer_id,service_type FROM orders
        WHERE fulfillment_state='HOLD' AND checkout_mode='LIVE' AND payment_state='PAID'
        AND service_type IN ('v2ray','v2ray_vol') ORDER BY created_at DESC,id DESC LIMIT 20""").fetchall()


def back():
    return InlineKeyboardMarkup([[InlineKeyboardButton("↩️ بازگشت", callback_data=_PREFIX+"home")]])


def report(conn):
    store._check(conn)
    # Read a consistent snapshot; money is counted once per approved order,
    # never by uploaded receipt count or by the current product price.
    if conn.in_transaction:
        raise RuntimeError("idle report connection required")
    conn.execute("BEGIN")
    try:
        customers=conn.execute("""SELECT COUNT(DISTINCT customer_id) FROM orders
            WHERE checkout_mode='LIVE' AND payment_method='RECEIPT'""").fetchone()[0]
        states=dict(conn.execute("""SELECT state,COUNT(*) FROM orders
            WHERE checkout_mode='LIVE' AND payment_method='RECEIPT' AND payment_state='UNPAID'
            GROUP BY state"""))
        states["RECEIPTS_PENDING"]=conn.execute("""SELECT COUNT(*) FROM bank_receipts r
            JOIN orders o ON o.id=r.order_id WHERE r.state='PENDING'
            AND o.checkout_mode='LIVE' AND o.payment_method='RECEIPT'""").fetchone()[0]
        eligible="""FROM orders o WHERE o.checkout_mode='LIVE'
            AND o.payment_method='RECEIPT' AND o.payment_state='PAID'
            AND o.state='PENDING_PAYMENT' AND o.price_toman>0
            AND EXISTS (SELECT 1 FROM bank_receipts r WHERE r.order_id=o.id
                        AND r.state='APPROVED' AND r.reviewer_id>0)"""
        states["PAID"],states["TOTAL_TOMAN"]=conn.execute(
            "SELECT COUNT(*),COALESCE(SUM(o.price_toman),0) "+eligible).fetchone()
        for phase,count,amount in conn.execute(
                "SELECT o.fulfillment_state,COUNT(*),SUM(o.price_toman) "+eligible+" GROUP BY o.fulfillment_state"):
            states[phase]=count
            states[phase+"_TOMAN"]=amount
        for action,count,amount in conn.execute(
                "SELECT o.action,COUNT(*),SUM(o.price_toman) "+eligible+" GROUP BY o.action"):
            states["ACTION_"+action.upper()]=count
            states["ACTION_"+action.upper()+"_TOMAN"]=amount
        states["PREVIEW"]=conn.execute("SELECT COUNT(*) FROM orders WHERE checkout_mode='PREVIEW'").fetchone()[0]
        conn.commit()
        return customers,states
    except BaseException:
        conn.rollback()
        raise



def storefront_stats(conn, *, now=None):
    """Read-only sales dashboard; only verified LIVE payments count as revenue."""
    store._check(conn)
    if conn.in_transaction:
        raise RuntimeError("idle stats connection required")
    if now is None:
        now = datetime.now(ZoneInfo("Asia/Tehran"))
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("timezone-aware stats time required")
    local_now = now.astimezone(ZoneInfo("Asia/Tehran"))
    local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    local_end = local_start + timedelta(days=1)
    start_utc = local_start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    end_utc = local_end.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    paid = """WITH paid_orders AS (
        SELECT o.*,
            CASE
                WHEN o.payment_method='RECEIPT' THEN (
                    SELECT r.reviewed_at FROM bank_receipts r
                    WHERE r.order_id=o.id AND r.state='APPROVED'
                      AND r.reviewer_id>0 AND r.reviewed_at IS NOT NULL
                    ORDER BY r.id DESC LIMIT 1)
                WHEN o.payment_method='STARS' THEN (
                    SELECT p.created_at FROM payments p
                    JOIN customers c ON c.id=o.customer_id
                    WHERE p.order_id=o.id AND p.disposition='ACCEPTED'
                      AND p.invoice_payload=o.id AND p.telegram_user_id=c.telegram_user_id
                      AND p.amount=o.price_stars AND p.currency='XTR'
                      AND p.created_at IS NOT NULL
                    ORDER BY p.created_at DESC LIMIT 1)
            END AS paid_at
        FROM orders o
        WHERE o.checkout_mode='LIVE' AND o.payment_state='PAID'
          AND o.state='PENDING_PAYMENT'
          AND (
            (o.payment_method='RECEIPT' AND o.price_toman>0 AND EXISTS (
                SELECT 1 FROM bank_receipts r WHERE r.order_id=o.id
                  AND r.state='APPROVED' AND r.reviewer_id>0 AND r.reviewed_at IS NOT NULL))
            OR
            (o.payment_method='STARS' AND o.price_stars>0 AND EXISTS (
                SELECT 1 FROM payments p
                JOIN customers c ON c.id=o.customer_id
                WHERE p.order_id=o.id AND p.disposition='ACCEPTED'
                  AND p.invoice_payload=o.id AND p.telegram_user_id=c.telegram_user_id
                  AND p.amount=o.price_stars AND p.currency='XTR'
                  AND p.created_at IS NOT NULL))
          )
    )"""
    keys = (
        "PAID_ORDERS_TOTAL", "BUYERS_TOTAL", "PAID_ORDERS_TODAY", "BUYERS_TODAY",
        "RECEIPT_ORDERS_TOTAL", "RECEIPT_ORDERS_TODAY",
        "RECEIPT_TOMAN_TOTAL", "RECEIPT_TOMAN_TODAY",
        "STARS_ORDERS_TOTAL", "STARS_ORDERS_TODAY",
        "STARS_TOTAL", "STARS_TODAY", "DELIVERED_TOTAL",
    )
    params = (start_utc, end_utc) * 6
    conn.execute("BEGIN")
    try:
        users_total, users_today = conn.execute(
            """SELECT COUNT(*),
                COALESCE(SUM(CASE WHEN created_at>=? AND created_at<? THEN 1 ELSE 0 END),0)
                FROM customers""", (start_utc, end_utc)).fetchone()
        values = conn.execute(
            paid + """ SELECT COUNT(*), COUNT(DISTINCT o.customer_id),
                COUNT(CASE WHEN o.paid_at>=? AND o.paid_at<? THEN 1 END),
                COUNT(DISTINCT CASE WHEN o.paid_at>=? AND o.paid_at<? THEN o.customer_id END),
                COALESCE(SUM(CASE WHEN o.payment_method='RECEIPT' THEN 1 ELSE 0 END),0),
                COALESCE(SUM(CASE WHEN o.payment_method='RECEIPT' AND o.paid_at>=? AND o.paid_at<? THEN 1 ELSE 0 END),0),
                COALESCE(SUM(CASE WHEN o.payment_method='RECEIPT' THEN o.price_toman ELSE 0 END),0),
                COALESCE(SUM(CASE WHEN o.payment_method='RECEIPT' AND o.paid_at>=? AND o.paid_at<? THEN o.price_toman ELSE 0 END),0),
                COALESCE(SUM(CASE WHEN o.payment_method='STARS' THEN 1 ELSE 0 END),0),
                COALESCE(SUM(CASE WHEN o.payment_method='STARS' AND o.paid_at>=? AND o.paid_at<? THEN 1 ELSE 0 END),0),
                COALESCE(SUM(CASE WHEN o.payment_method='STARS' THEN o.price_stars ELSE 0 END),0),
                COALESCE(SUM(CASE WHEN o.payment_method='STARS' AND o.paid_at>=? AND o.paid_at<? THEN o.price_stars ELSE 0 END),0),
                COALESCE(SUM(CASE WHEN o.action='create' AND o.fulfillment_state='DELIVERED'
                    AND o.service_ref IS NOT NULL THEN 1 ELSE 0 END),0)
                FROM paid_orders o""", params).fetchone()
        stats = dict(zip(keys, values))
        stats["USERS_TOTAL"] = users_total
        stats["USERS_TODAY"] = users_today
        stats["RECEIPTS_PENDING"] = conn.execute(
            """SELECT COUNT(*) FROM bank_receipts r
                JOIN orders o ON o.id=r.order_id
                WHERE r.state='PENDING' AND o.checkout_mode='LIVE'
                  AND o.payment_method='RECEIPT'""").fetchone()[0]
        stats["DAY"] = local_start.strftime("%Y-%m-%d")
        conn.commit()
        return stats
    except BaseException:
        conn.rollback()
        raise


def storefront_stats_text(stats):
    return (
        "<b>📊 آمار و عملکرد بات فروش</b>\n"
        f"تاریخ: {stats['DAY']} · به وقت تهران\n\n"
        "<b>از ابتدای فعالیت</b>\n"
        f"کاربران ثبت‌شده: {stats['USERS_TOTAL']:,}\n"
        f"خریداران یکتا: {stats['BUYERS_TOTAL']:,}\n"
        f"سفارش‌های پرداخت‌شده: {stats['PAID_ORDERS_TOTAL']:,}\n"
        f"اشتراک‌های جدید تحویل‌شده: {stats['DELIVERED_TOTAL']:,}\n"
        f"فروش ریالی: {stats['RECEIPT_TOMAN_TOTAL']:,} تومان "
        f"({stats['RECEIPT_ORDERS_TOTAL']:,} سفارش)\n"
        f"فروش تلگرام استارز: {stats['STARS_TOTAL']:,} XTR "
        f"({stats['STARS_ORDERS_TOTAL']:,} سفارش)\n\n"
        "<b>امروز</b>\n"
        f"کاربران جدید: {stats['USERS_TODAY']:,}\n"
        f"خریداران یکتا: {stats['BUYERS_TODAY']:,}\n"
        f"سفارش‌های پرداخت‌شده: {stats['PAID_ORDERS_TODAY']:,}\n"
        f"فروش ریالی: {stats['RECEIPT_TOMAN_TODAY']:,} تومان\n"
        f"فروش تلگرام استارز: {stats['STARS_TODAY']:,} XTR\n\n"
        f"رسیدهای در انتظار بررسی: {stats['RECEIPTS_PENDING']:,}\n\n"
        "<i>فروش روزانه بر اساس زمان تأیید پرداخت محاسبه می‌شود.</i>"
    )


def storefront_stats_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 به‌روزرسانی", style="primary", callback_data=_PREFIX+"stats")],
        [InlineKeyboardButton("↩️ بازگشت", callback_data=_PREFIX+"home")],
    ])


def reprice(conn, *, product_id, price_toman):
    plan = next((p for p in store.catalog(conn) if p["id"] == product_id), None)
    if plan is None:
        raise ValueError("active product not found")
    if plan["price_toman"] == price_toman:
        raise ValueError("same price")
    return store.publish_product(conn, title=retail.plan_label(plan),
        service_type=plan["service_type"], duration_days=plan["duration_days"],
        quota_bytes=plan["quota_bytes"], users_limit=plan["users_limit"],
        price_stars=plan["price_stars"] if plan["stars_configured"] else None,
        price_toman=price_toman, replaces_id=product_id)


def parse_action(args):
    """Parse only the management commands listed in the help screen."""
    if len(args) >= 5 and args[0] == "add":
        kind = args[1]
        duration, quantity, price = map(int, args[2:5])
        if kind == "v2ray_vol":
            core._integer(quantity, "quota_gib")
            quota, users = quantity * 1024**3, None
        elif kind in ("ssh", "v2ray"):
            quota, users = None, quantity
        else:
            raise ValueError("invalid service type")
        # Old commands with a trailing name remain valid, but the name is
        # generated from the actual specifications instead of that suffix.
        title = retail.plan_label(dict(service_type=kind, duration_days=duration,
            quota_bytes=quota, users_limit=users))
        return "add", store.publish_product, dict(title=title, service_type=kind,
            duration_days=duration, quota_bytes=quota, users_limit=users, price_toman=price)
    if len(args)==4 and args[0]=="renew":
        quantity,price=map(int,args[2:])
        return "change_add",changes.publish_option,dict(service_type=args[1],action="renew",
            quantity=quantity,price_toman=price)
    if len(args)==3 and args[0]=="volume":
        quantity,price=map(int,args[1:])
        return "change_add",changes.publish_option,dict(service_type="v2ray_vol",action="add_volume",
            quantity=quantity,price_toman=price)
    if len(args)==2 and args[0]=="retire_change":
        return "change_retire",changes.retire_option,dict(option_id=int(args[1]))
    if len(args) == 3 and args[0] == "price":
        pid, price = map(int, args[1:])
        core._integer(pid, "product_id")
        core._integer(price, "price_toman")
        return "price", reprice, dict(product_id=pid, price_toman=price)
    if len(args) == 2 and args[0] == "support":
        return "support", store.set_support_username, dict(username=store.normalize_support_username(args[1]))
    if args == ["support_off"]:
        return "support_off", store.clear_support_username, {}
    if len(args)>=3 and args[0]=="card":
        return "card", receipts.set_card, dict(card_number=args[1],card_holder=" ".join(args[2:]))
    if len(args) == 2 and args[0] == "retire":
        pid = int(args[1])
        core._integer(pid, "product_id")
        return "retire", store.retire_product, dict(product_id=pid)
    raise ValueError("invalid action")


_SUB_TYPES={"a":("همه",None),"s":("SSH","ssh"),"v":("V2Ray","v2ray"),"q":("حجمی","v2ray_vol")}
_SUB_STATES={"a":"همه","l":"فعال","h":"رزرو شده","d":"غیرفعال"}
_ACTIVE="🟢 فعال"
_INACTIVE="🔴 غیرفعال"
_SUB_PAGE=8


def _subscription_binding(operation,oid,customer,product,kind,days,quota,users,ref,
                          username,request_json,fingerprint):
    try:
        req=core.OperationRequest(operation_id=operation,order_id=oid,customer_id=customer,
            product_version_id=product,service_type=kind,action="create",
            duration_days=days,quota_bytes=quota,users_limit=users)
        legacy,expected=fulfillment._identity(req)
        return int(ref==expected and (username==legacy or names.readable_username(username,customer))
                   and req.canonical_json()==request_json and req.fingerprint()==fingerprint)
    except (ValueError,TypeError):
        return 0


def subscription_rows(master_path,retail_path,*,kind="a",state="a",page=0,search="",order_id=None):
    if (kind not in _SUB_TYPES or state not in _SUB_STATES or type(page) is not int
            or not 0<=page<=100000 or type(search) is not str
            or (search and not re.fullmatch(r"[A-Za-z0-9_-]{1,32}",search))):
        raise ValueError("invalid subscription filter")
    if order_id is not None:
        core._uuid(order_id,"order_id")
    rp,mp=Path(retail_path).resolve(),Path(master_path).resolve()
    if rp==mp or rp.samefile(mp):
        raise ValueError("separate databases required")
    db=sqlite3.connect(rp.as_uri()+"?mode=ro",uri=True,timeout=5)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        store._check(db)
        db.execute("ATTACH DATABASE ? AS master",(mp.as_uri()+"?mode=ro",))
        db.execute("PRAGMA query_only=ON")
        db.create_function("valid_subscription_binding",12,_subscription_binding,deterministic=True)
        filters=[]
        args=[]
        if order_id is not None:
            filters.append("o.id=?")
            args.append(order_id)
        if _SUB_TYPES[kind][1]:
            filters.append("o.service_type=?")
            args.append(_SUB_TYPES[kind][1])
        if state=="h":
            filters.append("a.hold_active=1 AND a.status=?")
            args.append(_ACTIVE)
        elif state=="l":
            filters.append("a.hold_active=0 AND a.status=?")
            args.append(_ACTIVE)
        elif state=="d":
            filters.append("a.status=?")
            args.append(_INACTIVE)
        if search:
            if search.isdecimal():
                value=int(search)
                core._integer(value,"telegram_user_id")
                filters.append("c.telegram_user_id=?")
                args.append(value)
            else:
                filters.append("lower(a.username)=lower(?)")
                args.append(search)
        sql="""WITH owners AS (
            SELECT service_ref,username,customer_id,service_type,first_operation_id AS operation_id,
                expiry_epoch,quota_bytes,backend_id FROM master.retail_master_ownership WHERE state='ACTIVE'
            UNION ALL
            SELECT service_ref,username,customer_id,'ssh',operation_id,NULL,NULL,NULL
                FROM master.retail_ssh_ownership WHERE state='ACTIVE'
        )
        SELECT o.id AS order_id,o.customer_id,c.telegram_user_id,o.service_type,o.service_ref,
            a.username,a.status,a.expire_date,a.hold_active,a.hold_duration_days,a.hold_deadline,
            a.users_limit,b.expiry_epoch,b.quota_bytes,o.created_at,o.price_toman,o.fulfillment_state
        FROM orders o JOIN customers c ON c.id=o.customer_id
        JOIN owners b ON b.service_ref=o.service_ref AND b.customer_id=o.customer_id
            AND b.service_type=o.service_type AND b.operation_id=o.operation_id
        JOIN master.retail_core_operations j ON j.operation_id=o.operation_id AND j.order_id=o.id
            AND j.customer_id=o.customer_id AND j.service_ref=o.service_ref AND j.state='SUCCEEDED'
        JOIN master.ssh_accounts a ON a.username=b.username AND a.agent_id=0
            AND a.service_type=o.service_type
        WHERE """+fulfillment._ELIGIBLE+"""
            AND o.fulfillment_state IN ('READY','DELIVERED')
            AND a.status IN ('🟢 فعال','🔴 غیرفعال') AND a.hold_active IN (0,1)
            AND ((o.service_type='ssh' AND a.conn_mode='direct')
                OR (o.service_type IN ('v2ray','v2ray_vol') AND a.conn_mode='v2ray' AND EXISTS (
                    SELECT 1 FROM master.retail_marzban_execution e
                    WHERE e.operation_id=o.operation_id AND e.customer_id=o.customer_id
                    AND e.backend_id=b.backend_id AND e.username=b.username
                    AND e.service_ref=o.service_ref AND e.state='FINALIZED')))
            AND valid_subscription_binding(o.operation_id,o.id,o.customer_id,o.product_id,
                o.service_type,o.duration_days,o.quota_bytes,o.users_limit,o.service_ref,
                a.username,j.request_json,j.fingerprint)=1"""
        if filters:
            sql+=" AND "+" AND ".join(filters)
        rows=store._rows(db,sql+" ORDER BY o.created_at DESC,o.id DESC LIMIT ? OFFSET ?",
                         (*args,_SUB_PAGE+1,page*_SUB_PAGE))
        return rows[:_SUB_PAGE],len(rows)>_SUB_PAGE
    finally:
        db.close()


def subscription_detail(master_path,retail_path,order_id):
    rows,_=subscription_rows(master_path,retail_path,order_id=order_id)
    return rows[0] if rows else None


def _sub_callback(kind="a",state="a",page=0,search=""):
    return _PREFIX+f"subs:{kind}:{state}:{page}:{search}"


_SUB_SHORT={"ssh":"SSH","v2ray":"V2Ray","v2ray_vol":"V2Ray حجمی"}


def subscription_status(row):
    if row["status"]==_INACTIVE:
        return "🔴 غیرفعال"
    if row["hold_active"]:
        return "⏸ رزرو شده"
    return "🟢 فعال"


def subscription_text(row):
    from nvl_retail_ssh_fulfillment import held_validity_display
    status=subscription_status(row)
    if row["service_type"]=="ssh" and row["hold_active"]:
        expiry,remaining=held_validity_display(row["hold_deadline"],row["hold_duration_days"])
        expiry+=" | "+remaining
    elif row["service_type"]=="ssh":
        expiry=row["expire_date"] or "نامشخص"
    else:
        epoch=row["expiry_epoch"]
        expiry=("بدون محدودیت زمانی" if epoch==0 else
                datetime.fromtimestamp(epoch,ZoneInfo("Asia/Tehran")).strftime("%Y-%m-%d %H:%M")
                if type(epoch) is int and epoch>0 else "نامشخص")
    lines=["<b>📋 جزئیات اشتراک</b>","",
           f"<code>{escape(row['username'])}</code>",
           f"{retail._TYPES[row['service_type']]} | {escape(status)}","",
           "<b>اعتبار و ظرفیت ثبت‌شده</b>",
           f"انقضا: {escape(expiry)}"]
    if row["quota_bytes"] is not None and row["quota_bytes"]>0:
        lines.append(f"سقف حجم: {row['quota_bytes']/1024**3:g} گیگابایت")
    if row["users_limit"]:
        lines.append(f"تعداد کاربر: {row['users_limit']}")
    lines.extend(["","<b>مالک و سفارش</b>",
                  f"شناسه تلگرام: <code>{row['telegram_user_id']}</code>",
                  f"مبلغ خرید: <b>{row['price_toman']:,}</b> تومان",
                  f"تحویل: {'تحویل‌شده' if row['fulfillment_state']=='DELIVERED' else 'آماده تحویل'}",
                  f"سفارش: <code>{escape(row['order_id'])}</code>"])
    return "\n".join(lines)


def customer_rows(conn, *, page=0, telegram_user_id=None):
    store._check(conn)
    if type(page) is not int or not 0<=page<=100000:
        raise ValueError("invalid page")
    if telegram_user_id is not None:
        core._integer(telegram_user_id,"telegram_user_id")
    sql="""SELECT c.id,c.telegram_user_id,c.created_at,
        COUNT(o.id) AS orders,
        COALESCE(SUM(CASE WHEN o.action='create' AND o.fulfillment_state='DELIVERED'
           AND o.checkout_mode='LIVE' AND o.payment_state='PAID' THEN 1 ELSE 0 END),0) AS delivered,
        COALESCE(SUM(CASE WHEN o.checkout_mode='LIVE' AND o.payment_method='RECEIPT'
            AND o.payment_state='PAID' AND EXISTS (
                SELECT 1 FROM bank_receipts b WHERE b.order_id=o.id AND b.state='APPROVED'
                    AND b.reviewer_id>0) THEN o.price_toman ELSE 0 END),0) AS paid
        FROM customers c LEFT JOIN orders o ON o.customer_id=c.id"""
    args=[]
    if telegram_user_id is not None:
        sql+=" WHERE c.telegram_user_id=?"
        args.append(telegram_user_id)
    rows=store._rows(conn,sql+" GROUP BY c.id ORDER BY c.id DESC LIMIT 9 OFFSET ?",(*args,page*8))
    return rows[:8],len(rows)>8


def customer_purchases(conn, *, telegram_user_id, page=0):
    return retail.customer_order_list(conn,telegram_user_id=telegram_user_id,page=page)


def usage_text(usage):
    used,quota=usage["used"],usage["quota"]
    lines=["<b>📊 مصرف زنده</b>",f"مصرف: {used/1024**3:.2f} گیگابایت"]
    if quota:
        lines.extend([f"سقف حجم: {quota/1024**3:.2f} گیگابایت",
                      f"باقی‌مانده: {max(0,quota-used)/1024**3:.2f} گیگابایت",
                      f"درصد مصرف: {100*used/quota:.1f}٪"])
    else:
        lines.append("سقف حجم: نامحدود")
    return "\n".join(lines)


_NOTICE_DRAFT = "retail_notice_draft"
_NOTICE_TITLE = "عنوان اطلاعیه را در پاسخ به همین پیام بفرستید."
_NOTICE_BODY = "متن اطلاعیه را در پاسخ به همین پیام بفرستید."
_NOTICE_TTL = 600


class NoticeReplyFilter(filters.MessageFilter):
    """Only consume replies to the two dedicated bot prompts, not normal admin text."""
    def filter(self, message):
        reply = message.reply_to_message
        return bool(message.chat.type == "private" and message.text and reply
                    and reply.from_user and reply.from_user.is_bot
                    and reply.text in (_NOTICE_TITLE, _NOTICE_BODY))


class RetailAdmin:
    def __init__(self, master_path, retail_path):
        self.master_path = master_path
        self.retail_path = retail_path
        self.notice_running = False

    async def allowed(self, update):
        user, chat = update.effective_user, update.effective_chat
        if user is None or chat is None:
            return False
        return await asyncio.to_thread(is_private_superadmin,
            self.master_path, user.id, chat.id, chat.type)

    async def call(self, fn, **kwargs):
        return await asyncio.to_thread(retail.db_call, self.retail_path, fn, **kwargs)

    async def notice_begin(self, update, context):
        q = update.callback_query
        state = context.user_data
        state.pop(_NOTICE_DRAFT, None)
        if not context.bot_data.get("retail_sender"):
            await q.edit_message_text("ارسال از بات فروش در دسترس نیست.", reply_markup=back())
            return
        if self.notice_running:
            await q.edit_message_text("یک اطلاعیه در حال ارسال است.", reply_markup=back())
            return
        await q.edit_message_text("📢 ایجاد اطلاعیه جدید", reply_markup=back())
        prompt = await q.message.reply_text(_NOTICE_TITLE, reply_markup=ForceReply())
        state[_NOTICE_DRAFT] = dict(actor=update.effective_user.id, phase="title",
            prompt=prompt.message_id, expires=time.monotonic()+_NOTICE_TTL)

    async def notice_input(self, update, context):
        if not await self.allowed(update):
            return
        msg = update.effective_message
        state = context.user_data
        draft = state.get(_NOTICE_DRAFT)
        if (not draft or draft["actor"] != update.effective_user.id
                or draft["expires"] < time.monotonic()
                or draft["phase"] not in ("title", "body")
                or not msg.reply_to_message
                or msg.reply_to_message.message_id != draft["prompt"]
                or msg.reply_to_message.from_user.id != context.bot.id):
            await msg.reply_text("درخواست معتبر نیست؛ اطلاعیه جدید ایجاد کنید.", reply_markup=back())
            return
        value = (msg.text or "").strip()
        limit = 120 if draft["phase"] == "title" else 3000
        if (not value or len(value.encode("utf-16-le")) // 2 > limit
                or (draft["phase"] == "title" and "\n" in value)):
            label = _NOTICE_TITLE if draft["phase"] == "title" else _NOTICE_BODY
            await msg.reply_text(f"متن باید بین ۱ تا {limit} نویسه باشد.")
            prompt = await msg.reply_text(label, reply_markup=ForceReply())
            draft["prompt"] = prompt.message_id
            return
        if draft["phase"] == "title":
            prompt = await msg.reply_text(_NOTICE_BODY, reply_markup=ForceReply())
            draft.update(title=value, phase="body", prompt=prompt.message_id)
            return
        try:
            recipients = await self.call(store.announcement_recipients)
        except (sqlite3.Error, RuntimeError, OSError):
            state.pop(_NOTICE_DRAFT, None)
            await msg.reply_text("دریافت مخاطبان ناموفق بود.", reply_markup=back())
            return
        if not recipients:
            state.pop(_NOTICE_DRAFT, None)
            await msg.reply_text("مخاطبی برای ارسال ثبت نشده است.", reply_markup=back())
            return
        if not await self.allowed(update):
            state.pop(_NOTICE_DRAFT, None)
            return
        nonce = secrets.token_hex(8)
        text = "📢 " + draft["title"] + "\n\n" + value
        draft.update(phase="confirm", nonce=nonce, text=text, recipients=recipients,
                     expires=time.monotonic()+_NOTICE_TTL)
        await msg.reply_text("پیش‌نمایش اطلاعیه:\n\n" + text +
            f"\n\nتعداد مخاطبان: {len(recipients)}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ تأیید و ارسال", callback_data=_PREFIX+"notice_send:"+nonce)],
                [InlineKeyboardButton("انصراف", callback_data=_PREFIX+"home")]]))

    async def notice_confirm(self, update, context, nonce):
        q = update.callback_query
        state = context.user_data
        draft = state.get(_NOTICE_DRAFT)
        if (not draft or draft["phase"] != "confirm" or draft["nonce"] != nonce
                or draft["actor"] != update.effective_user.id
                or draft["expires"] < time.monotonic()):
            await q.edit_message_text("تأیید نامعتبر یا منقضی شده است.", reply_markup=back())
            return
        sender = context.bot_data.get("retail_sender")
        if not sender or sender.id == context.bot.id or self.notice_running:
            await q.edit_message_text("ارسال در حال حاضر در دسترس نیست.", reply_markup=back())
            return
        # Consume before awaiting; replaying the confirmation cannot send twice.
        state.pop(_NOTICE_DRAFT, None)
        self.notice_running = True
        try:
            await q.edit_message_text("اطلاعیه در حال ارسال است…", reply_markup=back())
            context.application.create_task(self.notice_deliver(
                update, context, sender, draft["text"], draft["recipients"]), update=update)
        except BaseException:
            self.notice_running = False
            raise

    async def notice_deliver(self, update, context, sender, text, recipients):
        sent = failed = 0
        actor = update.effective_user.id
        try:
            for uid in recipients:
                # Stop immediately if the actor or dedicated Retail sender is revoked.
                if (not await self.allowed(update)
                        or context.bot_data.get("retail_sender") is not sender):
                    break
                try:
                    await sender.send_message(chat_id=uid, text=text, parse_mode=None,
                                              disable_web_page_preview=True)
                    sent += 1
                except RetryAfter as exc:
                    delay = exc.retry_after
                    delay = delay.total_seconds() if hasattr(delay, "total_seconds") else float(delay)
                    if delay > 60:
                        failed += 1
                        break
                    await asyncio.sleep(max(0, delay)+0.1)
                    if (not await self.allowed(update)
                            or context.bot_data.get("retail_sender") is not sender):
                        break
                    try:
                        await sender.send_message(chat_id=uid, text=text, parse_mode=None,
                                                  disable_web_page_preview=True)
                        sent += 1
                    except TelegramError:
                        failed += 1
                except TelegramError:
                    # Never replay ambiguous delivery/network failures.
                    failed += 1
                await asyncio.sleep(0.1)
        finally:
            self.notice_running = False
            log.info("RETAIL_NOTICE actor=%s sent=%s failed=%s total=%s",
                     actor, sent, failed, len(recipients))
        if await self.allowed(update):
            await context.bot.send_message(chat_id=actor,
                text=f"گزارش اطلاعیه\nموفق: {sent}\nناموفق: {failed}\nارسال‌نشده: {len(recipients)-sent-failed}",
                reply_markup=back())

    async def show_home(self, update):
        if await self.allowed(update) and update.effective_message is not None:
            await update.effective_message.reply_text(_HOME, parse_mode="HTML", reply_markup=menu())

    @staticmethod
    def subscription_back(context):
        data=getattr(context,"user_data",None)
        return data.get("retail_subscription_back",_sub_callback()) if data is not None else _sub_callback()

    async def subscriptions(self, target, *, kind="a", state="a", page=0, search="", reply=False, context=None):
        rows,more=await asyncio.to_thread(subscription_rows,self.master_path,self.retail_path,
            kind=kind,state=state,page=page,search=search)
        data=getattr(context,"user_data",None)
        if data is not None:
            data["retail_subscription_back"]=_sub_callback(kind,state,page,search)
        buttons=[[InlineKeyboardButton(("✓ " if k==kind else "")+label,
                    style="primary" if k==kind else None,
                    callback_data=_sub_callback(k,state,0,search))
                  for k,(label,_) in _SUB_TYPES.items()],
                 [InlineKeyboardButton(("✓ " if k==state else "")+label,
                    style="primary" if k==state else None,
                    callback_data=_sub_callback(kind,k,0,search))
                  for k,label in _SUB_STATES.items()]]
        for row in rows:
            symbol=subscription_status(row).split(" ",1)[0]
            buttons.append([InlineKeyboardButton(f"{symbol} {row['username']} | {_SUB_SHORT[row['service_type']]}",
                callback_data=_PREFIX+"sub:"+row["order_id"])])
        nav=[]
        if page:
            nav.append(InlineKeyboardButton("◀ قبلی",callback_data=_sub_callback(kind,state,page-1,search)))
        if more:
            nav.append(InlineKeyboardButton("بعدی ▶",callback_data=_sub_callback(kind,state,page+1,search)))
        if nav:
            buttons.append(nav)
        actions=[InlineKeyboardButton("🔍 جستجو",style="primary",callback_data=_PREFIX+"subsearch")]
        if search:
            actions.append(InlineKeyboardButton("پاک کردن",callback_data=_sub_callback(kind,state)))
        buttons.append(actions)
        buttons.append([InlineKeyboardButton("↩️ فروشگاه",callback_data=_PREFIX+"home")])
        text=("<b>👥 مدیریت اشتراک‌ها</b>\n\n"
              f"نوع: {_SUB_TYPES[kind][0]} | وضعیت: {_SUB_STATES[state]}\n"
              f"صفحه {page+1} · {len(rows)} اشتراک")
        if search:
            text+="\nجستجو: <code>"+escape(search)+"</code>"
        if not rows:
            text+="\n\nاشتراکی یافت نشد."
        send=target.reply_text if reply else target.edit_message_text
        await send(text,parse_mode="HTML",reply_markup=InlineKeyboardMarkup(buttons))

    async def subscription_screen(self,q,oid,context=None):
        row=await asyncio.to_thread(subscription_detail,self.master_path,self.retail_path,oid)
        buttons=[]
        if row:
            buttons.append([InlineKeyboardButton("کپی نام کاربری",copy_text=CopyTextButton(text=row["username"])),
                            InlineKeyboardButton("کپی شناسه مالک",copy_text=CopyTextButton(text=str(row["telegram_user_id"])))])
            if row["service_type"] in fulfillment._V2RAY:
                buttons.append([InlineKeyboardButton("📊 مصرف زنده",style="primary",callback_data=_PREFIX+"usage:"+oid)])
            if row["fulfillment_state"]=="DELIVERED" and not row["hold_active"]:
                enabling=row["status"]==_INACTIVE
                buttons.append([InlineKeyboardButton("فعال‌سازی" if enabling else "غیرفعال‌سازی",
                    style="success" if enabling else "danger",callback_data=_PREFIX+("se:" if enabling else "sd:")+oid)])
            if row["status"]==_ACTIVE and row["fulfillment_state"]=="DELIVERED":
                buttons.append([InlineKeyboardButton("📨 ارسال مجدد اطلاعات اتصال",style="primary",
                    callback_data=_PREFIX+"sr:"+oid)])
        buttons.append([InlineKeyboardButton("↩️ اشتراک‌ها",callback_data=self.subscription_back(context))])
        await q.edit_message_text(subscription_text(row) if row else "اشتراک در دسترس نیست.",
            parse_mode="HTML",reply_markup=InlineKeyboardMarkup(buttons))

    async def customers(self,target,page=0,uid=None,reply=False):
        rows,more=await self.call(customer_rows,page=page,telegram_user_id=uid)
        buttons=[[InlineKeyboardButton(f"{r['telegram_user_id']} | {r['delivered']} اشتراک",
                    callback_data=_PREFIX+f"user:{r['telegram_user_id']}")] for r in rows]
        nav=[]
        if page:
            nav.append(InlineKeyboardButton("قبلی",callback_data=_PREFIX+f"users:{page-1}"))
        if more:
            nav.append(InlineKeyboardButton("بعدی",callback_data=_PREFIX+f"users:{page+1}"))
        if nav:
            buttons.append(nav)
        buttons.append([InlineKeyboardButton("🔍 جستجو",style="primary",callback_data=_PREFIX+"usersearch")])
        buttons.append([InlineKeyboardButton("↩️ فروشگاه",callback_data=_PREFIX+"home")])
        send=target.reply_text if reply else target.edit_message_text
        await send(f"<b>👥 مدیریت کاربران</b>\n\nصفحه {page+1} · {len(rows)} کاربر",
                   parse_mode="HTML",reply_markup=InlineKeyboardMarkup(buttons))

    async def customer_screen(self,q,uid):
        rows,_=await self.call(customer_rows,telegram_user_id=uid)
        if not rows:
            await q.edit_message_text("کاربر یافت نشد.",reply_markup=back())
            return
        r=rows[0]
        text=(f"<b>👤 مشخصات کاربر</b>\n\nشناسه تلگرام: <code>{uid}</code>"
              f"\nتاریخ ثبت: {escape(r['created_at'])}\nسفارش‌ها: {r['orders']}"
              f"\nاشتراک‌های تحویل‌شده: {r['delivered']}"
              f"\nپرداخت‌های تأییدشده: {r['paid']:,} تومان")
        await q.edit_message_text(text,parse_mode="HTML",reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📦 اشتراک‌ها",style="primary",callback_data=_sub_callback(search=str(uid)))],
            [InlineKeyboardButton("📋 سوابق سفارش",callback_data=_PREFIX+f"purchases:{uid}:0")],
            [InlineKeyboardButton("کپی شناسه",copy_text=CopyTextButton(text=str(uid)))],
            [InlineKeyboardButton("↩️ کاربران",callback_data=_PREFIX+"users:0")]]))

    async def purchase_screen(self,q,uid,page):
        rows,total=await self.call(customer_purchases,telegram_user_id=uid,page=retail.page_number(str(page)))
        lines=["<b>📋 سوابق سفارش</b>",f"شناسه: <code>{uid}</code>",""]
        for r in rows:
            lines.append(f"{escape(retail.plan_label(r))} | {escape(retail.order_status(r))}")
            lines.append(f"{r['price_toman'] or 0:,} تومان")
        nav=[]
        if page:
            nav.append(InlineKeyboardButton("قبلی",callback_data=_PREFIX+f"purchases:{uid}:{page-1}"))
        if (page+1)*8<total:
            nav.append(InlineKeyboardButton("بعدی",callback_data=_PREFIX+f"purchases:{uid}:{page+1}"))
        buttons=[nav] if nav else []
        buttons.append([InlineKeyboardButton("↩️ کاربر",callback_data=_PREFIX+f"user:{uid}")])
        await q.edit_message_text("\n".join(lines),parse_mode="HTML",reply_markup=InlineKeyboardMarkup(buttons))

    async def command(self, update, context):
        if not await self.allowed(update):
            return
        msg = update.effective_message
        if msg is None:
            return
        if not context.args:
            await msg.reply_text(_HOME, parse_mode="HTML", reply_markup=menu())
            return
        try:
            if context.args[0]=="user":
                if len(context.args)!=2:
                    raise ValueError("invalid user search")
                await self.customers(msg,uid=int(context.args[1]),reply=True)
                return
            if context.args[0]=="search":
                if len(context.args)!=2 or not context.args[1]:
                    raise ValueError("invalid search")
                await self.subscriptions(msg,search=context.args[1],reply=True,context=context)
                return
            action, fn, kwargs = parse_action(context.args)
            value = await self.call(fn, **kwargs)
            if action == "card":
                result = "اطلاعات کارت فروشگاه ثبت شد."
            elif action == "support":
                result = f"پشتیبان فروشگاه ثبت شد: @{value}"
            elif action == "support_off":
                result = "دکمه ارتباط با پشتیبانی غیرفعال شد."
            elif action == "retire":
                result = "فروش پلن متوقف شد." if value else "پلن فعال یافت نشد."
            elif action=="change_add":
                result=f"تعرفه با شناسه {value} ثبت شد."
            elif action=="change_retire":
                result="تعرفه غیرفعال شد." if value else "تعرفه فعال یافت نشد."
            else:
                result = f"پلن با شناسه {value} ثبت شد."
            log.info("RETAIL_ADMIN actor=%s action=%s product_id=%s result=%s",
                     update.effective_user.id, action, kwargs.get("product_id", value), value)
            await msg.reply_text(result, reply_markup=menu())
        except (ValueError, core.OperationConflict):
            text, markup = help_screen()
            await msg.reply_text("اطلاعات نامعتبر است یا پلن در دسترس نیست.\n\n"+text,
                                 parse_mode="HTML", reply_markup=markup)
        except (sqlite3.Error, RuntimeError, OSError):
            log.warning("RETAIL_ADMIN_DB_UNAVAILABLE")
            await msg.reply_text("فروشگاه در دسترس نیست. عملیات انجام نشد.")

    async def inbound_screen(self, q, manager, page):
        if not 0<=page<=100000:
            raise ValueError("invalid page")
        catalog,selected=await manager.snapshot()
        choices=dict(catalog)
        for tag in selected:
            choices.setdefault(tag,"missing")
        entries=sorted(choices.items(),key=lambda item:(item[1],item[0]))
        start=page*8
        if start>=len(entries) and page:
            raise ValueError("invalid page")
        buttons=[]
        for tag,protocol in entries[start:start+8]:
            on=tag in selected
            label=("✅ " if on else "◻️ ")+protocol.upper()+" | "+tag
            token=manager.token(tag,protocol)
            buttons.append([InlineKeyboardButton(label[:90],
                callback_data=_PREFIX+f"it:{0 if on else 1}:{token}:{page}")])
        nav=[]
        if page:
            nav.append(InlineKeyboardButton("قبلی",callback_data=_PREFIX+f"inbounds:{page-1}"))
        if start+8<len(entries):
            nav.append(InlineKeyboardButton("بعدی",callback_data=_PREFIX+f"inbounds:{page+1}"))
        if nav:
            buttons.append(nav)
        buttons.append([InlineKeyboardButton("🔄 همگام‌سازی با مرزبان",callback_data=_PREFIX+f"inbounds:{page}")])
        buttons.append([InlineKeyboardButton("↩️ بازگشت",callback_data=_PREFIX+"home")])
        await q.edit_message_text(
            "مدیریت پروتکل‌ها و ورودی‌های فروشگاه\n\n"
            f"ورودی‌های انتخاب‌شده: {len(selected)}\n"
            "تغییرات فقط برای ساخت اشتراک جدید اعمال می‌شوند. "
            "حداقل یک ورودی باید فعال بماند. MISSING یعنی ورودی در مرزبان یافت نشد.",
            reply_markup=InlineKeyboardMarkup(buttons))

    async def hold_screen(self,q):
        rows=await self.call(held_orders)
        lines=["سفارش‌های V2Ray نیازمند بررسی (۲۰ مورد اخیر)"]
        def reasons():
            db=sqlite3.connect(Path(self.master_path).resolve().as_uri()+"?mode=ro",uri=True)
            try:
                result=[]
                for oid,operation,customer,kind in rows:
                    row=db.execute("SELECT state,reason_code FROM retail_core_operations WHERE operation_id=? AND customer_id=?",
                        (operation,customer)).fetchone()
                    reason=(row[1] or "WORKER_INTERRUPTED") if row else "PREPARATION_FAILED"
                    result.append(f"{oid} | {kind} | {_REASONS.get(reason,'نیازمند بررسی دستی')}")
                return result
            finally:
                db.close()
        if rows:
            lines.extend(await asyncio.to_thread(reasons))
        else:
            lines.append("سفارشی وجود ندارد.")
        await q.edit_message_text("\n\n".join(lines),reply_markup=back())

    async def callback(self, update, context):
        q = update.callback_query
        if not await self.allowed(update):
            await q.answer("دسترسی مجاز نیست.", show_alert=True)
            return
        await q.answer()
        data = q.data.removeprefix(_PREFIX)
        try:
            if data == "home":
                if getattr(context, "user_data", None) is not None:
                    context.user_data.pop(_NOTICE_DRAFT, None)
                await q.edit_message_text(_HOME, parse_mode="HTML", reply_markup=menu())
            elif data == "notice":
                await self.notice_begin(update, context)
            elif data.startswith("notice_send:"):
                await self.notice_confirm(update, context, data.split(":", 1)[1])
            elif data.startswith("users:"):
                await self.customers(q,page=retail.page_number(data.split(":")[1]))
            elif data=="usersearch":
                await q.edit_message_text("<b>🔍 جستجوی کاربر</b>\n\n<code>/retail user</code> + شناسه تلگرام",
                    parse_mode="HTML",reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("کپی دستور",copy_text=CopyTextButton(text="/retail user "))],
                        [InlineKeyboardButton("↩️ کاربران",callback_data=_PREFIX+"users:0")]]))
            elif data.startswith("user:"):
                await self.customer_screen(q,int(data.split(":")[1]))
            elif data.startswith("purchases:"):
                _,uid,page=data.split(":")
                await self.purchase_screen(q,int(uid),int(page))
            elif data.startswith(("se:","sd:")):
                action,oid=data.split(":",1)
                row=await asyncio.to_thread(subscription_detail,self.master_path,self.retail_path,oid)
                target="active" if action=="se" else "disabled"
                if (not row or row["hold_active"]
                        or row["fulfillment_state"]!="DELIVERED"
                        or row["status"]!=(_INACTIVE if target=="active" else _ACTIVE)):
                    raise ValueError("unavailable status action")
                state=getattr(context,"user_data",None)
                if state is None or not getattr(context,"bot_data",{}).get("retail_admin_status"):
                    await q.edit_message_text("تغییر وضعیت در دسترس نیست.",reply_markup=back())
                    return
                nonce=secrets.token_hex(8)
                state["retail_status_confirm"]=(nonce,oid,target,time.monotonic()+120,update.effective_user.id)
                label="فعال‌سازی" if target=="active" else "غیرفعال‌سازی"
                await q.edit_message_text(f"{label} اشتراک <code>{escape(row['username'])}</code>؟",
                    parse_mode="HTML",reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("تأیید "+label,style="success" if target=="active" else "danger",
                            callback_data=_PREFIX+"sc:"+nonce)],
                        [InlineKeyboardButton("انصراف",callback_data=_PREFIX+"sub:"+oid)]]))
            elif data.startswith("sc:"):
                nonce=data.split(":",1)[1]
                state=getattr(context,"user_data",None)
                pending=state.get("retail_status_confirm") if state is not None else None
                if (not pending or pending[0]!=nonce or pending[3]<time.monotonic()
                        or pending[4]!=update.effective_user.id):
                    await q.edit_message_text("تأیید منقضی شده است.",reply_markup=back())
                    return
                state.pop("retail_status_confirm",None)
                _,oid,target,_,actor=pending
                manager=getattr(context,"bot_data",{}).get("retail_admin_status")
                result=await manager.set_status(oid,target,actor,lambda:self.allowed(update)) if manager else "UNAVAILABLE"
                if not await self.allowed(update):
                    return
                labels={"DONE":"وضعیت اشتراک تغییر کرد.","BUSY":"پردازش دیگری در جریان است.",
                        "STALE":"وضعیت یا اعتبار اشتراک نیازمند بررسی است.",
                        "HOLD":"نتیجه تغییر نامطمئن است؛ بررسی مدیر لازم است.",
                        "SESSIONS_UNKNOWN":"ورود جدید مسدود شد؛ قطع اتصال‌های قبلی تأیید نشد.",
                        "UNAVAILABLE":"تغییر وضعیت در دسترس نیست."}
                await q.edit_message_text(labels.get(result,labels["UNAVAILABLE"]),reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("↩️ اشتراک",callback_data=_PREFIX+"sub:"+oid)]]))
            elif data.startswith("usage:"):
                oid=data.split(":",1)[1]
                core._uuid(oid,"order_id")
                reader=getattr(context,"bot_data",{}).get("retail_admin_usage")
                usage=await reader.read(oid,lambda:self.allowed(update)) if reader is not None else None
                if not await self.allowed(update):
                    return
                await q.edit_message_text(usage_text(usage) if usage is not None else "مصرف زنده در دسترس نیست.",
                    parse_mode="HTML",reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔄 به‌روزرسانی",callback_data=_PREFIX+"usage:"+oid)],
                        [InlineKeyboardButton("↩️ اشتراک",callback_data=_PREFIX+"sub:"+oid)]]))
            elif data.startswith("subs:"):
                _,kind,state,page,search=data.split(":")
                await self.subscriptions(q,kind=kind,state=state,page=int(page),search=search,context=context)
            elif data=="subsearch":
                await q.edit_message_text("<b>🔍 جستجوی اشتراک</b>\n\n"
                    "نام کاربری یا شناسه تلگرام را پس از دستور وارد کنید.\n"
                    "<code>/retail search</code>",
                    parse_mode="HTML",reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("کپی دستور",copy_text=CopyTextButton(text="/retail search "))],
                        [InlineKeyboardButton("↩️ اشتراک‌ها",callback_data=self.subscription_back(context))]]))
            elif data.startswith("sub:"):
                state=getattr(context,"user_data",None)
                if state is not None:
                    state.pop("retail_status_confirm",None)
                await self.subscription_screen(q,data.removeprefix("sub:"),context=context)
            elif data.startswith(("sr:","sy:")):
                action,oid=data.split(":",1)
                row=await asyncio.to_thread(subscription_detail,self.master_path,self.retail_path,oid)
                if not row or row["status"]!=_ACTIVE or row["fulfillment_state"]!="DELIVERED":
                    raise ValueError("unavailable subscription")
                if action=="sr":
                    await q.edit_message_text(f"ارسال اطلاعات اتصال <code>{escape(row['username'])}</code> به مالک اشتراک؟",
                        parse_mode="HTML",
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("تأیید ارسال",style="success",callback_data=_PREFIX+"sy:"+oid)],
                            [InlineKeyboardButton("انصراف",callback_data=_PREFIX+"sub:"+oid)]]))
                    return
                if not await self.allowed(update):
                    return
                result=await self.call(redelivery.request,telegram_user_id=row["telegram_user_id"],order_id=oid)
                log.info("RETAIL_ADMIN actor=%s action=resend order=%s result=%s",
                    update.effective_user.id,oid,result)
                labels={"QUEUED":"درخواست ارسال ثبت شد.","PENDING":"درخواست ارسال در صف است.",
                        "COOLDOWN":"کمی بعد دوباره تلاش کنید.","UNAVAILABLE":"ارسال در دسترس نیست."}
                await q.edit_message_text(labels.get(result,"ارسال در دسترس نیست."),
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("↩️ بازگشت",
                        callback_data=_PREFIX+"sub:"+oid)]]))
            elif data == "help" or data.startswith("help:"):
                section = data.split(":", 1)[1] if ":" in data else None
                if section is not None and section not in _HELP_SECTIONS:
                    raise ValueError("unknown help section")
                text, markup = help_screen(section)
                if section == "support":
                    username = await self.call(store.support_username)
                    text += "\n\nپشتیبان فعلی: " + ("@" + escape(username) if username else "تنظیم نشده")
                await q.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
            elif data.startswith("inbounds:") or data.startswith("it:"):
                manager=getattr(context,"bot_data",{}).get("retail_inbound_manager")
                if manager is None:
                    await q.edit_message_text("اتصال فروشگاه به مرزبان فعال نیست.",reply_markup=back())
                    return
                if data.startswith("it:"):
                    _,enabled,token,page=data.split(":")
                    if enabled not in ("0","1"):
                        raise ValueError("invalid inbound action")
                    try:
                        await manager.set_tag(token,enabled=="1",lambda:self.allowed(update))
                    except ValueError:
                        await q.edit_message_text("انتخاب معتبر نیست یا آخرین ورودی فعال است. دوباره همگام‌سازی کنید.",
                            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔄 همگام‌سازی",callback_data=_PREFIX+"inbounds:0")],
                                [InlineKeyboardButton("↩️ بازگشت",callback_data=_PREFIX+"home")]]))
                        return
                else:
                    page=data.split(":")[1]
                await self.inbound_screen(q,manager,int(page))
            elif data=="holds":
                await self.hold_screen(q)
            elif data == "stats":
                stats = await self.call(storefront_stats)
                await q.edit_message_text(
                    storefront_stats_text(stats), parse_mode="HTML",
                    reply_markup=storefront_stats_keyboard())
            elif data == "report":
                customers, states = await self.call(report)
                await q.edit_message_text(
                    f"گزارش مستقل فروشگاه | از ابتدا\n\n"
                    f"مبلغ ناخالص تأییدشده: {states.get('TOTAL_TOMAN',0):,} تومان\n"
                    f"تمدید: {states.get('ACTION_RENEW_TOMAN',0):,} تومان\n"
                    f"افزایش حجم: {states.get('ACTION_ADD_VOLUME_TOMAN',0):,} تومان\n"
                    f"مشتریان دارای سفارش: {customers}\n"
                    f"پرداخت تأییدشده: {states.get('PAID',0)}\n"
                    f"تحویل‌شده: {states.get('DELIVERED',0)}\n"
                    f"مبلغ تحویل‌شده: {states.get('DELIVERED_TOMAN',0):,} تومان\n"
                    f"آماده تحویل: {states.get('READY',0)}\n"
                    f"در حال ساخت: {states.get('RUNNING',0)}\n"
                    f"در انتظار ساخت: {states.get('WAITING',0)}\n"
                    f"نیازمند بررسی: {states.get('HOLD',0)}\n"
                    f"مبلغ نیازمند بررسی: {states.get('HOLD_TOMAN',0):,} تومان\n"
                    f"در انتظار پرداخت: {states.get('PENDING_PAYMENT',0)}\n"
                    f"لغو شده: {states.get('CANCELED',0)}\n"
                    f"رسید در انتظار: {states.get('RECEIPTS_PENDING',0)}\n"
                    f"سفارش‌های پیش‌نمایش (جدا): {states.get('PREVIEW',0)}\n\n"
                    "مبالغ بر اساس تأیید دستی رسید هستند؛ در محیط تست درآمد واقعی محسوب نمی‌شوند.",
                    reply_markup=back())
            elif data=="receipts":
                items=await self.call(receipts.pending)
                buttons=[[InlineKeyboardButton(f"#{r['id']} | {r['price_toman']:,} تومان",
                    callback_data=_PREFIX+f"receipt:{r['id']}")] for r in items]
                buttons.append([InlineKeyboardButton("↩️ بازگشت",callback_data=_PREFIX+"home")])
                await q.edit_message_text("رسیدهای در انتظار بررسی" if items else "رسید در انتظاری وجود ندارد.",
                    reply_markup=InlineKeyboardMarkup(buttons))
            elif data.startswith("receipt:"):
                rid=int(data.removeprefix("receipt:"))
                r=await self.call(receipts.detail,receipt_id=rid)
                if not r or r["state"]!="PENDING":
                    await q.edit_message_text("رسید قبلاً بررسی شده یا موجود نیست.",reply_markup=back())
                    return
                # Telegram file_id belongs to the Retail bot. Send stored bytes
                # using the authenticated admin bot, without sharing tokens.
                photo=BytesIO(r["photo"])
                photo.name="receipt.jpg"
                await context.bot.send_photo(chat_id=update.effective_chat.id,photo=photo,
                    caption=f"رسید #{rid}\nپلن: {r['title']}\nمبلغ: {r['price_toman']:,} تومان\n"
                    f"مشتری: {r['telegram_user_id']}\nفقط پس از تطبیق واریز بانکی تأیید کنید.",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("✅ تأیید واریز", style="success",callback_data=_PREFIX+f"approve:{rid}"),
                         InlineKeyboardButton("❌ رد رسید", style="danger",callback_data=_PREFIX+f"reject:{rid}")]]))
            elif data.startswith(("approve:","reject:")):
                action,raw=data.split(":",1)
                rid=int(raw)
                if not await self.allowed(update):
                    return
                changed=await self.call(receipts.review,receipt_id=rid,reviewer_id=update.effective_user.id,
                    approve=action=="approve",reason=None if action=="approve" else "واریز بانکی تأیید نشد")
                await q.edit_message_caption(
                    "پرداخت تأیید شد؛ سفارش در انتظار پردازش است." if changed and action=="approve"
                    else "رسید رد شد." if changed else "رسید قبلاً بررسی شده یا معتبر نیست.",
                    reply_markup=None)
            elif data.startswith("plans:"):
                page = int(data.removeprefix("plans:"))
                if not 0 <= page <= 100000:
                    raise ValueError("invalid page")
                plans = await self.call(store.catalog)
                start = page * 8
                lines = [f"#{p['id']} | {retail.plan_label(p)}\n" +
                         (f"{p['price_toman']:,} تومان" if p["price_toman"] else "قیمت تومانی تعیین نشده")
                         for p in plans[start:start+8]]
                buttons = []
                nav = []
                if page > 0:
                    nav.append(InlineKeyboardButton("قبلی", callback_data=_PREFIX+f"plans:{page-1}"))
                if start+8 < len(plans):
                    nav.append(InlineKeyboardButton("بعدی", callback_data=_PREFIX+f"plans:{page+1}"))
                if nav:
                    buttons.append(nav)
                buttons.append([InlineKeyboardButton("↩️ بازگشت", callback_data=_PREFIX+"home")])
                await q.edit_message_text("\n\n".join(lines) or "پلن فعالی وجود ندارد.",
                    reply_markup=InlineKeyboardMarkup(buttons))
        except (ValueError, sqlite3.Error, RuntimeError, OSError):
            log.warning("RETAIL_ADMIN_REQUEST_UNAVAILABLE")
            await q.edit_message_text("فروشگاه در دسترس نیست.", reply_markup=back())


def register(app, *, master_path, retail_path):
    if not retail_path or not Path(retail_path).is_absolute():
        raise ValueError("explicit absolute Retail DB path required")
    if Path(retail_path).resolve() == Path(master_path).resolve():
        raise ValueError("Retail database must be separate")
    ui = RetailAdmin(master_path, retail_path)
    app.add_handler(CommandHandler("retail", ui.command))
    app.add_handler(CallbackQueryHandler(ui.callback, pattern=r"^nvlretailadmin:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & NoticeReplyFilter(),
                                   ui.notice_input))
    return ui
