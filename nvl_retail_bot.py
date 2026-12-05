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
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

import nvl_retail_core_contract as core
import nvl_retail_store as store
import nvl_retail_receipts as receipts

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
    lines.append(f"قیمت: {plan['price_toman']:,} تومان" if plan.get("price_toman") else "قیمت تومانی تعیین نشده")
    return "\n".join(lines)


class RetailUI:
    def __init__(self, path, *, preview_orders=False, receipt_checkout=False):
        if preview_orders and receipt_checkout:
            raise ValueError("preview and real checkout cannot run together")
        self.path = path
        self.preview_orders = preview_orders
        self.receipt_checkout = receipt_checkout

    async def read(self, fn, **kwargs):
        return await asyncio.to_thread(db_call, self.path, fn, **kwargs)

    async def start(self, update, context):
        if private_user(update) is None:
            return
        await update.effective_message.reply_text(
            "به فروشگاه NVL خوش آمدید." if self.receipt_checkout else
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
                    "پلن را انتخاب کنید و رسید را برای بررسی ارسال کنید." if self.receipt_checkout else
                    "نسخه آزمایشی فروشگاه؛ هیچ مبلغی دریافت نمی‌شود.",
                    reply_markup=InlineKeyboardMarkup([[home_button()]]))
                return
            if data == "retail:catalog":
                plans = [p for p in await self.read(store.catalog) if p["price_toman"] is not None]
                # Keep the first screen bounded for the MVP.
                rows = [[InlineKeyboardButton(f"{p['title']} | {p['price_toman']:,} تومان",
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
                    f"{i+1}. {o['title']}\n{(format(o['price_toman'], ',')+' تومان') if o['price_toman'] else 'سفارش قدیمی'} | "
                    + ({"WAITING":"پرداخت تأیید شد؛ در انتظار ساخت","RUNNING":"در حال ساخت",
                        "HOLD":"نیازمند بررسی","READY":"آماده تحویل","DELIVERED":"تحویل داده شد"}
                        .get(o["fulfillment_state"],"در حال بررسی") if o["payment_state"]=="PAID"
                       else _STATES.get(o['state'], 'در حال بررسی'))
                    for i,o in enumerate(rows))
                buttons = []
                for i,o in enumerate(rows):
                    if o["state"] == "PENDING_PAYMENT" and o["payment_state"] == "UNPAID":
                        if self.receipt_checkout and o["checkout_mode"]=="LIVE" and o["payment_method"]=="RECEIPT":
                            buttons.append([InlineKeyboardButton(f"ارسال رسید سفارش {i+1}",callback_data=f"retail:receipt:{o['id']}")])
                        buttons.append([InlineKeyboardButton(f"لغو سفارش {i+1}",callback_data=f"retail:cancel:{o['id']}")])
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
            if data.startswith("retail:receipt:"):
                oid = data.removeprefix("retail:receipt:")
                await self.receipt_prompt(q,context,uid,oid)
                return
            for prefix in ("retail:plan:", "retail:confirm:"):
                if not data.startswith(prefix):
                    continue
                pid = int(data.removeprefix(prefix))
                core._integer(pid, "product_id")
                if prefix == "retail:plan:":
                    plans = await self.read(store.catalog)
                    plan = next((p for p in plans if p["id"] == pid), None)
                    if plan is None or plan["price_toman"] is None:
                        await q.edit_message_text("پلن در دسترس نیست.", reply_markup=menu())
                        return
                    buttons = []
                    if self.preview_orders or self.receipt_checkout:
                        buttons.append([InlineKeyboardButton("ثبت سفارش" if self.receipt_checkout else "ثبت سفارش آزمایشی",
                            callback_data=f"retail:confirm:{pid}")])
                    buttons.append([home_button()])
                    await q.edit_message_text(plan_text(plan) + ("" if self.receipt_checkout else "\n\nپرداخت فعال نیست."),
                        reply_markup=InlineKeyboardMarkup(buttons))
                    return
                if not self.preview_orders and not self.receipt_checkout:
                    await q.edit_message_text("ثبت سفارش هنوز فعال نیست.", reply_markup=menu())
                    return
                oid = preview_order_id(uid, q.message.message_id, pid)
                if self.receipt_checkout and not await self.read(receipts.card):
                    await q.edit_message_text("پرداخت فعلاً در دسترس نیست.",reply_markup=menu())
                    return
                order = await self.read(store.create_order, telegram_user_id=uid,
                                        product_id=pid, order_id=oid,
                                        payment_method="RECEIPT",
                                        checkout_mode="LIVE" if self.receipt_checkout else "PREVIEW")
                if self.receipt_checkout:
                    await self.receipt_prompt(q,context,uid,oid)
                    return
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


    async def receipt_prompt(self,q,context,uid,oid):
        if not self.receipt_checkout:
            await q.edit_message_text("ارسال رسید فعال نیست.",reply_markup=menu())
            return
        order = await self.read(receipts.order,telegram_user_id=uid,order_id=oid)
        card = await self.read(receipts.card)
        if (not order or not card or order["checkout_mode"]!="LIVE"
                or order["state"]!="PENDING_PAYMENT" or order["payment_state"]!="UNPAID"):
            await q.edit_message_text("سفارش قابل پرداخت نیست.",reply_markup=menu())
            return
        if order["receipt_state"]=="PENDING":
            await q.edit_message_text("رسید این سفارش در انتظار بررسی است. دوباره پرداخت نکنید.",reply_markup=menu())
            return
        context.user_data["receipt_order"] = oid
        await q.edit_message_text(
            f"{plan_text(order)}\n\nشماره کارت: {card[0]}\nبه نام: {card[1]}\n"
            + ("رسید قبلی رد شده است. از پرداخت مجدد خودداری کنید و ابتدا وضعیت واریز را بررسی کنید.\n"
             if order["receipt_state"]=="REJECTED" else "")
            + "پس از پرداخت، تصویر رسید را برای همین سفارش ارسال کنید.",
            reply_markup=InlineKeyboardMarkup([[home_button()]]))

    async def photo(self,update,context):
        uid=private_user(update)
        if uid is None or not self.receipt_checkout:
            return
        msg=update.effective_message
        oid=context.user_data.get("receipt_order")
        if not oid:
            await msg.reply_text("ابتدا سفارش را از بخش سفارش‌های من انتخاب کنید.",reply_markup=menu())
            return
        try:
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
            await msg.reply_text("رسید قابل ثبت نیست؛ سفارش و تصویر را بررسی کنید.",reply_markup=menu())
            return
        except (sqlite3.Error,RuntimeError,OSError,TelegramError):
            await msg.reply_text("ثبت رسید موقتاً در دسترس نیست.",reply_markup=menu())
            return
        context.user_data.pop("receipt_order",None)
        await msg.reply_text("رسید ثبت شد و در انتظار بررسی سوپرادمین است.",reply_markup=menu())


def build_application(token, path, *, preview_orders=False, receipt_checkout=False):
    # Do not silently use the Legacy token or database.
    if not token or not path:
        raise ValueError("explicit Retail token and DB required")
    with connect(path):
        pass
    ui = RetailUI(path, preview_orders=preview_orders, receipt_checkout=receipt_checkout)
    builder = Application.builder().token(token).concurrent_updates(False)
    if receipt_checkout:
        from nvl_retail_notifications import start, stop, customer_tick
        async def post_init(app):
            start(app, customer_tick, path)
        builder = builder.post_init(post_init).post_stop(stop)
    app = builder.build()
    app.add_handler(CommandHandler("start", ui.start))
    app.add_handler(CallbackQueryHandler(ui.callback, pattern=r"^retail:"))
    app.add_handler(MessageHandler(filters.PHOTO,ui.photo))
    return app


def main():
    parser = argparse.ArgumentParser(description="NVL Retail preview bot")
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
    if os.environ.get("NVL_RETAIL_PREVIEW") != "1":
        parser.error("preview runtime requires NVL_RETAIL_PREVIEW=1")
    app = build_application(token, path,
        preview_orders=os.environ.get("NVL_RETAIL_PREVIEW_ORDERS") == "1")
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
