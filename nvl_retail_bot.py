"""Independent NVL Retail Telegram entrypoint (catalog/order preview only).

Requires its own token and pre-initialized database. No imports from the
Legacy bot, no invoice, provisioning, Core credentials or network tasks.
"""
import argparse
import asyncio
from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import uuid

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CallbackQueryHandler, CommandHandler

import nvl_retail_core_contract as core
import nvl_retail_store as store

_NAMESPACE = uuid.UUID("61ccda5a-9b07-4c5d-82b5-95694f85da5b")
_TYPES = {"ssh": "SSH", "v2ray": "V2Ray نامحدود", "v2ray_vol": "V2Ray حجمی"}
_STATES = {"PENDING_PAYMENT": "در انتظار پرداخت", "CANCELED": "لغو شده"}


def private_user(update):
    user, chat = update.effective_user, update.effective_chat
    if (user is None or chat is None or chat.type != "private"
            or user.id != chat.id):
        return None
    return user.id


def preview_order_id(user_id, message_id, product_id):
    """Same confirmation message cannot create multiple orders on replay."""
    return str(uuid.uuid5(_NAMESPACE, f"{user_id}:{message_id}:{product_id}"))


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


def menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("خرید اشتراک", callback_data="retail:catalog")],
        [InlineKeyboardButton("سفارش‌های من", callback_data="retail:orders")],
        [InlineKeyboardButton("راهنما", callback_data="retail:help")],
    ])


def home_button():
    return InlineKeyboardButton("بازگشت به منو", callback_data="retail:home")


def plan_text(plan):
    lines = [plan["title"], _TYPES[plan["service_type"]]]
    days = plan["duration_days"]
    lines.append(f"اعتبار: {days} روز" if days else "اعتبار: بدون محدودیت زمانی")
    if plan["quota_bytes"] is not None:
        lines.append(f"حجم: {plan['quota_bytes'] / 1024**3:g} گیگابایت")
    if plan["users_limit"] is not None:
        lines.append(f"تعداد کاربر: {plan['users_limit']}")
    lines.append(f"قیمت: {plan['price_stars']} ستاره")
    return "\n".join(lines)


