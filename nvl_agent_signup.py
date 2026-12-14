"""Telegram UI for quick signup and private Super Admin review."""
import asyncio
import contextlib
import logging
import math
import re
import sqlite3
import time
from html import escape
from urllib.parse import quote

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove)
from telegram.error import TelegramError

from nvl_agent_applications import (CHANNELS, COOLDOWN, CREDIT_FLAGS, PAGE_SIZE,
                                    REASONS, Unavailable, needs_credit, is_prepaid, is_draft)

from nvl_retail_signup import credit_note, result_card, serve
from nvl_superadmin_access import is_revoked_principal

log = logging.getLogger(__name__)
LOGIN = ("🔐 ورود به پنل", "join:login")
TRACK = ("📋 پیگیری درخواست", "join:status")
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


async def dismiss_contact(update, context):
    if private(update) and context.user_data.get("state") == "JOIN_CONTACT":
        await update.effective_message.reply_text("ثبت‌نام لغو شد.", reply_markup=ReplyKeyboardRemove())


async def welcome(message):
    await message.reply_text("به پنل NVL خوش آمدید.\nبرای ورود، نام کاربری‌تان را بفرستید.",
                             reply_markup=markup([LOGIN, TRACK]))


def credit_settings(amount, flags):
    return (f"💳 شارژ اولیه نمایندگی\n\nحداقل مبلغ — {amount:,} تومان\n"
            "✅ برای ثبت‌نام مستقیم و دعوتی الزامی است.\n"
            "درخواست فقط پس از تکمیل شارژ ارسال می‌شود.\n"
            "تغییر مبلغ فقط برای پرونده‌های جدید اعمال می‌شود.",
            markup([("✏️ تغییر حداقل مبلغ", "join:amount")], [("بازگشت", "join:settings")]))


def review_card(row):
    rid = row["id"]
    draft = is_draft(row)
    label = "⏳ در انتظار تکمیل ثبت‌نام" if draft else LABELS[row["status"]]
    text = (f"🤝 پرونده نمایندگی #{rid}\n\n"
            f"نام — {escape(row['name'])}\n"
            f"شماره — <code>{row['phone']}</code>\n"
            f"شناسه تلگرام — <code>{row['telegram_id']}</code>\n"
            f"معرف — {escape(row['parent_name'])}\n\n{label}"
            f"\nحداقل شارژ — {row['minimum']:,} تومان")
    extra = []
    actions = []
    if is_prepaid(row) and row["balance"] is not None:
        text += f"\nاعتبار پرونده — {int(row['balance']):,} تومان"
    if row["status"] == "pending":
        if draft:
            text += "\nهنوز درخواست رسمی ارسال نشده است."
            extra = [("لغو پرونده", f"join:reject:{rid}")]
        else:
            actions = [("✅ تأیید درخواست", f"join:approve:{rid}"),
                       ("❌ رد", f"join:reject:{rid}")]
    else:
        text += f"\nبررسی‌کننده — {row['reviewer']}"
        if row["reason"]:
            text += "\n" + row["reason"]
        if is_prepaid(row) and row["status"] == "rejected":
            if row["refund_at"]:
                text += "\n✅ پرونده تسویه شده است."
            else:
                text += "\n⚠️ اعتبار مسدود است؛ وجه باید به متقاضی بازگردانده شود."
                extra = [("💳 بررسی بازپرداخت", f"join:refundview:{rid}")]
        elif row["waived_by"]:
            text += f"\nمعافیت تاریخی توسط مدیر {row['waived_by']}"
        elif needs_credit(row):
            text += "\n⏳ در انتظار شارژ"
        elif row["funded_at"]:
            text += "\n✅ شارژ اولیه تکمیل شد."
    return text, markup(actions, extra, [INBOX])


