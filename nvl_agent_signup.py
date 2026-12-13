"""Telegram UI for quick signup and private Super Admin review."""
import asyncio
import contextlib
import logging
import math
import re
import secrets
import sqlite3
import time
from html import escape
from urllib.parse import quote

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                      ReplyKeyboardMarkup, ReplyKeyboardRemove)
from telegram.error import TelegramError

from nvl_agent_applications import (CHANNELS, COOLDOWN, CREDIT_FLAGS, PAGE_SIZE,
                                    REASONS, Unavailable, needs_credit)

log = logging.getLogger(__name__)
CANCEL = "انصراف از ثبت‌نام"
LOGIN = ("🔐 ورود به پنل", "join:login")
TRACK = ("📋 پیگیری درخواست", "join:status")
APPLY = ("🤝 درخواست نمایندگی", "join:apply")
INBOX = ("📥 درخواست‌های نمایندگی", "join:queue:0")
LABELS = {"pending": "⏳ در انتظار بررسی", "approved": "✅ تأیید شد", "rejected": "❌ رد شد"}
EXPIRED = "این مرحله منقضی شده. دوباره /start را بزنید."


def markup(*rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(text, callback_data=data)
                                  for text, data in row] for row in rows if row])


def private(update):
    return (update.effective_chat and update.effective_user
            and update.effective_chat.type == "private"
            and update.effective_chat.id == update.effective_user.id)


def display_name(name):
    return " ".join("".join(c for c in name if c.isprintable() or c == "‌").split())[:80]


async def dismiss_contact(update, context):
    if private(update) and context.user_data.get("state") == "JOIN_CONTACT":
        await update.effective_message.reply_text("ثبت‌نام لغو شد.", reply_markup=ReplyKeyboardRemove())


async def welcome(message):
    await message.reply_text("به پنل NVL خوش آمدید.\nبرای ورود، نام کاربری‌تان را بفرستید.",
                             reply_markup=markup([LOGIN], [APPLY, TRACK]))


def credit_note(amount):
    if not amount:
        return "شارژ اولیه الزامی نیست."
    return (f"حداقل شارژ پس از تأیید — {amount:,} تومان\n"
            "تمام مبلغ در کیف پول شما قابل استفاده است.")


def credit_settings(amount, flags):
    rows = [[("✏️ تغییر حداقل مبلغ", "join:amount")]]
    for key, active in flags.items():
        rows.append([(("🟢 " if active else "⚪️ ") + CREDIT_FLAGS[key],
                      f"join:credit:{key}:{int(not active)}")])
    return (f"💳 شارژ اولیه نمایندگی\nحداقل مبلغ — {amount:,} تومان\n"
            "تغییرات فقط برای درخواست‌های جدید اعمال می‌شوند.",
            markup(*rows, [("بازگشت", "join:settings")]))


def review_card(row):
    rid = row["id"]
    text = (f"🤝 درخواست نمایندگی #{rid}\n\n"
            f"نام — {escape(row['name'])}\n"
            f"شماره — <code>{row['phone']}</code>\n"
            f"شناسه تلگرام — <code>{row['telegram_id']}</code>\n"
            f"معرف — {escape(row['parent_name'])}\n\n{LABELS[row['status']]}")
    text += f"\nحداقل شارژ — {row['minimum']:,} تومان"
    extra = []
    actions = []
    if row["status"] == "pending":
        if row["minimum"]:
            extra = [("تأیید با معافیت از شارژ", f"join:exempt:{rid}")]
        actions = [("✅ تأیید درخواست", f"join:approve:{rid}"),
                   ("❌ رد", f"join:reject:{rid}")]
    else:
        text += f"\nبررسی‌کننده — {row['reviewer']}"
        if row["reason"]:
            text += "\n" + row["reason"]
        if row["waived_by"]:
            text += f"\nمعافیت توسط مدیر {row['waived_by']}"
        elif needs_credit(row):
            text += "\n⏳ در انتظار شارژ"
            extra = [("معافیت از شارژ اولیه", f"join:waive:{rid}")]
        elif row["funded_at"]:
            text += "\n✅ شارژ اولیه تکمیل شد."
    return text, markup(actions, extra, [INBOX])


