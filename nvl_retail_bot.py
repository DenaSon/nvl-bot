"""Independent NVL Retail Telegram entrypoint.

Requires its own token and pre-initialized database. No imports from the
Legacy bot, no invoice, provisioning, Core credentials or network tasks.
"""
import argparse
import asyncio
import logging
from contextlib import contextmanager
from html import escape
import os
from pathlib import Path
import sqlite3
import uuid

from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

import nvl_retail_core_contract as core
import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_redelivery as redelivery
import nvl_retail_guides as guides
import nvl_retail_changes as changes
import nvl_retail_signup as signup

_NAMESPACE = uuid.UUID("61ccda5a-9b07-4c5d-82b5-95694f85da5b")
_TYPES = {"ssh": "SSH", "v2ray": "V2Ray نامحدود", "v2ray_vol": "V2Ray حجمی"}
_CHANGE_ACTION = {"ssh": "renew", "v2ray": "renew", "v2ray_vol": "add_volume"}


def private_user(update):
    user, chat = update.effective_user, update.effective_chat
    if (user is None or chat is None or chat.type != "private"
            or user.id != chat.id):
        return None
    return user.id


def preview_order_id(user_id, message_id, product_id, nonce=None):
    """Same confirmation is idempotent; a new selection can start a new order."""
    key = f"{user_id}:{message_id}:{product_id}"
    if nonce is not None:
        key += ":" + nonce
    return str(uuid.uuid5(_NAMESPACE, key))


@contextmanager
def connect(path):
    # mode=rw refuses missing paths and never silently creates a database.
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=5)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        store._check(conn)
        yield conn
    finally:
        conn.close()


def db_call(path, fn, **kwargs):
    with connect(path) as conn:
        return fn(conn, **kwargs)


WELCOME = ("<b>🛍 فروشگاه VPN نِوِل</b>\n\n"
           "به فروشگاه نِوِل خوش آمدید.\n\n"
           "🔐 اشتراک SSH نامحدود\n"
           "🚀 اشتراک V2Ray نامحدود\n"
           "📦 اشتراک V2Ray حجمی\n\n"
           "⚡️ خرید و تحویل خودکار\n"
           "🔄 تمدید و افزایش حجم\n"
           "📱 مدیریت آسان اشتراک‌ها\n\n"
           "برای شروع، گزینه موردنظر را انتخاب کنید.")


def menu(*, applications=False):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛒 خرید اشتراک", style="success", callback_data="retail:catalog")],
        [InlineKeyboardButton("📦 اشتراک‌های من", style="primary", callback_data="retail:services"),
         InlineKeyboardButton("📋 سفارش‌های من", style="primary", callback_data="retail:orders")],
        *([[InlineKeyboardButton("🤝 درخواست نمایندگی", callback_data="apply:begin"),
            InlineKeyboardButton("پیگیری درخواست", callback_data="apply:status")]] if applications else []),
        [InlineKeyboardButton("📚 راهنما و پشتیبانی", callback_data="retail:help")],
    ])


def home_button():
    return InlineKeyboardButton("↩️ بازگشت به منو", callback_data="retail:home")


def money(value):
    return f"{value:,} تومان" if value is not None else "—"


_FA_DIGITS = str.maketrans("0123456789,.", "۰۱۲۳۴۵۶۷۸۹٬٫")
_CATALOG_ICONS = {"ssh": "🔐", "v2ray": "🚀", "v2ray_vol": "📦"}


def fa_number(value):
    return str(value).translate(_FA_DIGITS)


def catalog_specs(plan):
    days = plan["duration_days"]
    parts = [f"{fa_number(days)} روز" if days else "بدون انقضا"]
    if plan["quota_bytes"] is not None:
        parts.append(f"{fa_number(format(plan['quota_bytes'] / 1024**3, 'g'))} گیگابایت")
    if plan["users_limit"] is not None:
        parts.append(f"{fa_number(plan['users_limit'])} کاربر")
    # Explicit RTL mark keeps the numeral/unit groups together in Telegram.
    return "\u200f" + " | ".join(parts)


def catalog_sort_key(plan):
    # Non-expiring plans come after all finite durations.
    return (plan["duration_days"] == 0, plan["duration_days"],
            plan["price_toman"], plan["id"])