def status_card(row):
    if not row:
        return "هنوز پرونده‌ای ایجاد نکرده‌اید.", markup([LOGIN])
    draft = is_draft(row)
    if draft:
        text = f"🤝 <b>ثبت‌نام نمایندگی #{row['id']}</b>\n\n"
        if row["balance"] is None:
            return text + "با مدیر تماس بگیرید.", markup([TRACK])
        balance = int(row["balance"])
        due = max(0, math.ceil(row["minimum"] - row["balance"]))
        text += (f"حداقل شارژ — <b>{row['minimum']:,} تومان</b>\n"
                 f"اعتبار تأییدشده — {balance:,} تومان\n"
                 f"مبلغ باقی‌مانده — {due:,} تومان\n\n")
        if "pending_receipt" in row.keys() and row["pending_receipt"]:
            return text + "⏳ رسید در حال بررسی است. دوباره واریز نکنید.", markup([TRACK])
        if due:
            return text + "🔒 ثبت درخواست تا تکمیل شارژ امکان‌پذیر نیست. تمام مبلغ در کیف پول نمایندگی قابل استفاده است.", markup(
                [(f"💳 تکمیل شارژ {due:,} تومان", f"join:pay:{row['id']}")], [TRACK])
        return text + "✅ حداقل شارژ تکمیل شده است. اکنون درخواست را برای مدیریت ارسال کنید.", markup(
            [("✅ ثبت درخواست نمایندگی", f"join:submit:{row['id']}")], [TRACK])
    text = f"درخواست نمایندگی #{row['id']}\n{LABELS[row['status']]}"
    if needs_credit(row):
        if row["balance"] is None:
            return text + "\nبا مدیر تماس بگیرید.", markup([TRACK])
        due = math.ceil(row["minimum"] - row["balance"])
        text += f"\nحداقل شارژ — {row['minimum']:,} تومان\nموجودی — {int(row['balance']):,} تومان"
        if "pending_receipt" in row.keys() and row["pending_receipt"]:
            return text + "\nرسید در حال بررسی است. دوباره واریز نکنید.", markup([TRACK])
        return text, markup([(f"💳 شارژ {due:,} تومان", f"join:pay:{row['id']}")],
                            [("🔄 بررسی موجودی", "join:status")])
    if row["status"] == "approved" and not row["activated_at"]:
        return text + "\nحساب شما آماده است.", markup(
            [("🔑 تعیین رمز و ورود", f"join:activate:{row['id']}")])
    if row["status"] == "approved":
        if row["login_username"]:
            text += f"\nنام کاربری برای ورود — {escape(row['login_username'])}"
        else:
            text += "\nبرای بررسی حساب با مدیر تماس بگیرید."
        return text, markup([LOGIN])
    if row["status"] == "rejected":
        text += "\n" + escape(row["reason"] or "")
        if is_prepaid(row):
            text += ("\n✅ تسویه ثبت شد." if row["refund_at"] else
                     "\nاعتبار شما مسدود و در انتظار بازپرداخت است. با مدیریت هماهنگ کنید.")
        return text + "\n۷ روز پس از رد درخواست و تکمیل تسویه می‌توانید دوباره اقدام کنید.", markup([LOGIN], [TRACK])
    return text, markup([TRACK], [LOGIN])


async def notify(bot, uid, card):
    text, keyboard = card
    try:
        await bot.send_message(chat_id=uid, text=text, parse_mode="HTML", reply_markup=keyboard)
    except TelegramError as exc:
        # The inbox and status buttons read committed records independently of delivery.
        log.warning("Signup notification unavailable (%s)", type(exc).__name__)
        return False
    return True


def storefront_status(row, panel):
    if not row:
        return {"text": "هنوز درخواستی ثبت نکرده‌اید."}
    status = row["status"]
    if is_draft(row):
        return {"text": "✅ اطلاعات ثبت‌نام ذخیره شد. برای تکمیل شارژ اولیه و ارسال درخواست وارد پنل شوید.\n"
                        f"حداقل شارژ — {row['minimum']:,} تومان",
                "prepayment": True, "panel": panel}
    text = f"درخواست نمایندگی #{row['id']}\n{LABELS[status]}"
    if status == "approved":
        return {"text": text + "\nبرای ادامه وارد پنل نمایندگی شوید.",
                "approved": True, "panel": panel}
    if status == "rejected":
        text += f"\n{row['reason']}\n۷ روز پس از رد درخواست و تکمیل تسویه می‌توانید دوباره اقدام کنید."
        if is_prepaid(row):
            text += "\n✅ تسویه ثبت شد." if row["refund_at"] else "\n⚠️ در انتظار بازپرداخت."
    return {"text": text, "pending": status == "pending"}


