"""Private reseller onboarding. All writes use the bot's master DB transaction."""
import math
import re
import secrets
import sqlite3
import string
import time
from decimal import Decimal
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
                       ("waived_by", "INTEGER"), ("funded_at", "INTEGER"),
                       ("prepaid", "INTEGER NOT NULL DEFAULT 0"), ("submitted_at", "INTEGER"),
                       ("refund_at", "INTEGER"), ("refund_by", "INTEGER")):
        if name not in columns:
            db.execute(f"ALTER TABLE agent_applications ADD COLUMN {name} {spec}")

    # Separate Telegram identity from NVL credentials; installation is additive
    # and does not infer a Telegram handle from the login username.
    db.execute("""CREATE TABLE IF NOT EXISTS agent_telegram_profiles (
        telegram_id INTEGER PRIMARY KEY,
        telegram_username TEXT,
        observed_at_ms INTEGER NOT NULL
    )""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS agent_telegram_username_unique
        ON agent_telegram_profiles(telegram_username COLLATE NOCASE)
        WHERE telegram_username IS NOT NULL""")


_UNKNOWN_USERNAME = object()


def observe_telegram_profile(db, uid, username, *, observed_at_ms=None):
    """Persist only a known agent's own Telegram identity, not user-entered text.

    The caller owns the transaction. Missing input and an explicit Telegram
    username=None have different meanings. Handle ownership can change.
    """
    if type(uid) is not int or not 0 < uid < 2**53 or username is _UNKNOWN_USERNAME:
        return False
    if username is not None and (not isinstance(username, str)
                                 or not re.fullmatch(r"[A-Za-z0-9_]{1,32}", username)):
        return False
    stamp = time.time_ns() // 1_000_000 if observed_at_ms is None else observed_at_ms
    if type(stamp) is not int or stamp <= 0:
        return False
    if not db.execute("SELECT 1 FROM agents WHERE telegram_id=? LIMIT 1", (uid,)).fetchone():
        return False
    old = db.execute("SELECT telegram_username,observed_at_ms FROM agent_telegram_profiles WHERE telegram_id=?",
                     (uid,)).fetchone()
    if old and stamp <= old[1]:
        return False
    if username is not None:
        other = db.execute("SELECT telegram_id,observed_at_ms FROM agent_telegram_profiles "
                           "WHERE telegram_username=? COLLATE NOCASE AND telegram_id<>?",
                           (username,uid)).fetchone()
        if other:
            if other[1] >= stamp:
                return False
            # A newer genuine observation owns this handle; invalidate the
            # older mapping rather than linking to the wrong Telegram account.
            db.execute("UPDATE agent_telegram_profiles SET telegram_username=NULL,observed_at_ms=? WHERE telegram_id=?",
                       (stamp,other[0]))
    db.execute("""INSERT INTO agent_telegram_profiles(telegram_id,telegram_username,observed_at_ms)
                  VALUES(?,?,?) ON CONFLICT(telegram_id) DO UPDATE SET
                  telegram_username=excluded.telegram_username,observed_at_ms=excluded.observed_at_ms""",
               (uid,username,stamp))
    return True


def telegram_profile_for_agent(db, aid):
    """Internal identity lookup, not an authorization boundary for team UI."""
    row = db.execute("""SELECT a.telegram_id,p.telegram_username,p.observed_at_ms
        FROM agents a LEFT JOIN agent_telegram_profiles p ON p.telegram_id=a.telegram_id
        WHERE a.id=? AND a.telegram_id>0""", (aid,)).fetchone()
    if not row:
        return None
    return dict(telegram_id=row[0], telegram_username=row[1], observed_at_ms=row[2])

def team_viewer_allowed(db, aid, uid):
    """A persisted agent session must still belong to this private Telegram user."""
    if (type(aid) is not int or aid <= 0 or type(uid) is not int or uid <= 0
            or is_revoked_principal(uid)):
        return False
    return bool(db.execute("""SELECT 1 FROM agents a
        WHERE a.id=? AND a.telegram_id=?
        AND NOT EXISTS (SELECT 1 FROM agent_applications r
                        WHERE r.agent_id=a.id AND r.activated_at IS NULL)""", (aid,uid)).fetchone())


