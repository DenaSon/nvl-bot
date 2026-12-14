"""Private storefront application form. No Core DB or management credentials."""
import asyncio
import contextlib
import json
import os
import re
import secrets
import socket
import stat

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                      ReplyKeyboardMarkup, ReplyKeyboardRemove)

SOCKET = "/run/nvl-agent-intake.sock"
CANCEL = "انصراف از ثبت‌نام"
TRACK = ("📋 پیگیری درخواست", "apply:status")
HOME = ("بازگشت به فروشگاه", "retail:home")
EXPIRED = "این مرحله منقضی شده. دوباره /start را بزنید."


def markup(*rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(text, callback_data=data)
                                  for text, data in row] for row in rows if row])


def credit_note(amount):
    return (f"حداقل شارژ اجباری قبل از ثبت درخواست — {amount:,} تومان\n"
            "پس از تأیید رسید و ارسال درخواست، تمام مبلغ در کیف پول نمایندگی قابل استفاده است.\n"
            "در صورت رد درخواست، بازپرداخت با هماهنگی مدیریت انجام می‌شود.")


def result_card(result):
    if result.get("approved") or result.get("prepayment"):
        link = f"https://t.me/{result['panel']}?start=agent_status"
        return result["text"], InlineKeyboardMarkup([
            [InlineKeyboardButton("💳 تکمیل شارژ اولیه" if result.get("prepayment") else "ادامه در پنل نمایندگی", url=link)],
            [InlineKeyboardButton(HOME[0], callback_data=HOME[1])]])
    return result["text"], markup([TRACK] if result.get("pending") else [], [HOME])


async def request(payload, path=SOCKET):
    info = os.stat(path, follow_symlinks=False)
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("untrusted intake socket")
    async with asyncio.timeout(15):
        reader, writer = await asyncio.open_unix_connection(path, limit=8192)
        try:
            writer.write(json.dumps(payload).encode() + b"\n")
            await writer.drain()
            return json.loads(await reader.readline())
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


async def serve(handle, path=SOCKET):
    """Only the Core starts this local endpoint in its protected runtime directory."""
    if os.path.lexists(path):
        info = os.stat(path, follow_symlinks=False)
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            raise PermissionError("unexpected intake path")
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(1)
            try:
                probe.connect(path)
            except ConnectionRefusedError:
                os.unlink(path)
            else:
                raise RuntimeError("intake already running")

    async def accept(reader, writer):
        try:
            raw = await asyncio.wait_for(reader.readline(), 3)
            if raw:
                reply = await handle(json.loads(raw))
                writer.write(json.dumps(reply).encode() + b"\n")
                await writer.drain()
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_unix_server(accept, path, limit=8192, start_serving=False)
    try:
        os.chmod(path, 0o600)
        await server.start_serving()
    except BaseException:
        server.close()
        raise
    return server


def display_name(name):
    return " ".join("".join(c for c in name if c.isprintable() or c == "‌").split())[:80]


async def dismiss(message, data):
    draft = data.pop("application", None)
    if draft and draft["state"] == "contact":
        await message.reply_text("ثبت‌نام لغو شد.", reply_markup=ReplyKeyboardRemove())


async def summary(message, form):
    token = secrets.token_hex(6)
    form.update(state="review", token=token)
    await message.reply_text(
        f"نام — {form['name']}\nشماره — {form['phone']}\nمعرف — {form['parent']}\n\n"
        f"{credit_note(form['minimum'])}\nابتدا پرونده موقت ایجاد می‌شود؛ هنوز درخواست به مدیریت ارسال نمی‌شود.",
        reply_markup=markup([("ادامه و شارژ اولیه", "apply:send:" + token)],
                            [("ویرایش نام", "apply:name:" + token), ("انصراف", "apply:cancel")]))


class RetailSignup:
    def __init__(self, exchange=request):
        self.exchange = exchange

    async def handle(self, update, context):
        user, chat = update.effective_user, update.effective_chat
        if not user or not chat or chat.type != "private" or user.id != chat.id:
            return
        q, message, data = update.callback_query, update.effective_message, context.user_data
        form = data.get("application")
        args = getattr(context, "args", None)
        if q:
            await q.answer()
            action = q.data.removeprefix("apply:")
        elif args and args[0].startswith("ref_") and (message.text or "").startswith("/start"):
            action = "begin"
        elif not form:
            return
        elif message.text in (CANCEL, "/cancel"):
            action = "cancel"
        elif form["state"] == "contact" and message.contact:
            contact = message.contact
            if contact.user_id != user.id or not re.fullmatch(r"\+?[0-9]{7,15}", contact.phone_number):
                return await message.reply_text("شماره خودتان را با دکمه ارسال شماره بفرستید.")
            form["phone"] = contact.phone_number
            await message.reply_text("📋 بررسی درخواست نمایندگی", reply_markup=ReplyKeyboardRemove())
            return await summary(message, form)
        elif form["state"] == "name" and message.text:
            name = display_name(message.text)
            if not name or len(message.text.strip()) > 80:
                return await message.reply_text("نام را در حداکثر ۸۰ کاراکتر بفرستید.")
            form["name"] = name
            return await summary(message, form)
        else:
            return await message.reply_text("از دکمه‌های مرحله قبل استفاده کنید. برای لغو /cancel را بزنید.")

        payload = {"uid": user.id, "op": action}
        # Telegram supplies this field; never accept an editable username from the form.
        if hasattr(user, "username"):
            payload["telegram_username"] = user.username
        if action in ("begin", "status", "cancel"):
            await dismiss(message, data)
            if action == "cancel":
                return await message.reply_text("به فروشگاه برگردید.", reply_markup=markup([HOME]))
            data.pop("receipt_order", None)
            data.pop("change_offer", None)
            if action == "begin":
                payload["code"] = args[0][4:] if not q else None
        elif not form or form["state"] != "review":
            return await message.reply_text(EXPIRED)
        elif action == "name:" + form["token"]:
            form["state"] = "name"
            return await message.reply_text("نام و نام خانوادگی‌تان را بفرستید.")
        elif action == "send:" + form["token"]:
            payload.update(op="send", **{k: form[k] for k in ("name", "phone", "code", "minimum", "parent_id")})
        else:
            return await message.reply_text(EXPIRED)

        try:
            result = await self.exchange(payload)
        except (OSError, ValueError, TimeoutError):
            return await message.reply_text("ارتباط با پنل برقرار نشد. کمی بعد وضعیت درخواست را بررسی کنید.",
                                            reply_markup=markup([TRACK], [HOME]))
        if action == "begin" and "minimum" in result:
            data["application"] = dict(result, state="contact", code=payload["code"],
                                       name=display_name(user.full_name) or "کاربر تلگرام")
            return await message.reply_text(
                (f"معرف شما — {result['parent']}\n" if result["parent_id"] else "") +
                credit_note(result["minimum"]) + "\n\nشماره خودتان را با دکمه زیر بفرستید. قبل از ثبت می‌توانید نامتان را ویرایش کنید.",
                reply_markup=ReplyKeyboardMarkup([[KeyboardButton("📱 ارسال شماره", request_contact=True)],
                                                  [CANCEL]], resize_keyboard=True, one_time_keyboard=True))
        data.pop("application", None)
        text, keyboard = result_card(result)
        if payload["op"] == "send":
            return await q.edit_message_text(text, reply_markup=keyboard)
        await message.reply_text(text, reply_markup=keyboard)
