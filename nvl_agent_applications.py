"""Private reseller onboarding. All writes use the bot's master DB transaction."""
import math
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

    # Zero preserves applications already submitted before this migration.
    columns = {r[1] for r in db.execute("PRAGMA table_info(agent_applications)")}
    for name, spec in (("minimum", "INTEGER NOT NULL DEFAULT 0"),
                       ("waived_by", "INTEGER"), ("funded_at", "INTEGER")):
        if name not in columns:
            db.execute(f"ALTER TABLE agent_applications ADD COLUMN {name} {spec}")


DEFAULT_MINIMUM = 200_000
CREDIT_FLAGS = {"required": "الزام شارژ اولیه", "direct": "شارژ ثبت‌نام مستقیم",
                "referred": "شارژ ثبت‌نام دعوتی"}


def _amount(db):
    row = db.execute("SELECT value FROM settings WHERE key='signup_minimum'").fetchone()
    return int(row[0]) if row else DEFAULT_MINIMUM


def _minimum(db, parent_id):
    return (_amount(db) if enabled(db, "required") and
            enabled(db, "referred" if parent_id else "direct") else 0)


def needs_credit(row):
    return (row["status"] == "approved" and not row["activated_at"]
            and row["minimum"] > 0 and not row["waived_by"] and not row["funded_at"])


def mark_funded(db, aid):
    """Latch qualification inside the same transaction as the wallet credit."""
    db.execute("""UPDATE agent_applications SET funded_at=? WHERE agent_id=?
        AND status='approved' AND activated_at IS NULL AND minimum>0
        AND waived_by IS NULL AND funded_at IS NULL AND EXISTS (
            SELECT 1 FROM agents WHERE id=? AND telegram_id=agent_applications.telegram_id
            AND balance>=agent_applications.minimum)""", (int(time.time()), aid, aid))


def check_pending_receipt(db, aid):
    if db.execute("SELECT 1 FROM receipts WHERE agent_id=? AND status='pending'",
                  (aid,)).fetchone():
        raise Unavailable("رسید شما در انتظار بررسی است. دوباره واریز نکنید.")


def validate_payment_owner(db, uid, rid, aid):
    # The applicant may already have transferred the quoted sum when the
    # wallet changes. Keep the original amount and require receipt review.
    row = _one(db, rid)
    if (row["telegram_id"] != uid or row["agent_id"] != aid or row["balance"] is None
            or row["status"] != "approved" or row["activated_at"] or not row["minimum"]):
        raise Unavailable("وضعیت حساب تغییر کرد. اگر پرداخت کرده‌اید با مدیر تماس بگیرید.")
    check_pending_receipt(db, aid)


def payment_due(db, uid, rid):
    row = _one(db, rid)
    if row["telegram_id"] != uid or not needs_credit(row):
        raise Unavailable("وضعیت درخواست تغییر کرده است. پیگیری درخواست را بزنید.")
    if row["balance"] is None:
        raise Unavailable("برای بررسی حساب با مدیر تماس بگیرید.")
    check_pending_receipt(db, row["agent_id"])
    amount = math.ceil(row["minimum"] - row["balance"])
    if amount <= 0:
        raise Unavailable("موجودی کافی است. پیگیری درخواست را بزنید.")
    return row["agent_id"], amount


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
    row = db.execute("""SELECT r.*, a.balance, a.username AS login_username
                        FROM agent_applications r LEFT JOIN agents a
                        ON a.id=r.agent_id AND a.telegram_id=r.telegram_id
                        WHERE r.id=?""", (rid,)).fetchone()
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
            row = db.execute("""
                SELECT r.*, a.balance, a.username AS login_username,
                       EXISTS(SELECT 1 FROM receipts WHERE agent_id=r.agent_id
                              AND status='pending') AS pending_receipt
                FROM agent_applications AS r
                LEFT JOIN agents AS a ON a.id=r.agent_id AND a.telegram_id=r.telegram_id
                WHERE r.telegram_id=? ORDER BY r.id DESC LIMIT 1
            """, (uid,)).fetchone()

            if (row and needs_credit(row) and row["balance"] is not None
                    and row["balance"] >= row["minimum"]):
                mark_funded(db, row["agent_id"])
                return _one(db, row["id"])
            return row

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

    def quote(self, parent_id):
        with self.connect() as db:
            return _minimum(db, parent_id)

    def policy(self, actor, key=None, value=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            _check_admin(db, actor)
            if key is not None:
                if key == "minimum":
                    if type(value) is not int or not 1 <= value <= 2**53 - 1:
                        raise Unavailable("مبلغ معتبر به تومان وارد کنید.")
                elif key not in CREDIT_FLAGS or value not in ("0", "1"):
                    raise Unavailable("گزینه نامعتبر است.")
                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                           ("signup_" + key, str(value)))
            return _amount(db), {k: enabled(db, k) for k in CREDIT_FLAGS}

    def due(self, uid, rid):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            return payment_due(db, uid, rid)

    def submit(self, uid, name, phone, parent_id, quoted=None):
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
            minimum = _minimum(db, parent_id)
            if quoted is not None and quoted != minimum:
                raise Unavailable("مبلغ شارژ تغییر کرد. لطفاً از /start درخواست جدید ثبت کنید.")
            rid = db.execute("""INSERT INTO agent_applications
                (telegram_id,name,phone,parent_id,parent_name,status,created_at,minimum)
                VALUES(?,?,?,?,?,'pending',?,?)""", (uid, name, phone, parent_id, parent, now, minimum)).lastrowid
            return _one(db, rid)

    def review(self, actor, rid, decision):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            _check_admin(db, actor)
            row = _one(db, rid)
            if decision == "waive" and needs_credit(row):
                db.execute("UPDATE agent_applications SET waived_by=? WHERE id=?", (actor, rid))
                return _one(db, rid)
            if row["status"] != "pending":
                raise Unavailable("این درخواست قبلاً بررسی شده است.")
            uid = row["telegram_id"]
            now = int(time.time())
            if decision in REASONS:
                db.execute("""UPDATE agent_applications SET status='rejected',reviewer=?,
                              reviewed_at=?,reason=? WHERE id=?""",
                           (actor, now, REASONS[decision], rid))
            elif decision in ("approve", "exempt"):
                _check_new(db, uid)
                _parent(db, uid, row["parent_id"])
                username = "agent_" + secrets.token_hex(4)
                if username == self.master_username:
                    raise Unavailable("لطفاً دوباره تلاش کنید.")
                aid, _ = insert_agent(db, username, None, row["name"], row["parent_id"], uid)
                db.execute("""UPDATE agent_applications SET status='approved',reviewer=?,
                              reviewed_at=?,agent_id=?,waived_by=? WHERE id=?""",
                           (actor, now, aid, actor if decision == "exempt" else None, rid))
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
            if needs_credit(row):
                mark_funded(db, aid)
                if needs_credit(_one(db, rid)):
                    raise Unavailable("ابتدا شارژ اولیه را تکمیل کنید.")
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
