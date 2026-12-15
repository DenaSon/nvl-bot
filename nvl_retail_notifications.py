"""Bounded, durable receipt notifications using existing Retail SQLite.

Admin notices use the existing NVL bot and recheck current superadmin access.
Customer notices use only the Retail bot. Delivery is at least once: a crash
after Telegram accepts a message but before marking it can duplicate a notice.
No provisioning, money changes, image transfers or secrets in notifications.
"""
import asyncio
import logging
import time
from datetime import date, datetime, time as day_time, timezone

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


# Lifecycle reminders are Core-only: the public shop never reads backend
# credentials, usage, or the Master database. The source order is immutable.
_DAY = 86400
_NOTICE_TYPES = ("EXPIRING", "EXPIRED", "LOW_QUOTA", "QUOTA_EXHAUSTED")


def lifecycle_events(*, expiry, quota, used, status, now):
    """Only current verified observations; no reminder for disabled/unknown accounts."""
    if status not in ("active", "expired", "limited"):
        return ()
    if type(expiry) is not int or expiry < 0:
        return ()
    if expiry and expiry <= now:
        # A bounded grace window avoids flooding historical expired accounts.
        return (("EXPIRED", expiry),) if now - expiry < _DAY else ()
    if status == "expired":
        return ()
    events = []
    if expiry and 0 < expiry - now <= _DAY and status == "active":
        events.append(("EXPIRING", expiry))
    if type(quota) is int and quota > 0 and type(used) is int and used >= 0:
        remaining = max(0, quota - used)
        if remaining == 0:
            events.append(("QUOTA_EXHAUSTED", quota))
        elif status == "active" and remaining * 10 <= quota:
            events.append(("LOW_QUOTA", quota))
    return tuple(events)


def lifecycle_sources(conn, after=0, limit=5):
    from nvl_retail_fulfillment import _ELIGIBLE
    store._check(conn)
    if not store.lifecycle_supported(conn):
        return []
    return store._rows(conn, """SELECT o.rowid AS cursor,o.*,c.telegram_user_id
        FROM orders o JOIN customers c ON c.id=o.customer_id WHERE """ + _ELIGIBLE + """
        AND o.fulfillment_state='DELIVERED'
        AND o.service_ref='retail:'||o.operation_id
        AND o.rowid>? ORDER BY o.rowid LIMIT ?""", (after,limit))


def _current_source(conn, source):
    from nvl_retail_changes import _source
    row = _source(conn, source["telegram_user_id"], source["id"])
    if not row or any(row[k]!=source[k] for k in ("customer_id","operation_id","service_ref","service_type")):
        return False
    # Do not advertise a renewal/top-up while its paid change is processing.
    return conn.execute("""SELECT 1 FROM orders WHERE source_order_id=?
        AND payment_state='PAID' AND fulfillment_state IN ('WAITING','RUNNING','READY','HOLD')
        LIMIT 1""",(source["id"],)).fetchone() is None


def claim_lifecycle(conn, source, kind, cycle, now):
    if kind not in _NOTICE_TYPES or type(cycle) is not int or cycle <= 0:
        return False
    with store._write(conn):
        if not store.lifecycle_supported(conn) or not _current_source(conn,source):
            return False
        return bool(conn.execute("""INSERT INTO retail_lifecycle_notices
            (order_id,kind,cycle,attempts,attempted_at) VALUES(?,?,?,1,?)
            ON CONFLICT(order_id,kind,cycle) DO UPDATE SET
            attempts=attempts+1,attempted_at=excluded.attempted_at
            WHERE sent_at IS NULL AND attempts<3 AND attempted_at<=excluded.attempted_at-300""",
            (source["id"],kind,cycle,now)).rowcount)


def mark_lifecycle(conn, source, kind, cycle, now):
    with store._write(conn):
        conn.execute("""UPDATE retail_lifecycle_notices SET sent_at=?
            WHERE order_id=? AND kind=? AND cycle=? AND sent_at IS NULL""",
            (now,source["id"],kind,cycle))