def catalog_categories(plans):
    active = {p["service_type"] for p in plans}
    rows = [[InlineKeyboardButton(
        _CATALOG_ICONS[kind] + " " + _TYPES[kind], style="primary",
        callback_data=f"retail:catalog:{kind}:0")]
        for kind in _TYPES if kind in active]
    rows.append([home_button()])
    return InlineKeyboardMarkup(rows)


def order_status(order):
    if order["state"] == "CANCELED":
        return "لغو شده"
    if order["payment_state"] == "PAID":
        is_change = order.get("action", "create") != "create"
        return {"WAITING": "در انتظار اعمال تغییر" if is_change else "در انتظار ساخت",
                "RUNNING": "در حال اعمال تغییر" if is_change else "در حال ساخت",
                "HOLD": "نیازمند بررسی", "READY": "آماده تحویل",
                "DELIVERED": "تحویل داده شد"}.get(order["fulfillment_state"], "در حال بررسی")
    return {"PENDING": "رسید در انتظار بررسی", "REJECTED": "رسید رد شد"}.get(
        order.get("receipt_state"), "در انتظار پرداخت")


def page_keyboard(rows, *, page, total, prefix, back=None):
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("قبلی", callback_data=f"{prefix}:{page-1}"))
    if (page+1)*8 < total:
        nav.append(InlineKeyboardButton("بعدی", callback_data=f"{prefix}:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([back or home_button()])
    return InlineKeyboardMarkup(rows)


def page_number(raw):
    page = int(raw)
    if not 0 <= page <= 100000:
        raise ValueError("invalid page")
    return page


def customer_order_list(conn, *, telegram_user_id, delivered=False, page=0):
    """Owner-scoped pages; no credentials or Core reads in the public bot."""
    store._check(conn)
    core._integer(telegram_user_id, "telegram_user_id")
    suffix = (" AND o.action='create' AND o.checkout_mode='LIVE' AND o.payment_state='PAID'"
              " AND o.fulfillment_state='DELIVERED' AND o.service_ref IS NOT NULL") if delivered else ""
    where = " FROM orders o JOIN customers c ON c.id=o.customer_id WHERE c.telegram_user_id=?" + suffix
    total = conn.execute("SELECT COUNT(*)"+where,(telegram_user_id,)).fetchone()[0]
    rows = store._rows(conn, """SELECT o.*,
        (SELECT state FROM bank_receipts r WHERE r.order_id=o.id ORDER BY r.id DESC LIMIT 1) AS receipt_state"""
        +where+" ORDER BY o.created_at DESC,o.id DESC LIMIT 8 OFFSET ?",(telegram_user_id,page*8))
    return rows,total


def customer_order_detail(conn, *, telegram_user_id, order_id):
    store._check(conn)
    core._integer(telegram_user_id,"telegram_user_id")
    core._uuid(order_id,"order_id")
    rows=store._rows(conn, """SELECT o.*,
        (SELECT state FROM bank_receipts r WHERE r.order_id=o.id ORDER BY r.id DESC LIMIT 1) AS receipt_state,
        (SELECT state FROM retail_redelivery d WHERE d.order_id=o.id) AS redelivery_state
        FROM orders o JOIN customers c ON c.id=o.customer_id
        WHERE c.telegram_user_id=? AND o.id=?""",(telegram_user_id,order_id))
    return rows[0] if rows else None


def plan_label(plan, *, include_price=False):
    """Render actual purchased/available specifications, never a free-text title."""
    action = plan.get("action", "create")
    kind = _TYPES[plan["service_type"]]
    days = plan["duration_days"]
    parts = [kind]
    if action == "renew":
        parts = ["تمدید " + kind, f"{days} روز"]
    elif action == "add_volume":
        parts = ["افزایش حجم " + kind]
    else:
        parts.append(f"{days} روز" if days else "بدون محدودیت زمانی")
    if plan["quota_bytes"] is not None:
        parts.append(f"{plan['quota_bytes'] / 1024**3:g} گیگابایت")
    if plan["users_limit"] is not None and action == "create":
        parts.append(f"{plan['users_limit']} کاربر")
    if include_price:
        parts.append(money(plan.get("price_toman")))
    return " | ".join(parts)


def plan_text(plan, *, historical=False):
    lines = [f"<b>{escape(plan_label(plan))}</b>", "", f"🔹 نوع: {_TYPES[plan['service_type']]}"]
    days = plan["duration_days"]
    action=plan.get("action","create")
    if action=="renew":
        lines.append(f"مدت تمدید: {days} روز")
    elif action=="create":
        label="مدت خریداری‌شده" if historical else "اعتبار"
        lines.append(f"{label}: {days} روز" if days else f"{label}: بدون محدودیت زمانی")
    if plan["quota_bytes"] is not None:
        label="حجم افزوده" if action=="add_volume" else "حجم خریداری‌شده" if historical else "حجم"
        lines.append(f"{label}: {plan['quota_bytes'] / 1024**3:g} گیگابایت")
    if plan["users_limit"] is not None:
        lines.append(f"تعداد کاربر: {plan['users_limit']}")
    lines.extend(["", f"💳 مبلغ: <b>{money(plan.get('price_toman'))}</b>"])
    return "\n".join(lines)


def customer_change_options(conn, *, telegram_user_id, source_order_id):
    """Only an owned, paid, delivered and approved original order is eligible."""
    store._check(conn)
    core._integer(telegram_user_id, "telegram_user_id")
    core._uuid(source_order_id, "source_order_id")
    source = changes._source(conn, telegram_user_id, source_order_id)
    if source is None or store.status_blocked(conn,source_order_id):
        return None, []
    return source, changes.options(conn, service_type=source["service_type"])


def change_order_id(user_id, source_order_id, option_id, nonce):
    return str(uuid.uuid5(_NAMESPACE, f"change:{user_id}:{source_order_id}:{option_id}:{nonce}"))


class RetailUI:
    def __init__(self, path, *, preview_orders=False, receipt_checkout=False,
                 redelivery_customer_id=None, change_checkout_customer_id=None,
                 change_checkout_types=(), redelivery_enabled=False):
        if preview_orders and receipt_checkout:
            raise ValueError("preview and real checkout cannot run together")
        self.intake = signup.RetailSignup() if receipt_checkout else None
        self.path = path
        self.preview_orders = preview_orders
        self.receipt_checkout = receipt_checkout
        if redelivery_customer_id is not None:
            core._integer(redelivery_customer_id,"telegram_user_id")
        self.redelivery_customer_id=redelivery_customer_id
        self.redelivery_enabled=redelivery_enabled or redelivery_customer_id is not None
        self.change_checkout_types = frozenset(change_checkout_types)
        if not self.change_checkout_types <= _CHANGE_ACTION.keys():
            raise ValueError("invalid change checkout types")
        if change_checkout_customer_id is not None:
            core._integer(change_checkout_customer_id, "telegram_user_id")
        if self.change_checkout_types and not receipt_checkout:
            raise ValueError("change checkout requires receipt checkout")
        self.change_checkout_customer_id = change_checkout_customer_id

    def change_enabled(self, uid, service_type):
        return (self.receipt_checkout
                and (self.change_checkout_customer_id is None or uid == self.change_checkout_customer_id)
                and service_type in self.change_checkout_types)

    def can_redeliver(self, uid):
        return self.redelivery_enabled and (self.redelivery_customer_id is None or uid == self.redelivery_customer_id)

    def can_pay(self, uid, order):
        return (self.receipt_checkout and order is not None
                and (order["action"] == "create"
                     or (self.change_enabled(uid, order["service_type"])
                         and order["action"] == _CHANGE_ACTION.get(order["service_type"]))))

    async def read(self, fn, **kwargs):
        return await asyncio.to_thread(db_call, self.path, fn, **kwargs)

    def menu(self):
        return menu(applications=self.intake is not None)

    async def start(self, update, context):
        uid = private_user(update)
        if uid is None:
            return
        try:
            await self.read(store.register_customer, telegram_user_id=uid)
        except (sqlite3.Error, RuntimeError, OSError):
            # A temporary registration failure must not prevent normal shopping.
            logging.getLogger(__name__).warning("RETAIL_CUSTOMER_REGISTRATION_UNAVAILABLE")
        if context is not None:
            context.user_data.pop("receipt_order",None)
            context.user_data.pop("change_offer",None)
            await signup.dismiss(update.effective_message, context.user_data)
            if self.intake and getattr(context, "args", None) and context.args[0].startswith("ref_"):
                return await self.intake.handle(update, context)
        await update.effective_message.reply_text(
            WELCOME, parse_mode="HTML",
            reply_markup=self.menu())

    async def callback(self, update, context):
        q = update.callback_query
        uid = private_user(update)
        if uid is None or q.message is None:
            await q.answer("این بخش فقط در گفت‌وگوی خصوصی در دسترس است.", show_alert=True)
            return
        await q.answer()
        data = q.data
        # A receipt is only associated with the explicitly selected order.
        if context is not None:
            context.user_data.pop("receipt_order",None)
            await signup.dismiss(q.message, context.user_data)
        try:
            if data == "retail:home":
                await q.edit_message_text(WELCOME, parse_mode="HTML", reply_markup=self.menu())
                return
            if data in ("retail:help","retail:help:ssh","retail:help:v2ray"):
                kind=data.split(":")[-1] if data!="retail:help" else None
                support = await self.read(store.support_username) if kind is None else None
                title = "راهنما و پشتیبانی" if kind is None else "آموزش اتصال"
                prompt = "بخش موردنظر را انتخاب کنید." if kind is None else "برنامه موردنظر را انتخاب کنید."
                await q.edit_message_text(title + "\n\n" + prompt,
                    reply_markup=guides.menu(kind, applications=self.intake is not None, support=support))
                return
            if data.startswith("retail:guide:"):
                message,keyboard=guides.detail(data.removeprefix("retail:guide:"),
                    applications=self.intake is not None)
                await q.edit_message_text(message,parse_mode="HTML",reply_markup=keyboard)
                return
            if data == "retail:catalog" or data.startswith("retail:catalog:"):
                plans = [p for p in await self.read(store.catalog) if p["price_toman"] is not None]
                parts = data.split(":")
                # Old numeric pagination buttons return to the new category menu.
                if len(parts) == 2 or (len(parts) == 3 and parts[2].isdigit()):
                    await q.edit_message_text(
                        "<b>🛒 خرید اشتراک</b>\n\nنوع اشتراک را انتخاب کنید."
                        if plans else "فعلاً پلنی فعال نیست.",
                        parse_mode="HTML", reply_markup=catalog_categories(plans))
                    return
                if len(parts) != 4 or parts[2] not in _TYPES:
                    raise ValueError("invalid catalog category")
                kind, page = parts[2], page_number(parts[3])
                plans = sorted((p for p in plans if p["service_type"] == kind),
                               key=catalog_sort_key)
                rows = []
                for p in plans[page*8:page*8+8]:
                    callback = f"retail:plan:{p['id']}"
                    rows.append([
                        InlineKeyboardButton(catalog_specs(p), style="primary", callback_data=callback),
                        InlineKeyboardButton("\u200f"+fa_number(money(p["price_toman"])),
                                             style="primary", callback_data=callback),
                    ])
                await q.edit_message_text(
                    f"<b>{_CATALOG_ICONS[kind]} پلن‌های {_TYPES[kind]}</b>\n\n"
                    + ("پلن موردنظر را انتخاب کنید." if plans else "فعلاً پلنی در این دسته فعال نیست."),
                    parse_mode="HTML", reply_markup=page_keyboard(
                        rows, page=page, total=len(plans), prefix=f"retail:catalog:{kind}",
                        back=InlineKeyboardButton("↩️ انتخاب نوع اشتراک", callback_data="retail:catalog")))
                return
            if (data in ("retail:orders","retail:services")
                    or data.startswith(("retail:orders:","retail:services:"))):
                delivered=data.startswith("retail:services")
                prefix="retail:services" if delivered else "retail:orders"
                page=page_number(data.rsplit(":",1)[1]) if data!=prefix else 0
                rows,total=await self.read(customer_order_list,telegram_user_id=uid,
                                           delivered=delivered,page=page)
                buttons=[[InlineKeyboardButton(f"{plan_label(o)} | {order_status(o)}", style="primary",
                    callback_data=f"retail:order:{o['id']}")] for o in rows]
                heading="<b>📦 اشتراک‌های من</b>" if delivered else "<b>📋 سفارش‌های من</b>"
                if not rows:
                    heading += "\n\n"+("اشتراکی تحویل داده نشده است." if delivered else "سفارشی ثبت نشده است.")
                    if page==0:
                        buttons.append([InlineKeyboardButton("🛒 خرید اشتراک", style="success",callback_data="retail:catalog")])
                await q.edit_message_text(heading,parse_mode="HTML",reply_markup=page_keyboard(
                    buttons,page=page,total=total,prefix=prefix))
                return
            if data.startswith("retail:order:"):
                oid=data.removeprefix("retail:order:")
                order=await self.read(customer_order_detail,telegram_user_id=uid,order_id=oid)
                if order is None:
                    await q.edit_message_text("سفارش در دسترس نیست.",reply_markup=self.menu())
                    return
                buttons=[]
                notice=""
                if (order["action"]=="create" and self.can_redeliver(uid) and order["checkout_mode"]=="LIVE"
                        and order["payment_method"]=="RECEIPT" and order["payment_state"]=="PAID"
                        and order["fulfillment_state"]=="DELIVERED" and order["service_ref"]
                        and order["receipt_state"]=="APPROVED"):
                    buttons.append([InlineKeyboardButton("🔗 دریافت اطلاعات اتصال", style="primary",
                        callback_data=f"retail:resend:{oid}")])
                    if order["redelivery_state"]=="FAILED":
                        notice="\nارسال ناموفق بود؛ دوباره تلاش کنید."
                if self.change_enabled(uid, order["service_type"]) and order["action"] == "create":
                    source, options = await self.read(customer_change_options,
                        telegram_user_id=uid, source_order_id=oid)
                    if source and options:
                        label = "افزایش حجم" if order["service_type"] == "v2ray_vol" else "تمدید اشتراک"
                        buttons.append([InlineKeyboardButton("➕ "+label, style="success", callback_data=f"retail:change:{oid}:0")])
                if (order["state"]=="PENDING_PAYMENT" and order["payment_state"]=="UNPAID"
                        and order["receipt_state"]!="PENDING" and order["checkout_id"] is None):
                    if self.can_pay(uid, order) and order["checkout_mode"]=="LIVE" and order["payment_method"]=="RECEIPT":
                        buttons.append([InlineKeyboardButton("📤 ارسال رسید", style="success",callback_data=f"retail:receipt:{oid}")])
                    buttons.append([InlineKeyboardButton("❌ لغو سفارش", style="danger",callback_data=f"retail:cancel:{oid}")])
                if order["action"]=="create" and order["fulfillment_state"]=="DELIVERED":
                    kind="ssh" if order["service_type"]=="ssh" else "v2ray"
                    buttons.append([InlineKeyboardButton("📚 آموزش اتصال",callback_data=f"retail:help:{kind}")])
                buttons.append([InlineKeyboardButton("📋 سفارش‌های من", style="primary",callback_data="retail:orders")])
                buttons.append([home_button()])
                historical=(order["action"]=="create" and order["fulfillment_state"]=="DELIVERED")
                if historical:
                    notice+="\nمدت خریداری‌شده، اعتبار باقی‌مانده فعلی نیست."
                    if any(b.callback_data==f"retail:resend:{oid}" for row in buttons for b in row):
                        notice+="\nبرای مشاهده اعتبار فعلی، دریافت اطلاعات اتصال را بزنید."
                await q.edit_message_text(plan_text(order,historical=historical)+"\nوضعیت: "+order_status(order)+notice,
                    parse_mode="HTML",reply_markup=InlineKeyboardMarkup(buttons))
                return
            if data.startswith("retail:change:"):
                if context is None:
                    raise ValueError("missing change context")
                source_id, raw_page = data.removeprefix("retail:change:").split(":")
                page = page_number(raw_page)
                source, options = await self.read(customer_change_options,
                    telegram_user_id=uid, source_order_id=source_id)
                if not source or not self.change_enabled(uid, source["service_type"]):
                    raise ValueError("change unavailable")
                if not await self.read(receipts.card):
                    await q.edit_message_text("پرداخت فعلاً در دسترس نیست.", reply_markup=self.menu())
                    return
                visible = options[page*8:page*8+8]
                nonce = uuid.uuid4().hex[:16]
                context.user_data["change_offer"] = {
                    "uid": uid, "source": source_id, "nonce": nonce,
                    "options": [o["id"] for o in visible]}
                unit = "گیگابایت" if source["service_type"] == "v2ray_vol" else "روز"
                rows = [[InlineKeyboardButton(
                    f"{o['quantity']} {unit} | {money(o['price_toman'])}", style="success",
                    callback_data=f"retail:change-buy:{nonce}:{o['id']}")] for o in visible]
                await q.edit_message_text(
                    ("تعرفه را انتخاب کنید؛ با انتخاب آن سفارش ثبت می‌شود."
                     if visible else "تعرفه فعالی در دسترس نیست."),
                    reply_markup=page_keyboard(rows, page=page, total=len(options),
                        prefix=f"retail:change:{source_id}",
                        back=InlineKeyboardButton("بازگشت به اشتراک", callback_data=f"retail:order:{source_id}")))
                return
            if data.startswith("retail:change-buy:"):
                if context is None:
                    raise ValueError("missing change context")
                nonce, raw_option = data.removeprefix("retail:change-buy:").split(":")
                option_id = int(raw_option)
                core._integer(option_id, "option_id")
                offer = context.user_data.get("change_offer")
                if (not offer or offer["uid"] != uid or offer["nonce"] != nonce
                        or option_id not in offer["options"]):
                    raise ValueError("expired change selection")
                source_id = offer["source"]
                source, _ = await self.read(customer_change_options,
                    telegram_user_id=uid, source_order_id=source_id)
                if not source or not self.change_enabled(uid, source["service_type"]):
                    raise ValueError("change unavailable")
                if not await self.read(receipts.card):
                    await q.edit_message_text("پرداخت فعلاً در دسترس نیست.", reply_markup=self.menu())
                    return
                oid = change_order_id(uid, source_id, option_id, nonce)
                await self.read(changes.create_change_order, telegram_user_id=uid,
                    source_order_id=source_id, option_id=option_id, order_id=oid,
                    checkout_mode="LIVE", live_ready=True)
                await self.receipt_prompt(q, context, uid, oid)
                return
            if data in ("retail:connecthelp:ssh","retail:connecthelp:v2ray"):
                kind=data.rsplit(":",1)[1]
                await q.message.reply_text("آموزش اتصال\n\nبرنامه موردنظر را انتخاب کنید.",
                    reply_markup=guides.menu(kind))
                return
            if data.startswith(("retail:qr:","retail:link:")):
                _,action,oid=data.split(":",2)
                if not self.can_redeliver(uid):
                    await q.message.reply_text("درخواست در دسترس نیست.")
                    return
                try:
                    result=await self.read(redelivery.request,telegram_user_id=uid,order_id=oid,kind=action.upper())
                except (ValueError, core.OperationConflict):
                    result="UNAVAILABLE"
                except (sqlite3.Error, RuntimeError):
                    result="TEMPORARY_ERROR"
                message={"QUEUED":"درخواست ثبت شد؛ اطلاعات اتصال ارسال می‌شود.",
                         "PENDING":"درخواست قبلی در حال پردازش است.",
                         "COOLDOWN":"برای جلوگیری از ارسال تکراری، تا یک دقیقه بعد دوباره تلاش کنید.",
                         "TEMPORARY_ERROR":"فروشگاه موقتاً در دسترس نیست؛ دوباره تلاش کنید."}.get(result,"اشتراک در دسترس نیست.")
                # This callback can originate from a protected QR photo/document.
                # Never edit or remove the delivered connection message.
                await q.message.reply_text(message)
                return
            if data.startswith("retail:resend:"):
                oid=data.removeprefix("retail:resend:")
                if not self.can_redeliver(uid):
                    await q.edit_message_text("درخواست در دسترس نیست.",reply_markup=self.menu())
                    return
                result=await self.read(redelivery.request,telegram_user_id=uid,order_id=oid)
                message={"QUEUED":"درخواست ارسال اطلاعات اتصال ثبت شد.",
                         "PENDING":"درخواست شما در حال بررسی است.",
                         "COOLDOWN":"لطفاً کمی بعد دوباره تلاش کنید."}.get(result,"اشتراک در دسترس نیست.")
                await q.edit_message_text(message,reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("📦 اشتراک‌های من", style="primary",callback_data="retail:services")],[home_button()]]))
                return
            if data.startswith("retail:cancel:"):
                oid = data.removeprefix("retail:cancel:")
                changed = await self.read(store.cancel_order, telegram_user_id=uid, order_id=oid)
                await q.edit_message_text("سفارش لغو شد." if changed else "سفارش قابل لغو نیست.",
                                          reply_markup=self.menu())
                return
            if data.startswith("retail:receipt:"):
                oid = data.removeprefix("retail:receipt:")
                await self.receipt_prompt(q,context,uid,oid)
                return
            for prefix in ("retail:plan:", "retail:confirm:"):
                if not data.startswith(prefix):
                    continue
                raw=data.removeprefix(prefix)
                pieces=raw.split(":")
                if len(pieces)>2 or (prefix=="retail:plan:" and len(pieces)!=1):
                    raise ValueError("invalid selection")
                pid=int(pieces[0])
                nonce=pieces[1] if len(pieces)==2 else None
                if nonce is not None:
                    if len(nonce)!=16 or any(ch not in "0123456789abcdef" for ch in nonce):
                        raise ValueError("invalid selection token")
                core._integer(pid, "product_id")
                if prefix == "retail:plan:":
                    plans = await self.read(store.catalog)
                    plan = next((p for p in plans if p["id"] == pid), None)
                    if plan is None or plan["price_toman"] is None:
                        await q.edit_message_text("پلن در دسترس نیست.", reply_markup=self.menu())
                        return
                    buttons = []
                    if self.preview_orders or self.receipt_checkout:
                        buttons.append([InlineKeyboardButton("🛒 خرید اشتراک" if self.receipt_checkout else "ثبت سفارش آزمایشی", style="success",
                            callback_data=f"retail:confirm:{pid}:{uuid.uuid4().hex[:16]}")])
                    buttons.append([InlineKeyboardButton("↩️ بازگشت به پلن‌ها",
                        callback_data=f"retail:catalog:{plan['service_type']}:0")])
                    await q.edit_message_text(plan_text(plan) + ("" if self.receipt_checkout else "\n\nپرداخت فعال نیست."),
                        parse_mode="HTML",reply_markup=InlineKeyboardMarkup(buttons))
                    return
                if not self.preview_orders and not self.receipt_checkout:
                    await q.edit_message_text("ثبت سفارش هنوز فعال نیست.", reply_markup=self.menu())
                    return
                oid = preview_order_id(uid, q.message.message_id, pid, nonce)
                if self.receipt_checkout and not await self.read(receipts.card):
                    await q.edit_message_text("پرداخت فعلاً در دسترس نیست.",reply_markup=self.menu())
                    return
                order = await self.read(store.create_order, telegram_user_id=uid,
                                        product_id=pid, order_id=oid,
                                        payment_method="RECEIPT",
                                        checkout_mode="LIVE" if self.receipt_checkout else "PREVIEW")
                if self.receipt_checkout:
                    await self.receipt_prompt(q,context,uid,oid)
                    return
                await q.edit_message_text(
                    plan_text(order) + "\n\nسفارش آزمایشی ثبت شد؛ مبلغی دریافت نمی‌شود."
                    if order["state"] == "PENDING_PAYMENT" else "این سفارش قبلاً لغو شده است.",
                    parse_mode="HTML",reply_markup=self.menu())
                return
            await q.edit_message_text("گزینه معتبر نیست.", reply_markup=self.menu())
        except (ValueError, core.OperationConflict):
            await q.edit_message_text("درخواست معتبر نیست یا پلن در دسترس نیست.", reply_markup=self.menu())
        except (sqlite3.Error, RuntimeError):
            await q.edit_message_text("فروشگاه موقتاً در دسترس نیست.", reply_markup=self.menu())


    async def receipt_prompt(self,q,context,uid,oid):
        if not self.receipt_checkout:
            await q.edit_message_text("ارسال رسید فعال نیست.",reply_markup=self.menu())
            return
        order = await self.read(receipts.order,telegram_user_id=uid,order_id=oid)
        card = await self.read(receipts.card)
        if (not self.can_pay(uid, order) or not card or order["checkout_mode"]!="LIVE"
                or order["state"]!="PENDING_PAYMENT" or order["payment_state"]!="UNPAID"
                or order["checkout_id"] is not None or context is None):
            await q.edit_message_text("سفارش قابل پرداخت نیست.",reply_markup=self.menu())
            return
        if order["receipt_state"]=="PENDING":
            await q.edit_message_text("رسید این سفارش در انتظار بررسی است. دوباره پرداخت نکنید.",reply_markup=self.menu())
            return
        context.user_data["receipt_order"] = oid
        await q.edit_message_text(
            f"<b>پرداخت سفارش</b>\n\n{escape(plan_label(order))}\nمبلغ: <b>{money(order['price_toman'])}</b>\n\n"
            f"شماره کارت: <code>{escape(card[0])}</code>\nبه نام: {escape(card[1])}\n"
            + ("رسید قبلی رد شده است. از پرداخت مجدد خودداری کنید و ابتدا وضعیت واریز را بررسی کنید.\n"
             if order["receipt_state"]=="REJECTED" else "")
            + "پس از پرداخت، تصویر رسید را ارسال کنید.",
            parse_mode="HTML",reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📋 کپی شماره کارت", copy_text=CopyTextButton(text=card[0]))],
                [home_button()]]))

    async def photo(self,update,context):
        uid=private_user(update)
        if uid is None or not self.receipt_checkout:
            return
        msg=update.effective_message
        oid=context.user_data.get("receipt_order")
        if not oid:
            await msg.reply_text("ابتدا سفارش را از بخش سفارش‌های من انتخاب کنید.",reply_markup=self.menu())
            return
        try:
            order = await self.read(receipts.order, telegram_user_id=uid, order_id=oid)
            if not self.can_pay(uid, order):
                raise ValueError("receipt checkout unavailable")
            photo=msg.photo[-1]
            if photo.file_size is None or not 1<=photo.file_size<=2097152:
                raise ValueError("invalid size")
            remote=await photo.get_file()
            if remote.file_size is None or not 1<=remote.file_size<=2097152:
                raise ValueError("invalid size")
            data=bytes(await remote.download_as_bytearray())
            await self.read(receipts.submit,telegram_user_id=uid,order_id=oid,
                            file_unique_id=photo.file_unique_id,photo=data)
        except (ValueError,core.OperationConflict):
            await msg.reply_text("رسید قابل ثبت نیست؛ سفارش و تصویر را بررسی کنید.",reply_markup=self.menu())
            return
        except (sqlite3.Error,RuntimeError,OSError,TelegramError):
            await msg.reply_text("ثبت رسید موقتاً در دسترس نیست.",reply_markup=self.menu())
            return
        context.user_data.pop("receipt_order",None)
        await msg.reply_text("رسید ثبت شد و در انتظار بررسی است.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📋 پیگیری سفارش", style="primary",callback_data=f"retail:order:{oid}")],[home_button()]]))