def status_card(row):
    if not row:
        return "هنوز درخواستی ثبت نکرده‌اید.", markup([APPLY], [LOGIN])
    text = f"درخواست نمایندگی #{row['id']}\n{LABELS[row['status']]}"
    if needs_credit(row):
        if row["balance"] is None:
            return text + "\nبا مدیر تماس بگیرید.", markup([TRACK])
        due = math.ceil(row["minimum"] - row["balance"])
        text += f"\n{credit_note(row['minimum'])}\nموجودی — {int(row['balance']):,} تومان"
        if "pending_receipt" in row.keys() and row["pending_receipt"]:
            return text + "\nرسید در حال بررسی است. دوباره واریز نکنید.", markup([TRACK])
        return text, markup([(f"💳 شارژ {due:,} تومان", f"join:pay:{row['id']}")],
                            [("🔄 بررسی موجودی", "join:status")])
    if row["status"] == "approved" and not row["activated_at"]:
        return text + "\nحساب شما آماده است.", markup(
            [("🔑 تعیین رمز و ورود", f"join:activate:{row['id']}")])
    if row["status"] == "approved":
        if row["login_username"]:
            text += f"\nنام کاربری برای ورود — {row['login_username']}"
        else:
            text += "\nبرای بررسی حساب با مدیر تماس بگیرید."
        return text, markup([LOGIN])
    if row["status"] == "rejected":
        text += "\n" + row["reason"] + "\n۷ روز پس از رد درخواست می‌توانید دوباره اقدام کنید."
        return text, markup([APPLY], [LOGIN])
    return text, markup([LOGIN], [TRACK] if row["status"] == "pending" else [])


async def notify(bot, uid, card):
    text, keyboard = card
    try:
        await bot.send_message(chat_id=uid, text=text, parse_mode="HTML", reply_markup=keyboard)
    except TelegramError as exc:
        # The inbox and status buttons read committed records independently of delivery.
        log.warning("Signup notification unavailable (%s)", type(exc).__name__)
        return False
    return True


async def summary(message, data):
    token = secrets.token_hex(6)
    data.update(state="JOIN_REVIEW", token=token)
    await message.reply_text(
        f"نام — {data['name']}\nشماره — {data['phone']}\nمعرف — {data['parent']}\n\n"
        f"{credit_note(data['minimum'])}\nاین اطلاعات برای بررسی به مدیر ارسال می‌شود.",
        reply_markup=markup([("✅ ثبت درخواست", "join:send:" + token)],
                            [("ویرایش نام", "join:name:" + token), ("انصراف", "join:cancel")]))