def team_contact_snapshot(db, parent_id, viewer_uid, child_id):
    """Resolve the current direct child only, never accept Telegram ID from callback."""
    if (not team_viewer_allowed(db, parent_id, viewer_uid)
            or type(child_id) is not int or child_id <= 0 or child_id == parent_id):
        return None
    row = db.execute("""SELECT a.telegram_id FROM agents a
        WHERE a.id=? AND a.parent_id=? AND a.telegram_id>0 AND a.telegram_id<>?
        AND NOT EXISTS (SELECT 1 FROM agent_applications r
                        WHERE r.agent_id=a.id AND r.activated_at IS NULL)""",
        (child_id,parent_id,viewer_uid)).fetchone()
    if not row or is_revoked_principal(row[0]):
        return None
    return telegram_profile_for_agent(db,child_id)


def confirm_team_contact(db, parent_id, viewer_uid, child_id, telegram_id, username, observed_at_ms):
    """Recheck the relationship after Telegram I/O; reject a newer conflicting observation."""
    current = team_contact_snapshot(db,parent_id,viewer_uid,child_id)
    if not current or current["telegram_id"] != telegram_id:
        return False
    if username is not None and (not isinstance(username,str)
                                 or not re.fullmatch(r"[A-Za-z0-9_]{1,32}",username)):
        return False
    observe_telegram_profile(db,telegram_id,username,observed_at_ms=observed_at_ms)
    current = team_contact_snapshot(db,parent_id,viewer_uid,child_id)
    if not current or current["telegram_id"] != telegram_id:
        return False
    # A newer observation (including handle reassignment) always wins.
    return (current["observed_at_ms"] is not None
            and current["observed_at_ms"] >= observed_at_ms
            and current["telegram_username"] == username)


DEFAULT_MINIMUM = 200_000
CREDIT_FLAGS = {"required": "الزام شارژ اولیه", "direct": "شارژ ثبت‌نام مستقیم",
                "referred": "شارژ ثبت‌نام دعوتی"}


def _amount(db):
    row = db.execute("SELECT value FROM settings WHERE key='signup_minimum'").fetchone()
    return int(row[0]) if row else DEFAULT_MINIMUM


def _minimum(db, parent_id):
    # Legacy toggles are intentionally ignored for all new registrations.
    amount = _amount(db)
    if not 1 <= amount <= 2**53 - 1:
        raise Unavailable("حداقل شارژ معتبر نیست. با مدیریت تماس بگیرید.")
    return amount


def is_prepaid(row):
    return "prepaid" in row.keys() and row["prepaid"] == 1


def is_draft(row):
    return is_prepaid(row) and row["status"] == "pending" and row["submitted_at"] is None


def needs_credit(row):
    if is_draft(row):
        return row["balance"] is None or row["balance"] < row["minimum"]
    return (row["status"] == "approved" and not row["activated_at"]
            and row["minimum"] > 0 and not row["waived_by"] and not row["funded_at"])


def frozen_account(db, aid):
    return bool(db.execute("SELECT 1 FROM agent_applications WHERE agent_id=? "
                           "AND prepaid=1 AND activated_at IS NULL", (aid,)).fetchone())


def _confirmed_payments(db, row):
    """Only matching settled receipt events may qualify a new applicant."""
    aid = row["agent_id"]
    receipts = db.execute(
        "SELECT id,amount,card_owner_agent_id FROM receipts WHERE agent_id=? AND status='approved' ORDER BY id",
        (aid,)).fetchall()
    total = Decimal(0)
    for rid, amount, owner in receipts:
        value = Decimal(str(amount))
        expected = "PARTNER_TRANSFER" if owner is not None else "BANK_TOPUP"
        event = db.execute("SELECT kind,agent_id,amount_toman,card_owner_agent_id FROM nvl_business_events WHERE event_key=?",
                           (f"receipt:{rid}",)).fetchone()
        if (not value.is_finite() or value <= 0 or not event
                or tuple(event) != (expected, aid, amount, owner)):
            raise Unavailable("اعتبار نیازمند تطبیق مالی توسط مدیر است.")
        total += value
    return receipts, total


def _qualified(db, row):
    if row["balance"] is None or row["minimum"] <= 0:
        return False
    balance = Decimal(str(row["balance"]))
    _, confirmed = _confirmed_payments(db, row)
    return balance.is_finite() and balance == confirmed and confirmed >= row["minimum"]