def build_application(token, path, *, preview_orders=False, receipt_checkout=False,
                      redelivery_customer_id=None, change_checkout_customer_id=None,
                      change_checkout_types=(), redelivery_enabled=False):
    # Do not silently use the Legacy token or database.
    if not token or not path:
        raise ValueError("explicit Retail token and DB required")
    with connect(path):
        pass
    ui = RetailUI(path, preview_orders=preview_orders, receipt_checkout=receipt_checkout,
                  redelivery_customer_id=redelivery_customer_id,
                  change_checkout_customer_id=change_checkout_customer_id,
                  change_checkout_types=change_checkout_types, redelivery_enabled=redelivery_enabled)
    builder = Application.builder().token(token).concurrent_updates(False)
    if receipt_checkout:
        from nvl_retail_notifications import start, stop, customer_tick
        async def post_init(app):
            start(app, customer_tick, path)
        builder = builder.post_init(post_init).post_stop(stop)
    app = builder.build()
    app.add_handler(CommandHandler("start", ui.start))
    app.add_handler(CallbackQueryHandler(ui.callback, pattern=r"^retail:"))
    if ui.intake:
        app.add_handler(CallbackQueryHandler(ui.intake.handle, pattern=r"^apply:"))
        app.add_handler(CommandHandler("cancel", ui.intake.handle))
        app.add_handler(MessageHandler(filters.CONTACT | (filters.TEXT & ~filters.COMMAND), ui.intake.handle))
    app.add_handler(MessageHandler(filters.PHOTO,ui.photo))
    return app