class Signup:
    def __init__(self, store, recipients, superadmin, hash_password, login, payment=None):
        self.store = store
        self.recipients = recipients
        self.superadmin = superadmin
        self.hash_password = hash_password
        self.login = login
        self.payment = payment

    async def handle(self, update, context):
        if not private(update):
            return
        try:
            await self._route(update, context)
        except Unavailable as exc:
            await update.effective_message.reply_text(str(exc), reply_markup=(
                None if context.user_data.get("logged_in") else markup([TRACK, LOGIN])))
        except sqlite3.Error as exc:
            log.error("Signup database unavailable (%s)", type(exc).__name__)
            await update.effective_message.reply_text("خطا در بررسی اطلاعات. وضعیت را دوباره بررسی کنید.")

    async def _route(self, update, context):
        data = context.user_data
        uid = update.effective_user.id
        query = update.callback_query
        message = update.effective_message
        if query:
            await query.answer()
            action = query.data.removeprefix("join:")
            if data.get("logged_in"):
                if action == "invite" and data.get("role") == "agent":
                    code = await asyncio.to_thread(self.store.invite_code, data.get("agent_id"), uid)
                    url = f"https://t.me/{context.bot.username}?start=ref_{code}"
                    share = "https://t.me/share/url?url=" + quote(url, safe="")
                    await query.edit_message_text(
                        f"🔗 لینک دعوت شما\n\n{url}\n\nپس از تأیید مدیر، نماینده به زیرمجموعه شما اضافه می‌شود.",
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("ارسال دعوت", url=share)],
                            [InlineKeyboardButton("بازگشت", callback_data="mysubs_1")]]))
                    return
                if not self.superadmin(update, context):
                    raise Unavailable("دسترسی ندارید.")
                if data.get("state") == "JOIN_MINIMUM":
                    data.pop("state")
                if action == "amount":
                    if data.get("state"):
                        raise Unavailable("ابتدا با /cancel عملیات جاری را لغو کنید.")
                    data["state"] = "JOIN_MINIMUM"
                    return await message.reply_text("حداقل شارژ جدید را به تومان بفرستید. برای لغو /cancel را بزنید.")
                return await self._admin(query, context.bot, uid, action)
        elif data.get("logged_in"):
            if data.get("state") == "JOIN_MINIMUM" and self.superadmin(update, context):
                raw = message.text.strip()
                if not re.fullmatch(r"(?:\d{1,16}|\d{1,3}(?:[,٬]\d{3}){1,5})", raw):
                    raise Unavailable("مبلغ را به تومان و فقط با عدد وارد کنید.")
                amount = int(raw.replace(",", "").replace("٬", ""))
                policy = await asyncio.to_thread(self.store.policy, uid, "minimum", amount)
                data.pop("state")
                text, keyboard = credit_settings(*policy)
                await message.reply_text("✅ ذخیره شد.\n" + text, reply_markup=keyboard)
            return
        elif message.contact:
            if data.get("state") != "JOIN_CONTACT":
                return
            if message.contact.user_id != uid:
                raise Unavailable("شماره خودتان را با دکمه ارسال شماره بفرستید.")
            phone = message.contact.phone_number
            if not re.fullmatch(r"\+?[0-9]{7,15}", phone):
                raise Unavailable("شماره تماس معتبر نیست.")
            data["phone"] = phone
            await message.reply_text("📋 بررسی درخواست نمایندگی", reply_markup=ReplyKeyboardRemove())
            return await summary(message, data)
        elif context.args and context.args[0].startswith("ref_"):
            return await self._apply(update, data, context.args[0][4:])
        else:
            return await self._text(update, context)

        if action == "cancel":
            data.clear()
            data["state"] = "LOGIN_USER"
            return await welcome(message)
        if action == "login":
            data.clear()
            data["state"] = "LOGIN_USER"
            await message.reply_text("نام کاربری‌تان را بفرستید.", reply_markup=ReplyKeyboardRemove())
            return
        if action == "apply":
            return await self._apply(update, data)
        if re.fullmatch(r"pay:[0-9]{1,12}", action):
            rid = int(action.split(":")[1])
            aid, amount = await asyncio.to_thread(self.store.due, uid, rid)
            data.clear()
            return await self.payment(message, context, amount, signup=(rid, aid))
        if action == "status" or action.startswith("activate:"):
            await dismiss_contact(update, context)
            data.clear()
            data["state"] = "LOGIN_USER"
            row = await asyncio.to_thread(self.store.latest, uid)
            if (row and action == f"activate:{row['id']}" and row["status"] == "approved"
                    and not row["activated_at"] and not needs_credit(row)):
                data.clear()
                data.update(state="JOIN_PASSWORD", rid=row["id"])
                await message.reply_text("یک رمز تازه با حداقل ۸ کاراکتر بفرستید. از رمز حساب‌های دیگرتان استفاده نکنید.",
                                         reply_markup=ReplyKeyboardRemove())
                return
            text, keyboard = status_card(row)
            return await message.reply_text(text, reply_markup=keyboard)
        if data.get("state") != "JOIN_REVIEW" or "minimum" not in data:
            raise Unavailable(EXPIRED)
        if action == "name:" + data["token"]:
            data["state"] = "JOIN_NAME"
            return await message.reply_text("نام و نام خانوادگی‌تان را بفرستید.")
        if action != "send:" + data["token"]:
            raise Unavailable(EXPIRED)
        row = await asyncio.to_thread(self.store.submit, uid, data["name"], data["phone"], data["parent_id"], data["minimum"])
        data.clear()
        data["state"] = "LOGIN_USER"
        for recipient in await asyncio.to_thread(self.recipients):
            await notify(context.bot, recipient, review_card(row))
        text, keyboard = status_card(row)
        await query.edit_message_text("درخواست شما ثبت شد.\n" + text, reply_markup=keyboard)

    async def _apply(self, update, data, code=None):
        uid = update.effective_user.id
        message = update.effective_message
        row = await asyncio.to_thread(self.store.latest, uid)
        if row and (row["status"] != "rejected" or row["reviewed_at"] + COOLDOWN > time.time()):
            text, keyboard = status_card(row)
            return await message.reply_text(text, reply_markup=keyboard)
        if code is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", code):
            raise Unavailable("لینک دعوت معتبر نیست.")
        pid, parent = await asyncio.to_thread(self.store.inviter, uid, code)
        data.clear()
        minimum = await asyncio.to_thread(self.store.quote, pid)
        data.update(state="JOIN_CONTACT", parent_id=pid, parent=parent, minimum=minimum,
                    name=display_name(update.effective_user.full_name) or "کاربر تلگرام")
        await message.reply_text(
            (f"معرف شما — {parent}\n" if pid else "") +
            credit_note(minimum) + "\n\n" +
            "برای درخواست نمایندگی، شماره خودتان را با دکمه زیر بفرستید. پیش از ثبت می‌توانید نامتان را ویرایش کنید.",
            reply_markup=ReplyKeyboardMarkup([[KeyboardButton("📱 ارسال شماره", request_contact=True)],
                                              [CANCEL]], resize_keyboard=True, one_time_keyboard=True))

    async def _text(self, update, context):
        message, data = update.effective_message, context.user_data
        text = message.text.strip()
        if text == CANCEL:
            data.clear()
            data["state"] = "LOGIN_USER"
            await message.reply_text("ثبت‌نام لغو شد.", reply_markup=ReplyKeyboardRemove())
            return await welcome(message)
        if data["state"] == "JOIN_NAME":
            if "minimum" not in data:
                raise Unavailable(EXPIRED)
            name = display_name(text)
            if not name or len(text) > 80:
                raise Unavailable("نام را در حداکثر ۸۰ کاراکتر بفرستید.")
            data["name"] = name
            return await summary(message, data)
        if data["state"] == "JOIN_PASSWORD":
            with contextlib.suppress(TelegramError):
                await message.delete()
            if not 8 <= len(text) <= 128 or text.startswith("/"):
                raise Unavailable("رمزی بین ۸ تا ۱۲۸ کاراکتر بفرستید که با / شروع نشود.")
            digest = await asyncio.to_thread(self.hash_password, text)
            aid, username = await asyncio.to_thread(self.store.activate, update.effective_user.id,
                                                     data["rid"], digest)
            data.clear()
            await self.login(update, context, aid, username)
            return
        await message.reply_text("از دکمه‌های مرحله قبل استفاده کنید. برای لغو /cancel را بزنید.")

    async def _admin(self, query, bot, actor, action):
        credit = re.fullmatch(r"credit(?::(required|direct|referred):([01]))?", action)
        if credit:
            policy = await asyncio.to_thread(self.store.policy, actor, *credit.groups())
            text, keyboard = credit_settings(*policy)
            return await query.edit_message_text(text, reply_markup=keyboard)
        match = re.fullmatch(r"(queue|history|view|approve|exempt|waive|reject|info|capacity|other):([0-9]{1,12})", action)
        settings = re.fullmatch(r"settings(?::(invite|public):([01]))?", action)
        if settings:
            channels = await asyncio.to_thread(self.store.channels, actor, *settings.groups())
            buttons = [[(("🟢 " if v else "⚪️ ") + CHANNELS[k], f"join:settings:{k}:{int(not v)}")]
                       for k, v in channels.items()]
            return await query.edit_message_text("برای تغییر وضعیت هر روش ثبت‌نام، روی آن بزنید.",
                                                 reply_markup=markup(*buttons, [("💳 شارژ اولیه", "join:credit")], [INBOX]))
        if not match:
            raise Unavailable(EXPIRED)
        op, number = match[1], int(match[2])
        if op in ("queue", "history"):
            history = op == "history"
            rows = await asyncio.to_thread(self.store.queue, actor, history, number)
            buttons = [[(r["name"] + (" · " + LABELS[r["status"]] if history else ""),
                         f"join:view:{r['id']}")] for r in rows[:PAGE_SIZE]]
            nav = []
            if number:
                nav.append(("قبلی", f"join:{op}:{number-1}"))
            if len(rows) > PAGE_SIZE:
                nav.append(("بعدی", f"join:{op}:{number+1}"))
            title = "تاریخچه درخواست‌ها" if history else "درخواست‌های در انتظار بررسی"
            await query.edit_message_text(title + ("" if rows else "\nموردی وجود ندارد."),
                reply_markup=markup(*buttons, nav, [INBOX] if history else [
                    ("تاریخچه", "join:history:0"), ("تنظیمات جذب", "join:settings")],
                    [("بازگشت", "agm_menu_back")]))
            return
        if op in ("view", "reject"):
            row = await asyncio.to_thread(self.store.detail, actor, number)
            text, keyboard = review_card(row)
            if op == "reject" and row["status"] == "pending":
                text += "\nدلیل رد را انتخاب کنید."
                keyboard = markup(*[[(v, f"join:{k}:{number}")] for k, v in REASONS.items()],
                                  [("بازگشت", f"join:view:{number}")])
        else:
            row = await asyncio.to_thread(self.store.review, actor, number, op)
            sent = await notify(bot, row["telegram_id"], status_card(row))
            text, keyboard = review_card(row)
            if not sent:
                text += "\nاعلان ارسال نشد. نتیجه از بخش پیگیری در دسترس است."
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