def mark_funded(db, aid):
    """Latch qualification inside the same transaction as the wallet credit."""
    db.execute("""UPDATE agent_applications SET funded_at=? WHERE agent_id=?
        AND (status='approved' OR (prepaid=1 AND status='pending')) AND activated_at IS NULL AND minimum>0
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
            or not (is_draft(row) or (not is_prepaid(row) and row["status"] == "approved"))
            or row["activated_at"] or not row["minimum"]):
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


def insert_agent(db, username, password_hash, name, parent_id, telegram_id=0, *, record_created=True):
    """Common creation path for manual and approved accounts. NULL cannot log in."""
    alphabet = string.ascii_uppercase + string.digits
    ref = "REF-" + "".join(secrets.choice(alphabet) for _ in range(6))
    aid = db.execute(
        """INSERT INTO agents(username,password,name,referral_code,parent_id,telegram_id)
           VALUES(?,?,?,?,?,?)""",
        (username, password_hash, name, ref, parent_id, telegram_id),
    ).lastrowid
    if record_created:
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
    if not row or row[1] == uid or frozen_account(db, parent_id):
        raise Unavailable("معرف معتبر نیست. لینک دعوت جدید بگیرید.")
    return row[0]


def _one(db, rid):
    row = db.execute("""SELECT r.*, a.balance, a.username AS login_username
                        , EXISTS(SELECT 1 FROM receipts WHERE agent_id=r.agent_id AND status='pending') AS pending_receipt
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

            if (row and not is_prepaid(row) and needs_credit(row) and row["balance"] is not None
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
            if not row or frozen_account(db, aid) or not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", row[0] or ""):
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
                else:
                    raise Unavailable("شارژ اولیه الزامی است و امکان غیرفعال‌سازی ندارد.")
                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                           ("signup_" + key, str(value)))
            return _amount(db), {k: True for k in CREDIT_FLAGS}

    def due(self, uid, rid):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            return payment_due(db, uid, rid)

    def prepare(self, uid, name, phone, parent_id, quoted=None, *, telegram_username=_UNKNOWN_USERNAME):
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
            username = "agent_" + secrets.token_hex(4)
            if username == self.master_username:
                raise Unavailable("لطفاً دوباره تلاش کنید.")
            aid, _ = insert_agent(db, username, None, name, parent_id, uid, record_created=False)
            rid = db.execute("""INSERT INTO agent_applications
                (telegram_id,name,phone,parent_id,parent_name,status,created_at,minimum,agent_id,prepaid)
                VALUES(?,?,?,?,?,'pending',?,?,?,1)""",
                (uid, name, phone, parent_id, parent, now, minimum, aid)).lastrowid
            observe_telegram_profile(db, uid, telegram_username)
            return _one(db, rid)

    def observe_profile(self, uid, username, *, observed_at_ms=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return observe_telegram_profile(db, uid, username, observed_at_ms=observed_at_ms)

    def submit(self, uid, rid):
        """Submit a funded draft exactly once; never submit an unpaid draft."""
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            row = _one(db, rid)
            if row["telegram_id"] != uid or not is_draft(row):
                raise Unavailable("این مرحله معتبر نیست. وضعیت درخواست را بررسی کنید.")
            # The channel was checked at draft creation. Do not trap money
            # if management later stops admitting new applicants.
            _parent(db, uid, row["parent_id"])
            check_pending_receipt(db, row["agent_id"])
            if not _qualified(db, row):
                raise Unavailable("ابتدا حداقل شارژ اولیه تأییدشده را تکمیل کنید.")
            db.execute("UPDATE agent_applications SET submitted_at=?,funded_at=COALESCE(funded_at,?) WHERE id=?",
                       (int(time.time()), int(time.time()), rid))
            return _one(db, rid)

    def refund_details(self, actor, rid):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            _check_admin(db, actor)
            row = _one(db, rid)
            if not is_prepaid(row) or row["status"] != "rejected" or row["refund_at"]:
                raise Unavailable("این پرونده در انتظار تسویه نیست.")
            check_pending_receipt(db, row["agent_id"])
            receipts, confirmed = _confirmed_payments(db, row)
            if row["balance"] is None or Decimal(str(row["balance"])) != confirmed:
                raise Unavailable("موجودی با رسیدهای تأییدشده تطبیق ندارد.")
            return row, receipts

    def _refund(self, db, row, actor):
        if not is_prepaid(row) or row["status"] != "rejected" or row["refund_at"]:
            raise Unavailable("این پرونده در انتظار تسویه نیست.")
        aid = row["agent_id"]
        check_pending_receipt(db, aid)
        receipts, confirmed = _confirmed_payments(db, row)
        if row["balance"] is None or Decimal(str(row["balance"])) != confirmed:
            raise Unavailable("موجودی با رسیدهای تأییدشده تطبیق ندارد؛ تسویه دستی بررسی شود.")
        for receipt_id, amount, owner in receipts:
            if owner is not None:
                if db.execute("UPDATE agents SET balance=balance+? WHERE id=? AND id<>? "
                              "AND balance IS NOT NULL AND balance+? < ?",
                              (amount, owner, aid, amount, float("inf"))).rowcount != 1:
                    raise Unavailable("صاحب کارت یافت نشد؛ تسویه نیازمند بررسی مالی است.")
            if nvl_daily_business.record_event(
                    db, kind="SIGNUP_REFUND", agent_id=aid, amount=amount,
                    card_owner_agent_id=owner, source_key=f"signup-refund:{receipt_id}") != 1:
                raise Unavailable("این رسید قبلاً تسویه شده است.")
        if db.execute("UPDATE agents SET balance=0,telegram_id=0,parent_id=0 WHERE id=? AND telegram_id=? AND password IS NULL",
                      (aid, row["telegram_id"])).rowcount != 1:
            raise Unavailable("حساب موقت تغییر کرده است؛ تسویه انجام نشد.")
        db.execute("UPDATE agent_applications SET refund_at=?,refund_by=? WHERE id=?",
                   (int(time.time()), actor, row["id"]))
        return _one(db, row["id"])

    def review(self, actor, rid, decision):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            _check_admin(db, actor)
            row = _one(db, rid)
            if decision == "refund":
                return self._refund(db, row, actor)
            if decision in ("waive", "exempt"):
                raise Unavailable("معافیت جدید از شارژ اولیه مجاز نیست.")
            if row["status"] != "pending":
                raise Unavailable("این درخواست قبلاً بررسی شده است.")
            uid = row["telegram_id"]
            now = int(time.time())
            if decision in REASONS:
                if is_prepaid(row):
                    check_pending_receipt(db, row["agent_id"])
                db.execute("""UPDATE agent_applications SET status='rejected',reviewer=?,
                              reviewed_at=?,reason=? WHERE id=?""",
                           (actor, now, REASONS[decision], rid))
                if is_prepaid(row) and row["balance"] == 0:
                    return self._refund(db, _one(db, rid), actor)
            elif decision == "approve":
                _parent(db, uid, row["parent_id"])
                if is_prepaid(row):
                    if is_draft(row):
                        raise Unavailable("متقاضی هنوز درخواست نهایی را ارسال نکرده است.")
                    check_pending_receipt(db, row["agent_id"])
                    if not _qualified(db, row):
                        raise Unavailable("شارژ اولیه تأییدشده کافی نیست.")
                    aid = row["agent_id"]
                    if nvl_daily_business.record_event(
                            db, kind="AGENT_CREATED", agent_id=aid, source_key=f"agent:{aid}") != 1:
                        raise Unavailable("این حساب قبلاً ثبت شده است.")
                else:
                    # Existing applications retain the policy captured when submitted.
                    _check_new(db, uid)
                    username = "agent_" + secrets.token_hex(4)
                    if username == self.master_username:
                        raise Unavailable("لطفاً دوباره تلاش کنید.")
                    aid, _ = insert_agent(db, username, None, row["name"], row["parent_id"], uid)
                db.execute("""UPDATE agent_applications SET status='approved',reviewer=?,
                              reviewed_at=?,agent_id=? WHERE id=?""",
                           (actor, now, aid, rid))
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
            if is_prepaid(row):
                check_pending_receipt(db, aid)
                if not row["submitted_at"] or not _qualified(db, row):
                    raise Unavailable("ابتدا شارژ اولیه را تکمیل کنید.")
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
            where = ("status!='pending'" if history else "status='pending' AND (prepaid=0 OR submitted_at IS NOT NULL)")
            order = "reviewed_at DESC,id DESC" if history else "id"
            return db.execute(f"""SELECT id,name,status FROM agent_applications WHERE {where}
                ORDER BY {order} LIMIT ? OFFSET ?""", (PAGE_SIZE+1, page*PAGE_SIZE)).fetchall()

    def drafts(self, actor, page):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            _check_admin(db, actor)
            return db.execute("""SELECT id,name,status FROM agent_applications
                WHERE prepaid=1 AND status='pending' AND submitted_at IS NULL
                ORDER BY id LIMIT ? OFFSET ?""", (PAGE_SIZE+1,page*PAGE_SIZE)).fetchall()

    def channels(self, actor, channel=None, value=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            _check_admin(db, actor)
            if channel in CHANNELS and value in ("0", "1"):
                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                           ("signup_" + channel, value))
            return {key: enabled(db, key) for key in CHANNELS}