class Signup:
    def __init__(self, store, recipients, superadmin, hash_password, login, payment=None):
        self.store = store
        self.recipients = recipients
        self.superadmin = superadmin
        self.hash_password = hash_password
        self.login = login
        self.payment = payment
        self.retail = None
        self.server = None

    async def start(self, app, retail, reserved):
        async def receive(payload):
            return await self.intake(app.bot, payload, reserved, app.create_task)
        self.server = await serve(receive)
        self.retail = retail

    async def stop(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        self.server = self.retail = None

    async def intake(self, bot, payload, reserved=(), schedule=None):
        """Only quote, submit and report status. Identity comes from the private storefront."""
        try:
            uid, op = payload["uid"], payload["op"]
            if (type(uid) is not int or not 0 < uid < 2**53 or is_revoked_principal(uid)
                    or uid in reserved or uid in await asyncio.to_thread(self.recipients)):
                raise Unavailable("این حساب امکان ثبت درخواست ندارد.")
            row = await asyncio.to_thread(self.store.latest, uid)
            if row and "telegram_username" in payload:
                await asyncio.to_thread(self.store.observe_profile, uid, payload["telegram_username"])
            if op == "status" or (row and (row["status"] != "rejected"
                                          or row["reviewed_at"] + COOLDOWN > time.time()
                                          or (is_prepaid(row) and not row["refund_at"]))):
                return storefront_status(row, bot.username)
            code = payload.get("code")
            if code is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", code):
                raise Unavailable("لینک دعوت معتبر نیست.")
            pid, parent = await asyncio.to_thread(self.store.inviter, uid, code)
            if op == "begin":
                return dict(parent_id=pid, parent=parent, minimum=await asyncio.to_thread(self.store.quote, pid))
            if (op != "send" or pid != payload["parent_id"] or type(payload["minimum"]) is not int
                    or not isinstance(payload["name"], str) or not isinstance(payload["phone"], str)):
                raise Unavailable(EXPIRED)
            identity = {"telegram_username": payload["telegram_username"]} if "telegram_username" in payload else {}
            row = await asyncio.to_thread(self.store.prepare, uid, payload["name"], payload["phone"],
                                          pid, payload["minimum"], **identity)
            return storefront_status(row, bot.username)
        except Unavailable as exc:
            return {"text": str(exc)}
        except (ValueError, KeyError, TypeError, sqlite3.Error):
            return {"text": "درخواست قابل بررسی نیست. وضعیت را دوباره بررسی کنید."}

    async def _announce(self, bot, row):
        for recipient in await asyncio.to_thread(self.recipients):
            await notify(bot, recipient, review_card(row))

    def retail_url(self, code):
        if not self.retail:
            raise Unavailable("ارتباط با فروشگاه برقرار نیست. بعداً تلاش کنید.")
        return f"https://t.me/{self.retail.username}?start=ref_{code}"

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
                    url = self.retail_url(code)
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
        elif context.args and context.args[0].startswith("ref_"):
            code = context.args[0][4:]
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", code):
                raise Unavailable("لینک دعوت معتبر نیست.")
            return await message.reply_text("برای ثبت درخواست، لینک دعوت را در فروشگاه باز کنید.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("ادامه در فروشگاه", url=self.retail_url(code))]]))
        elif context.args and context.args[0] == "agent_status":
            action = "status"
        elif data.get("state") in ("JOIN_CONTACT", "JOIN_REVIEW", "JOIN_NAME"):
            action = "apply"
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
        if action == "apply" or action.startswith(("send:", "name:")):
            data.clear()
            data["state"] = "LOGIN_USER"
            return await message.reply_text("درخواست نمایندگی فقط در بات فروش ثبت می‌شود.",
                                            reply_markup=ReplyKeyboardRemove())
        if re.fullmatch(r"pay:[0-9]{1,12}", action):
            rid = int(action.split(":")[1])
            aid, amount = await asyncio.to_thread(self.store.due, uid, rid)
            data.clear()
            return await self.payment(message, context, amount, signup=(rid, aid))
        if re.fullmatch(r"submit:[0-9]{1,12}", action):
            rid = int(action.split(":")[1])
            row = await asyncio.to_thread(self.store.submit, uid, rid)
            data.clear()
            data["state"] = "LOGIN_USER"
            text, keyboard = status_card(row)
            await message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)
            await self._announce(context.bot, row)
            return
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
            return await message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)
        raise Unavailable(EXPIRED)

    async def _text(self, update, context):
        message, data = update.effective_message, context.user_data
        text = message.text.strip()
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
        match = re.fullmatch(r"(queue|history|drafts|view|approve|exempt|waive|reject|info|capacity|other|refundview|refund):([0-9]{1,12})", action)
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
        if op in ("queue", "history", "drafts"):
            history = op == "history"
            rows = await asyncio.to_thread(self.store.drafts, actor, number) if op == "drafts" else await asyncio.to_thread(self.store.queue, actor, history, number)
            buttons = [[(r["name"] + (" · " + LABELS[r["status"]] if history else ""),
                         f"join:view:{r['id']}")] for r in rows[:PAGE_SIZE]]
            nav = []
            if number:
                nav.append(("قبلی", f"join:{op}:{number-1}"))
            if len(rows) > PAGE_SIZE:
                nav.append(("بعدی", f"join:{op}:{number+1}"))
            title = "پرونده‌های در انتظار شارژ/ارسال" if op == "drafts" else ("تاریخچه درخواست‌ها" if history else "درخواست‌های در انتظار بررسی")
            await query.edit_message_text(title + ("" if rows else "\nموردی وجود ندارد."),
                reply_markup=markup(*buttons, nav, [INBOX] if history or op == "drafts" else [
                    ("در انتظار شارژ", "join:drafts:0")], [] if history or op == "drafts" else [
                    ("تاریخچه", "join:history:0"), ("تنظیمات جذب", "join:settings")],
                    [("بازگشت", "agm_menu_back")]))
            return
        if op == "refundview":
            row, receipts = await asyncio.to_thread(self.store.refund_details, actor, number)
            text, _ = review_card(row)
            lines = [text, "", "ابتدا بازپرداخت واقعی وجه را از صاحب کارت به متقاضی انجام و بررسی کنید."]
            for receipt_id, amount, owner in receipts:
                lines.append(f"رسید #{receipt_id} — {int(amount):,} تومان — صاحب کارت: {owner or 'مرکزی'}")
            lines.append("تأیید نهایی، اعتبار موقت را صفر و سهم هر صاحب کارت را به کیف پول او بازمی‌گرداند.")
            return await query.edit_message_text("\n".join(lines), parse_mode="HTML",
                reply_markup=markup([("✅ بازپرداخت واقعی انجام شد", f"join:refund:{number}")],
                                    [("انصراف", f"join:view:{number}")]))
        if op in ("view", "reject"):
            row = await asyncio.to_thread(self.store.detail, actor, number)
            text, keyboard = review_card(row)
            if op == "reject" and row["status"] == "pending":
                text += "\nدلیل رد را انتخاب کنید."
                keyboard = markup(*[[(v, f"join:{k}:{number}")] for k, v in REASONS.items()],
                                  [("بازگشت", f"join:view:{number}")])
        else:
            row = await asyncio.to_thread(self.store.review, actor, number, op)
            sent = False
            if self.retail:
                card = result_card(storefront_status(row, bot.username))
                sent = await notify(self.retail, row["telegram_id"], card)
            if not sent:
                sent = await notify(bot, row["telegram_id"], status_card(row))
            text, keyboard = review_card(row)
            if not sent:
                text += "\nاعلان ارسال نشد. نتیجه از بخش پیگیری در دسترس است."
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