def lifecycle_message(source, kind, has_option):
    messages = {
        "EXPIRING": "کمتر از یک روز تا پایان اعتبار اشتراک شما باقی مانده است.",
        "EXPIRED": "اعتبار زمانی اشتراک شما به پایان رسیده است.",
        "LOW_QUOTA": "۱۰ درصد یا کمتر از حجم اشتراک شما باقی مانده است.",
        "QUOTA_EXHAUSTED": "حجم اشتراک شما به پایان رسیده است.",
    }
    oid, service = source["id"], source["service_type"]
    label = "SSH" if service=="ssh" else "V2Ray حجمی" if service=="v2ray_vol" else "V2Ray نامحدود"
    text = "یادآوری اشتراک " + label + "\n" + "شناسه سفارش: " + oid[:8] + "\n\n" + messages[kind]
    if service=="v2ray_vol" and kind in ("EXPIRING","EXPIRED"):
        button = InlineKeyboardButton("خرید اشتراک جدید",style="success",callback_data="retail:catalog:v2ray_vol:0")
    elif has_option:
        button = InlineKeyboardButton("افزایش حجم" if service=="v2ray_vol" else "تمدید اشتراک",
            style="success",callback_data=f"retail:change:{oid}:0")
    else:
        button = InlineKeyboardButton("مشاهده اشتراک",callback_data=f"retail:order:{oid}")
    return text,InlineKeyboardMarkup([[button]])


class LifecycleReminders:
    def __init__(self, *, path, master_connection, ssh_worker, v2ray_worker, port, bot, ready,
                 clock=time.time):
        self.path,self.master_connection=path,master_connection
        self.ssh,self.v2ray,self.port=ssh_worker,v2ray_worker,port
        self.bot,self.ready,self.clock=bot,ready,clock
        self.cursor=0

    async def observe(self, source):
        # Reuse the same ownership checks as the renewal workers.
        with self.master_connection() as conn:
            if source["service_type"]=="ssh":
                owned=self.ssh._owner(conn,source)
            else:
                owned=self.v2ray._owner(conn,source)
        if owned is None:
            return None
        if source["service_type"]=="ssh":
            if owned.hold or owned.status not in ("🟢 فعال","🔴 غیرفعال"):
                return None
            expiry=int(datetime.combine(date.fromisoformat(owned.expiry),day_time.min,timezone.utc).timestamp())
            now=int(self.clock())
            if not now-_DAY < expiry <= now+_DAY:
                return None
            actual=await asyncio.wait_for(self.ssh.read_account(owned.username),timeout=15)
            if actual.expiry!=owned.expiry or actual.password_status!="P" or actual.uid<1000:
                return None
            if owned.status=="🔴 غیرفعال" and expiry>int(self.clock()):
                return None
            with self.master_connection() as conn:
                if self.ssh._owner(conn,source)!=owned:
                    return None
            return dict(expiry=expiry,quota=0,used=0,status="active")
        username,ref,meta=owned
        if self.port.backend_id!=self.v2ray.reader.backend_id:
            return None
        obs=await asyncio.wait_for(self.port.read(username),timeout=15)
        if obs.kind!="PRESENT" or obs.payload.get("username")!=username:
            return None
        p=obs.payload
        expiry=0 if p.get("expire") is None and "expire" in p else p.get("expire")
        quota=0 if p.get("data_limit") is None and "data_limit" in p else p.get("data_limit")
        if type(expiry) is not int or type(quota) is not int or expiry!=meta["expiry_epoch"] or quota!=meta["quota_bytes"]:
            return None
        with self.master_connection() as conn:
            if self.v2ray._owner(conn,source)!=owned:
                return None
        # Unmetered accounts cannot emit quota reminders.
        used=p.get("used_traffic") if source["service_type"]=="v2ray_vol" else None
        return dict(expiry=expiry,quota=quota,used=used,status=p.get("status"))

    async def tick(self):
        if self.ready() is not True:
            return
        from nvl_retail_bot import connect
        from nvl_retail_changes import options
        with connect(self.path) as conn:
            sources=lifecycle_sources(conn,self.cursor)
        if not sources:
            self.cursor=0
            return
        for source in sources:
            self.cursor=source["cursor"]
            try:
                if self.ready() is not True:
                    return
                with connect(self.path) as conn:
                    if not _current_source(conn,source):
                        continue
                actual=await self.observe(source)
                if actual is None or self.ready() is not True:
                    continue
                now=int(self.clock())
                for kind,cycle in lifecycle_events(**actual,now=now):
                    with connect(self.path) as conn:
                        has_option=bool(options(conn,service_type=source["service_type"]))
                        if not claim_lifecycle(conn,source,kind,cycle,now):
                            continue
                    text,keyboard=lifecycle_message(source,kind,has_option)
                    await self.bot.send_message(chat_id=source["telegram_user_id"],text=text,
                        parse_mode=None,reply_markup=keyboard)
                    with connect(self.path) as conn:
                        mark_lifecycle(conn,source,kind,cycle,int(self.clock()))
            except Exception:
                # Do not emit credentials, backend payloads or customer details.
                log.warning("RETAIL_LIFECYCLE_NOTICE_FAILED")

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception:
                log.warning("RETAIL_LIFECYCLE_TICK_FAILED")
            await asyncio.sleep(30)