class RetailUI:
    def __init__(self, path, *, preview_orders=False):
        self.path = path
        self.preview_orders = preview_orders

    async def read(self, fn, **kwargs):
        return await asyncio.to_thread(db_call, self.path, fn, **kwargs)

    async def start(self, update, context):
        if private_user(update) is None:
            return
        await update.effective_message.reply_text(
            "به فروشگاه NVL خوش آمدید.\nنسخه آزمایشی؛ پرداخت و تحویل هنوز فعال نیست.",
            reply_markup=menu())

    async def callback(self, update, context):
        q = update.callback_query
        uid = private_user(update)
        if uid is None or q.message is None:
            await q.answer("این بخش فقط در گفت‌وگوی خصوصی در دسترس است.", show_alert=True)
            return
        await q.answer()
        data = q.data
        try:
            if data == "retail:home":
                await q.edit_message_text("فروشگاه NVL", reply_markup=menu())
                return
            if data == "retail:help":
                await q.edit_message_text(
                    "نسخه آزمایشی فروشگاه؛ هیچ مبلغی دریافت نمی‌شود.",
                    reply_markup=InlineKeyboardMarkup([[home_button()]]))
                return
            if data == "retail:catalog":
                plans = await self.read(store.catalog)
                # Keep the first screen bounded for the MVP.
                rows = [[InlineKeyboardButton(f"{p['title']} | {p['price_stars']} ⭐",
                        callback_data=f"retail:plan:{p['id']}")] for p in plans[:20]]
                rows.append([home_button()])
                await q.edit_message_text("پلن‌های فروشگاه" if plans else "فعلاً پلنی فعال نیست.",
                                          reply_markup=InlineKeyboardMarkup(rows))
                return
            if data == "retail:orders":
                orders = await self.read(store.customer_orders, telegram_user_id=uid)
                # Bounded Telegram message; no private data beyond this owner.
                rows = orders[:10]
                content = "\n\n".join(
                    f"{o['title']}\n{o['price_stars']} ستاره | {_STATES.get(o['state'], 'در حال بررسی')}"
                    for o in rows)
                buttons = [[InlineKeyboardButton(f"لغو سفارش {i + 1}",
                    callback_data=f"retail:cancel:{o['id']}")]
                    for i, o in enumerate(rows) if o["state"] == "PENDING_PAYMENT"]
                buttons.append([home_button()])
                await q.edit_message_text(content or "سفارشی ثبت نشده است.",
                                          reply_markup=InlineKeyboardMarkup(buttons))
                return
            if data.startswith("retail:cancel:"):
                oid = data.removeprefix("retail:cancel:")
                changed = await self.read(store.cancel_order, telegram_user_id=uid, order_id=oid)
                await q.edit_message_text("سفارش لغو شد." if changed else "سفارش قابل لغو نیست.",
                                          reply_markup=menu())
                return
            for prefix in ("retail:plan:", "retail:confirm:"):
                if not data.startswith(prefix):
                    continue
                pid = int(data.removeprefix(prefix))
                core._integer(pid, "product_id")
                if prefix == "retail:plan:":
                    plans = await self.read(store.catalog)
                    plan = next((p for p in plans if p["id"] == pid), None)
                    if plan is None:
                        await q.edit_message_text("پلن در دسترس نیست.", reply_markup=menu())
                        return
                    buttons = []
                    if self.preview_orders:
                        buttons.append([InlineKeyboardButton("ثبت سفارش آزمایشی",
                            callback_data=f"retail:confirm:{pid}")])
                    buttons.append([home_button()])
                    await q.edit_message_text(plan_text(plan) + "\n\nپرداخت فعال نیست.",
                        reply_markup=InlineKeyboardMarkup(buttons))
                    return
                if not self.preview_orders:
                    await q.edit_message_text("ثبت سفارش هنوز فعال نیست.", reply_markup=menu())
                    return
                oid = preview_order_id(uid, q.message.message_id, pid)
                order = await self.read(store.create_order, telegram_user_id=uid,
                                        product_id=pid, order_id=oid)
                await q.edit_message_text(
                    plan_text(order) + "\n\nسفارش آزمایشی ثبت شد. هیچ پرداختی انجام نشده است."
                    if order["state"] == "PENDING_PAYMENT" else "این سفارش قبلاً لغو شده است.",
                    reply_markup=menu())
                return
            await q.edit_message_text("گزینه معتبر نیست.", reply_markup=menu())
        except (ValueError, core.OperationConflict):
            await q.edit_message_text("درخواست معتبر نیست یا پلن در دسترس نیست.", reply_markup=menu())
        except (sqlite3.Error, RuntimeError):
            await q.edit_message_text("فروشگاه موقتاً در دسترس نیست.", reply_markup=menu())


def build_application(token, path, *, preview_orders=False):
    # Do not silently use the Legacy token or database.
    if not token or not path:
        raise ValueError("explicit Retail token and DB required")
    with connect(path):
        pass
    ui = RetailUI(path, preview_orders=preview_orders)
    app = Application.builder().token(token).concurrent_updates(False).build()
    app.add_handler(CommandHandler("start", ui.start))
    app.add_handler(CallbackQueryHandler(ui.callback, pattern=r"^retail:"))
    return app


def main():
    parser = argparse.ArgumentParser(description="NVL Retail preview bot")
    parser.add_argument("--init-db", action="store_true")
    args = parser.parse_args()
    path = os.environ.get("NVL_RETAIL_DB")
    if not path or not Path(path).is_absolute():
        parser.error("NVL_RETAIL_DB must be an explicit absolute path")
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
    if os.environ.get("NVL_RETAIL_PREVIEW") != "1":
        parser.error("preview runtime requires NVL_RETAIL_PREVIEW=1")
    app = build_application(token, path,
        preview_orders=os.environ.get("NVL_RETAIL_PREVIEW_ORDERS") == "1")
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
