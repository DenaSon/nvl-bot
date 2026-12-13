"""Private reseller onboarding. All writes use the bot's master DB transaction."""
import re
import secrets
import sqlite3
import string
import time
from dataclasses import dataclass

import nvl_daily_business
from nvl_superadmin_access import is_revoked_principal

COOLDOWN = 7 * 86400
PAGE_SIZE = 8
CHANNELS = {"public": "ثبت‌نام مستقیم", "invite": "دعوت نماینده"}
REASONS = {"info": "اطلاعات ناقص است", "capacity": "فعلاً ظرفیت همکاری نداریم",
           "other": "شرایط همکاری تأیید نشد"}


class Unavailable(Exception):
    """Safe Persian message to show when a request cannot proceed."""


def install_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS agent_applications (
        id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_id INTEGER NOT NULL,
        name TEXT NOT NULL, phone TEXT NOT NULL,
        parent_id INTEGER NOT NULL DEFAULT 0, parent_name TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
        created_at INTEGER NOT NULL, reviewed_at INTEGER, reviewer INTEGER,
        reason TEXT, agent_id INTEGER UNIQUE, activated_at INTEGER
    )""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS agent_application_open
                  ON agent_applications(telegram_id) WHERE status != 'rejected'""")
    db.execute("""CREATE INDEX IF NOT EXISTS agent_application_user
                  ON agent_applications(telegram_id,id)""")
    db.execute("""CREATE INDEX IF NOT EXISTS agent_application_queue
                  ON agent_applications(status,id)""")


def insert_agent(db, username, password_hash, name, parent_id, telegram_id=0):
    """Common creation path for manual and approved accounts. NULL cannot log in."""
    alphabet = string.ascii_uppercase + string.digits
    ref = "REF-" + "".join(secrets.choice(alphabet) for _ in range(6))
    aid = db.execute(
        """INSERT INTO agents(username,password,name,referral_code,parent_id,telegram_id)
           VALUES(?,?,?,?,?,?)""",
        (username, password_hash, name, ref, parent_id, telegram_id),
    ).lastrowid
    nvl_daily_business.record_event(
        db, kind="AGENT_CREATED", agent_id=aid, source_key=f"agent:{aid}")
    return aid, ref


def _check_admin(db, actor):
    if is_revoked_principal(actor) or not db.execute(
        "SELECT 1 FROM bot_access WHERE telegram_id=? AND role='super_admin' AND active=1",
        (actor,),
    ).fetchone():
        raise Unavailable("دسترسی ندارید.")


def _check_new(db, uid):
    if db.execute("SELECT 1 FROM agents WHERE telegram_id=?", (uid,)).fetchone():
        raise Unavailable("شما قبلاً نماینده شده‌اید. از بخش ورود به پنل استفاده کنید.")


def _check_channel(db, channel):
    if not enabled(db, channel):
        raise Unavailable("این روش ثبت‌نام فعلاً غیرفعال است.")


def enabled(db, channel):
    row = db.execute("SELECT value FROM settings WHERE key=?", ("signup_" + channel,)).fetchone()
    return row is None or row[0] == "1"


def _parent(db, uid, parent_id):
    if not parent_id:
        return "بدون معرف"
    row = db.execute("SELECT name,telegram_id FROM agents WHERE id=? AND COALESCE(username_prefix,'') != ''", (parent_id,)).fetchone()
    if not row or row[1] == uid:
        raise Unavailable("معرف معتبر نیست. لینک دعوت جدید بگیرید.")
    return row[0]


def _one(db, rid):
    row = db.execute("SELECT * FROM agent_applications WHERE id=?", (rid,)).fetchone()
    if not row:
        raise Unavailable("درخواست پیدا نشد.")
    return row


@dataclass
class Applications:
    connect: object
    master_username: str

    def latest(self, uid):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            return db.execute("""
                SELECT r.*, a.username AS login_username
                FROM agent_applications AS r
                LEFT JOIN agents AS a ON a.id=r.agent_id AND a.telegram_id=r.telegram_id
                WHERE r.telegram_id=? ORDER BY r.id DESC LIMIT 1
            """, (uid,)).fetchone()

    def inviter(self, uid, code):
        with self.connect() as db:
            _check_new(db, uid)
            _check_channel(db, "invite" if code else "public")
            if not code:
                return 0, "بدون معرف"
            row = db.execute("SELECT id FROM agents WHERE referral_code=?", (code,)).fetchone()
            if not row:
                raise Unavailable("لینک دعوت معتبر نیست. لینک جدید بگیرید.")
            return row[0], _parent(db, uid, row[0])

    def invite_code(self, aid, uid):
        with self.connect() as db:
            _check_channel(db, "invite")
            row = db.execute("""SELECT referral_code FROM agents WHERE id=? AND telegram_id=?
                                AND COALESCE(username_prefix,'') != ''""", (aid, uid)).fetchone()
            if not row or not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", row[0] or ""):
                raise Unavailable("لینک دعوت در دسترس نیست.")
            return row[0]

    def submit(self, uid, name, phone, parent_id):
        if not (1 <= len(name) <= 80 and re.fullmatch(r"\+?[0-9]{7,15}", phone)):
            raise Unavailable("نام یا شماره تماس معتبر نیست.")
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            _check_new(db, uid)
            _check_channel(db, "invite" if parent_id else "public")
            parent = _parent(db, uid, parent_id)
            now = int(time.time())
            last = db.execute("""SELECT status,reviewed_at FROM agent_applications
                                 WHERE telegram_id=? ORDER BY id DESC LIMIT 1""", (uid,)).fetchone()
            if last:
                if last[0] != "rejected":
                    raise Unavailable("قبلاً ثبت شده است. پیگیری درخواست را بزنید.")
                if last[1] + COOLDOWN > now:
                    raise Unavailable("۷ روز بعد از رد درخواست می‌توانید دوباره اقدام کنید.")
            rid = db.execute("""INSERT INTO agent_applications
                (telegram_id,name,phone,parent_id,parent_name,status,created_at)
                VALUES(?,?,?,?,?,'pending',?)""", (uid, name, phone, parent_id, parent, now)).lastrowid
            return _one(db, rid)

    def review(self, actor, rid, decision):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            _check_admin(db, actor)
            row = _one(db, rid)
            if row["status"] != "pending":
                raise Unavailable("این درخواست قبلاً بررسی شده است.")
            uid = row["telegram_id"]
            now = int(time.time())
            if decision in REASONS:
                db.execute("""UPDATE agent_applications SET status='rejected',reviewer=?,
                              reviewed_at=?,reason=? WHERE id=?""",
                           (actor, now, REASONS[decision], rid))
            elif decision == "approve":
                _check_new(db, uid)
                _parent(db, uid, row["parent_id"])
                username = "agent_" + secrets.token_hex(4)
                if username == self.master_username:
                    raise Unavailable("لطفاً دوباره تلاش کنید.")
                aid, _ = insert_agent(db, username, None, row["name"], row["parent_id"], uid)
                db.execute("""UPDATE agent_applications SET status='approved',reviewer=?,
                              reviewed_at=?,agent_id=? WHERE id=?""", (actor, now, aid, rid))
            else:
                raise Unavailable("گزینه معتبر نیست.")
            return _one(db, rid)

    def activate(self, uid, rid, password_hash):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            row = _one(db, rid)
            if row["telegram_id"] != uid or row["status"] != "approved" or row["activated_at"]:
                raise Unavailable("امکان تعیین رمز برای این درخواست وجود ندارد.")
            aid = row["agent_id"]
            changed = db.execute("""UPDATE agents SET password=?
                WHERE id=? AND telegram_id=? AND password IS NULL""", (password_hash, aid, uid))
            if changed.rowcount != 1:
                raise Unavailable("حساب تغییر کرده است. با مدیر تماس بگیرید.")
            db.execute("UPDATE agent_applications SET activated_at=? WHERE id=?",
                       (int(time.time()), rid))
            return aid, db.execute("SELECT username FROM agents WHERE id=?", (aid,)).fetchone()[0]

    def detail(self, actor, rid):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            _check_admin(db, actor)
            return _one(db, rid)

    def queue(self, actor, history, page):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            _check_admin(db, actor)
            where = "status!='pending'" if history else "status='pending'"
            order = "reviewed_at DESC,id DESC" if history else "id"
            return db.execute(f"""SELECT id,name,status FROM agent_applications WHERE {where}
                ORDER BY {order} LIMIT ? OFFSET ?""", (PAGE_SIZE+1, page*PAGE_SIZE)).fetchall()

    def channels(self, actor, channel=None, value=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            _check_admin(db, actor)
            if channel in CHANNELS and value in ("0", "1"):
                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                           ("signup_" + channel, value))
            return {key: enabled(db, key) for key in CHANNELS}
