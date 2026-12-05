"""Bounded, durable receipt notifications using existing Retail SQLite.

Admin notices use the existing NVL bot and recheck current superadmin access.
Customer notices use only the Retail bot. Delivery is at least once: a crash
after Telegram accepts a message but before marking it can duplicate a notice.
No provisioning, money changes, image transfers or secrets in notifications.
"""
import asyncio
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

import nvl_retail_store as store
from nvl_superadmin_access import active_superadmin_ids, is_active_superadmin

log = logging.getLogger(__name__)


def claim_admin(conn, admin_id):
    """Claim a pending receipt for one admin; retry after five minutes."""
    with store._write(conn):
        row=conn.execute("""SELECT r.id,o.title,o.price_toman
            FROM bank_receipts r JOIN orders o ON o.id=r.order_id
            LEFT JOIN receipt_admin_notices n ON n.receipt_id=r.id AND n.admin_id=?
            WHERE r.state='PENDING' AND o.checkout_mode='LIVE'
              AND o.payment_method='RECEIPT' AND n.sent_at IS NULL
              AND (n.attempted_at IS NULL OR n.attempted_at<=datetime('now','-5 minutes'))
            ORDER BY r.id LIMIT 1""",(admin_id,)).fetchone()
        if row is None:
            return None
        conn.execute("""INSERT INTO receipt_admin_notices(receipt_id,admin_id,attempted_at)
            VALUES(?,?,CURRENT_TIMESTAMP) ON CONFLICT(receipt_id,admin_id)
            DO UPDATE SET attempted_at=CURRENT_TIMESTAMP""",(row[0],admin_id))
        return tuple(row)


def mark_admin(conn, receipt_id, admin_id):
    with store._write(conn):
        conn.execute("""UPDATE receipt_admin_notices SET sent_at=CURRENT_TIMESTAMP
            WHERE receipt_id=? AND admin_id=? AND sent_at IS NULL""",(receipt_id,admin_id))


def claim_customer(conn):
    """Claim one reviewed receipt. Never send messages to a supplied chat ID."""
    with store._write(conn):
        row=conn.execute("""SELECT r.id,c.telegram_user_id,r.state,o.title,o.price_toman
            FROM bank_receipts r JOIN orders o ON o.id=r.order_id
            JOIN customers c ON c.id=o.customer_id
            WHERE r.state IN ('APPROVED','REJECTED') AND r.reviewer_id>0
              AND o.checkout_mode='LIVE' AND o.payment_method='RECEIPT'
              AND r.customer_notified_at IS NULL
              AND (r.customer_attempt_at IS NULL OR r.customer_attempt_at<=datetime('now','-5 minutes'))
            ORDER BY r.id LIMIT 1""").fetchone()
        if row is None:
            return None
        conn.execute("UPDATE bank_receipts SET customer_attempt_at=CURRENT_TIMESTAMP WHERE id=?",(row[0],))
        return tuple(row)


def mark_customer(conn, receipt_id):
    with store._write(conn):
        conn.execute("""UPDATE bank_receipts SET customer_notified_at=CURRENT_TIMESTAMP
            WHERE id=? AND customer_notified_at IS NULL""",(receipt_id,))


def _db(path, fn, *args):
    # Lazy import avoids a cycle with the Retail entrypoint.
    from nvl_retail_bot import connect
    with connect(path) as conn:
        return fn(conn,*args)


async def admin_tick(bot, retail_path, master_path):
    admins=await asyncio.to_thread(active_superadmin_ids,master_path)
    for uid in sorted(admins):
        for _ in range(5):
            if not await asyncio.to_thread(is_active_superadmin,master_path,uid):
                break
            row=await asyncio.to_thread(_db,retail_path,claim_admin,uid)
            if row is None:
                break
            rid,title,price=row
            if not await asyncio.to_thread(is_active_superadmin,master_path,uid):
                break
            try:
                await bot.send_message(chat_id=uid,text=f"رسید جدید فروشگاه #{rid}\nپلن: {title}\nمبلغ: {price:,} تومان",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("بررسی رسید",
                        callback_data=f"nvlretailadmin:receipt:{rid}")]]),
                    parse_mode=None)
            except Exception:
                log.warning("RETAIL_ADMIN_NOTICE_SEND_FAILED")
                continue
            await asyncio.to_thread(_db,retail_path,mark_admin,rid,uid)


async def customer_tick(bot, retail_path):
    for _ in range(10):
        row=await asyncio.to_thread(_db,retail_path,claim_customer)
        if row is None:
            break
        rid,uid,state,title,price=row
        decision=("پرداخت تأیید شد. وضعیت پردازش را در سفارش‌های من بررسی کنید."
                  if state=="APPROVED" else
                  "رسید تأیید نشد. ابتدا وضعیت واریز را بررسی کنید و در صورت نیاز رسید صحیح را ارسال کنید.")
        try:
            await bot.send_message(chat_id=uid,
                text=f"نتیجه بررسی رسید #{rid}\nپلن: {title}\nمبلغ: {price:,} تومان\n\n{decision}",
                parse_mode=None)
        except Exception:
            log.warning("RETAIL_CUSTOMER_NOTICE_SEND_FAILED")
            continue
        await asyncio.to_thread(_db,retail_path,mark_customer,rid)


async def loop(tick, *args):
    while True:
        try:
            await tick(*args)
        except Exception:
            # Optional retail feature cannot interrupt Legacy startup/updates.
            log.warning("RETAIL_NOTICE_TICK_FAILED")
        await asyncio.sleep(15)


def start(app, tick, *args):
    key="retail_notice_task"
    old=app.bot_data.get(key)
    if old is None or old.done():
        app.bot_data[key]=asyncio.create_task(loop(tick,app.bot,*args))


async def stop(app):
    task=app.bot_data.pop("retail_notice_task",None)
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
