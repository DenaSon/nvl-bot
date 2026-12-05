"""Optional superadmin-only storefront management in the existing NVL bot.

No Legacy state or schema writes. All management operations use the separate
Retail database; the existing superadmin authority is read on every update.
"""
import asyncio
import logging
from io import BytesIO
from pathlib import Path
import sqlite3

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import CallbackQueryHandler, CommandHandler

import nvl_retail_bot as retail
import nvl_retail_store as store
import nvl_retail_receipts as receipts
import nvl_retail_changes as changes
import nvl_retail_core_contract as core
from nvl_superadmin_access import is_private_superadmin

log = logging.getLogger(__name__)
_PREFIX = "nvlretailadmin:"
_HELP = (
    "مدیریت پلن‌ها\n\n"
    "ثبت پلن مدت‌دار:\n"
    "/retail add ssh 30 2 100000 نام پلن\n"
    "/retail add v2ray 30 2 100000 نام پلن\n\n"
    "ثبت پلن حجمی (اعتبار، حجم گیگابایت، قیمت):\n"
    "/retail add v2ray_vol 30 50 100000 نام پلن\n"
    "اعتبار صفر فقط برای پلن حجمی مجاز است.\n\n"
    "تغییر قیمت: /retail price شناسه قیمت\n"
    "توقف فروش: /retail retire شناسه\n\n"
    "تعرفه تمدید (روز، تومان):\n"
    "/retail renew ssh 30 100000\n"
    "/retail renew v2ray 30 100000\n"
    "تعرفه افزایش حجم (گیگابایت، تومان):\n"
    "/retail volume 20 100000\n"
    "توقف تعرفه: /retail retire_change شناسه\n\n"
    "تنظیم کارت: /retail card شماره‌کارت نام‌صاحب‌کارت\n\n"
    "اعداد بالا صرفاً نمونه‌اند. قیمت برحسب تومان است."
)


def menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("پلن‌های فعال", callback_data=_PREFIX+"plans:0")],
        [InlineKeyboardButton("گزارش سفارش‌ها", callback_data=_PREFIX+"report")],
        [InlineKeyboardButton("رسیدهای در انتظار", callback_data=_PREFIX+"receipts")],
        [InlineKeyboardButton("مدیریت پلن‌ها", callback_data=_PREFIX+"help")],
    ])


def back():
    return InlineKeyboardMarkup([[InlineKeyboardButton("بازگشت", callback_data=_PREFIX+"home")]])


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


def reprice(conn, *, product_id, price_toman):
    plan = next((p for p in store.catalog(conn) if p["id"] == product_id), None)
    if plan is None:
        raise ValueError("active product not found")
    if plan["price_toman"] == price_toman:
        raise ValueError("same price")
    return store.publish_product(conn, title=plan["title"],
        service_type=plan["service_type"], duration_days=plan["duration_days"],
        quota_bytes=plan["quota_bytes"], users_limit=plan["users_limit"],
        price_stars=plan["price_stars"] if plan["stars_configured"] else None,
        price_toman=price_toman, replaces_id=product_id)


def parse_action(args):
    """Parse only the management commands listed in the help screen."""
    if len(args) >= 6 and args[0] == "add":
        kind = args[1]
        duration, quantity, price = map(int, args[2:5])
        title = " ".join(args[5:])
        if kind == "v2ray_vol":
            core._integer(quantity, "quota_gib")
            quota, users = quantity * 1024**3, None
        elif kind in ("ssh", "v2ray"):
            quota, users = None, quantity
        else:
            raise ValueError("invalid service type")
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
    if len(args)>=3 and args[0]=="card":
        return "card", receipts.set_card, dict(card_number=args[1],card_holder=" ".join(args[2:]))
    if len(args) == 2 and args[0] == "retire":
        pid = int(args[1])
        core._integer(pid, "product_id")
        return "retire", store.retire_product, dict(product_id=pid)
    raise ValueError("invalid action")


class RetailAdmin:
    def __init__(self, master_path, retail_path):
        self.master_path = master_path
        self.retail_path = retail_path

    async def allowed(self, update):
        user, chat = update.effective_user, update.effective_chat
        if user is None or chat is None:
            return False
        return await asyncio.to_thread(is_private_superadmin,
            self.master_path, user.id, chat.id, chat.type)

    async def call(self, fn, **kwargs):
        return await asyncio.to_thread(retail.db_call, self.retail_path, fn, **kwargs)

    async def command(self, update, context):
        if not await self.allowed(update):
            return
        msg = update.effective_message
        if msg is None:
            return
        if not context.args:
            await msg.reply_text("مدیریت فروشگاه NVL\nنسخه آزمایشی", reply_markup=menu())
            return
        try:
            action, fn, kwargs = parse_action(context.args)
            value = await self.call(fn, **kwargs)
            if action == "card":
                result = "اطلاعات کارت فروشگاه ثبت شد."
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
            await msg.reply_text("اطلاعات نامعتبر است یا پلن در دسترس نیست.\n\n"+_HELP)
        except (sqlite3.Error, RuntimeError, OSError):
            log.warning("RETAIL_ADMIN_DB_UNAVAILABLE")
            await msg.reply_text("فروشگاه در دسترس نیست. عملیات انجام نشد.")

    async def callback(self, update, context):
        q = update.callback_query
        if not await self.allowed(update):
            await q.answer("دسترسی مجاز نیست.", show_alert=True)
            return
        await q.answer()
        data = q.data.removeprefix(_PREFIX)
        try:
            if data == "home":
                await q.edit_message_text("مدیریت فروشگاه NVL", reply_markup=menu())
            elif data == "help":
                await q.edit_message_text(_HELP, reply_markup=back())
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
                buttons.append([InlineKeyboardButton("بازگشت",callback_data=_PREFIX+"home")])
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
                        [InlineKeyboardButton("تأیید واریز",callback_data=_PREFIX+f"approve:{rid}"),
                         InlineKeyboardButton("رد رسید",callback_data=_PREFIX+f"reject:{rid}")]]))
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
                lines = [f"#{p['id']} | {p['title']}\n" +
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
                buttons.append([InlineKeyboardButton("بازگشت", callback_data=_PREFIX+"home")])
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
    return ui