def main():
    parser = argparse.ArgumentParser(description="NVL Retail bot")
    parser.add_argument("--init-db", action="store_true")
    parser.add_argument("--migrate-db", action="store_true")
    args = parser.parse_args()
    path = os.environ.get("NVL_RETAIL_DB")
    if not path or not Path(path).is_absolute():
        parser.error("NVL_RETAIL_DB must be an explicit absolute path")
    if args.init_db and args.migrate_db:
        parser.error("choose one database operation")
    if args.migrate_db:
        conn=sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw",uri=True)
        try:
            store.initialize(conn)
        finally:
            conn.close()
        return
    if args.init_db:
        # Exclusive file creation prevents initialization of an existing DB.
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        conn = sqlite3.connect(path)
        try:
            store.initialize(conn)
        finally:
            conn.close()
        return
    token = os.environ.get("NVL_RETAIL_TOKEN")
    if not token:
        parser.error("NVL_RETAIL_TOKEN is required")
    enabled = os.environ.get("NVL_RETAIL_ENABLED") == "1"
    app = build_application(token, path,
        preview_orders=not enabled and os.environ.get("NVL_RETAIL_PREVIEW_ORDERS") == "1",
        receipt_checkout=enabled,
        change_checkout_types=tuple(_CHANGE_ACTION) if enabled else (),
        redelivery_enabled=enabled)
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
