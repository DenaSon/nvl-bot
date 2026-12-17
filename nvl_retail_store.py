"""Independent SQLite catalog and orders for the NVL Retail MVP.

No Master DB writes, provisioning or automatic migrations.
A published product is an immutable price/parameter version. The pending
order itself is the durable purchase intent; no extra queue is needed yet.
"""
from contextlib import contextmanager
import re
import sqlite3
import uuid

import nvl_retail_core_contract as core

APP_ID = 0x4E564C52  # NVLR
SCHEMA_VERSION = 11


def _upgrade_v1(conn):
    # Existing preview orders are explicitly ineligible for real payments.
    conn.execute("ALTER TABLE orders ADD COLUMN checkout_mode TEXT NOT NULL DEFAULT 'PREVIEW' CHECK(checkout_mode IN ('PREVIEW','LIVE'))")
    conn.execute("ALTER TABLE orders ADD COLUMN payment_state TEXT NOT NULL DEFAULT 'UNPAID' CHECK(payment_state IN ('UNPAID','PAID'))")
    conn.execute("ALTER TABLE orders ADD COLUMN invoice_issued INTEGER NOT NULL DEFAULT 0 CHECK(invoice_issued IN (0,1))")
    conn.execute("ALTER TABLE orders ADD COLUMN checkout_id TEXT")
    conn.execute("CREATE UNIQUE INDEX retail_checkout_id ON orders(checkout_id) WHERE checkout_id IS NOT NULL")
    conn.execute("""CREATE TABLE payments (
        charge_id TEXT PRIMARY KEY NOT NULL,
        order_id TEXT REFERENCES orders(id),
        invoice_payload TEXT NOT NULL,
        telegram_user_id INTEGER NOT NULL CHECK(telegram_user_id>0),
        amount INTEGER NOT NULL CHECK(amount>0),
        currency TEXT NOT NULL,
        disposition TEXT NOT NULL CHECK(disposition IN ('ACCEPTED','HOLD')),
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("CREATE UNIQUE INDEX retail_paid_order ON payments(order_id) WHERE disposition='ACCEPTED'")
    conn.execute("PRAGMA user_version=2")


def _upgrade_v2(conn):
    conn.execute("ALTER TABLE products ADD COLUMN price_toman INTEGER CHECK(price_toman>0)")
    conn.execute("ALTER TABLE products ADD COLUMN stars_configured INTEGER NOT NULL DEFAULT 1 CHECK(stars_configured IN (0,1))")
    conn.execute("ALTER TABLE orders ADD COLUMN price_toman INTEGER CHECK(price_toman>0)")
    conn.execute("ALTER TABLE orders ADD COLUMN payment_method TEXT NOT NULL DEFAULT 'STARS' CHECK(payment_method IN ('STARS','RECEIPT'))")
    conn.execute("""CREATE TABLE receipt_settings (
        id INTEGER PRIMARY KEY CHECK(id=1), card_number TEXT NOT NULL,
        card_holder TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE bank_receipts (
        id INTEGER PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
        file_unique_id TEXT NOT NULL UNIQUE, sha256 TEXT NOT NULL UNIQUE,
        photo BLOB NOT NULL CHECK(length(photo) BETWEEN 1 AND 2097152),
        state TEXT NOT NULL DEFAULT 'PENDING' CHECK(state IN ('PENDING','APPROVED','REJECTED')),
        reviewer_id INTEGER, reason TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        reviewed_at TEXT
    )""")
    conn.execute("CREATE UNIQUE INDEX receipt_open_order ON bank_receipts(order_id) WHERE state IN ('PENDING','APPROVED')")
    conn.execute("PRAGMA user_version=3")


def _upgrade_v3(conn):
    conn.execute("""ALTER TABLE orders ADD COLUMN fulfillment_state TEXT NOT NULL DEFAULT 'WAITING'
        CHECK(fulfillment_state IN ('WAITING','RUNNING','HOLD','READY','DELIVERED'))""")
    conn.execute("ALTER TABLE orders ADD COLUMN service_ref TEXT")
    conn.execute("CREATE UNIQUE INDEX retail_order_service ON orders(service_ref) WHERE service_ref IS NOT NULL")
    conn.execute("CREATE INDEX retail_fulfillment_queue ON orders(payment_method,payment_state,fulfillment_state)")
    conn.execute("PRAGMA user_version=4")


def _upgrade_v4(conn):
    # Small notification markers, no broker or external queue. Receipt
    # decisions are durable before any Telegram send.
    conn.execute("ALTER TABLE bank_receipts ADD COLUMN customer_notified_at TEXT")
    conn.execute("ALTER TABLE bank_receipts ADD COLUMN customer_attempt_at TEXT")
    conn.execute("""CREATE TABLE receipt_admin_notices (
        receipt_id INTEGER NOT NULL REFERENCES bank_receipts(id),
        admin_id INTEGER NOT NULL CHECK(admin_id>0),
        attempted_at TEXT NOT NULL,
        sent_at TEXT,
        PRIMARY KEY(receipt_id,admin_id)
    )""")
    conn.execute("PRAGMA user_version=5")


def _upgrade_v5(conn):
    conn.execute("""CREATE TABLE retail_redelivery (
        order_id TEXT PRIMARY KEY NOT NULL REFERENCES orders(id),
        requested_at INTEGER NOT NULL,
        attempted_at INTEGER,
        attempt_token TEXT,
        state TEXT NOT NULL CHECK(state IN ('PENDING','SENT','FAILED'))
    )""")
    conn.execute("CREATE INDEX retail_redelivery_pending ON retail_redelivery(state,requested_at)")
    conn.execute("PRAGMA user_version=6")


def _upgrade_v6(conn):
    # Independent immutable prices for changes. A change order must never be
    # interpreted as a new account by the existing fulfillment worker.
    conn.execute("""CREATE TABLE retail_change_options (
        id INTEGER PRIMARY KEY,
        service_type TEXT NOT NULL CHECK(service_type IN ('ssh','v2ray','v2ray_vol')),
        action TEXT NOT NULL CHECK(action IN ('renew','add_volume')),
        quantity INTEGER NOT NULL CHECK(quantity>0),
        price_toman INTEGER NOT NULL CHECK(price_toman>0),
        active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK ((action='renew' AND service_type IN ('ssh','v2ray'))
            OR (action='add_volume' AND service_type='v2ray_vol'))
    )""")
    conn.execute("""ALTER TABLE orders ADD COLUMN action TEXT NOT NULL DEFAULT 'create'
        CHECK(action IN ('create','renew','add_volume'))""")
    conn.execute("ALTER TABLE orders ADD COLUMN source_order_id TEXT REFERENCES orders(id)")
    conn.execute("ALTER TABLE orders ADD COLUMN change_option_id INTEGER REFERENCES retail_change_options(id)")
    conn.execute("CREATE INDEX retail_change_source ON orders(source_order_id,state,fulfillment_state)")
    conn.execute("PRAGMA user_version=7")


def _upgrade_v7(conn):
    # Only nonsecret delivery intent; existing rows retain normal redelivery.
    conn.execute("""ALTER TABLE retail_redelivery ADD COLUMN request_kind TEXT NOT NULL
        DEFAULT 'DETAILS' CHECK(request_kind IN ('DETAILS','QR','LINK'))""")
    conn.execute("PRAGMA user_version=8")


def _upgrade_v8(conn):
    conn.execute("""CREATE TABLE retail_support_settings (
        id INTEGER PRIMARY KEY CHECK(id=1),
        username TEXT NOT NULL
    )""")
    conn.execute("PRAGMA user_version=9")


def _upgrade_v9(conn):
    conn.execute("""CREATE TABLE retail_lifecycle_notices (
        order_id TEXT NOT NULL REFERENCES orders(id),
        kind TEXT NOT NULL CHECK(kind IN ('EXPIRING','EXPIRED','LOW_QUOTA','QUOTA_EXHAUSTED')),
        cycle INTEGER NOT NULL CHECK(cycle>0),
        attempts INTEGER NOT NULL CHECK(attempts BETWEEN 1 AND 3),
        attempted_at INTEGER NOT NULL,
        sent_at INTEGER,
        PRIMARY KEY(order_id,kind,cycle)
    )""")
    conn.execute("PRAGMA user_version=10")


def _upgrade_v10(conn):
    conn.execute("""CREATE TABLE retail_service_status (
        order_id TEXT PRIMARY KEY REFERENCES orders(id),
        state TEXT NOT NULL CHECK(state IN ('PENDING','DISABLED')),
        token TEXT NOT NULL,
        actor INTEGER NOT NULL CHECK(actor>0),
        target TEXT NOT NULL CHECK(target IN ('active','disabled')),
        previous_disabled INTEGER NOT NULL CHECK(previous_disabled IN (0,1)),
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("PRAGMA user_version=11")


def status_supported(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0]==SCHEMA_VERSION


def status_blocked(conn,order_id):
    return status_supported(conn) and conn.execute(
        "SELECT 1 FROM retail_service_status WHERE order_id=?",(order_id,)).fetchone() is not None


def connection_actions_supported(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0] in (8, 9, 10, SCHEMA_VERSION)


def lifecycle_supported(conn):
    return conn.execute("PRAGMA user_version").fetchone()[0] in (10, SCHEMA_VERSION)


def normalize_support_username(value):
    """Only public Telegram usernames, never arbitrary URLs or query strings."""
    if type(value) is not str:
        raise ValueError("invalid support username")
    username = value.strip().removeprefix("@")
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9]", username) is None:
        raise ValueError("invalid support username")
    return username


def support_username(conn):
    _check(conn)
    if conn.execute("PRAGMA user_version").fetchone()[0] not in (9, 10, SCHEMA_VERSION):
        return None
    row = conn.execute("SELECT username FROM retail_support_settings WHERE id=1").fetchone()
    if not row:
        return None
    try:
        return normalize_support_username(row[0])
    except ValueError:
        return None


def set_support_username(conn, *, username):
    username = normalize_support_username(username)
    # This explicit superadmin setting operation may upgrade an older Retail DB;
    # normal storefront reads and startup never migrate it.
    _check(conn)
    if conn.execute("PRAGMA user_version").fetchone()[0] not in (9, 10, SCHEMA_VERSION):
        initialize(conn)
    with _write(conn):
        conn.execute("""INSERT INTO retail_support_settings(id,username)
            VALUES(1,?) ON CONFLICT(id) DO UPDATE SET username=excluded.username""", (username,))
    return username


def clear_support_username(conn):
    _check(conn)
    if conn.execute("PRAGMA user_version").fetchone()[0] not in (9, 10, SCHEMA_VERSION):
        return False
    with _write(conn):
        return bool(conn.execute("DELETE FROM retail_support_settings WHERE id=1").rowcount)


def initialize(conn):
    """Explicitly initialize an empty Retail DB, never a Legacy database."""
    if conn.in_transaction:
        raise RuntimeError("initialization requires an idle connection")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("BEGIN IMMEDIATE")
    try:
        app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        expected = {"customers", "products", "orders"}
        if app_id == APP_ID and version == SCHEMA_VERSION and tables == expected | {"payments","receipt_settings","bank_receipts","receipt_admin_notices","retail_redelivery","retail_change_options"} | {"retail_support_settings"} | {"retail_lifecycle_notices"} | {"retail_service_status"}:
            conn.commit()
            return
        if app_id == APP_ID and version == 10 and tables == expected | {"payments","receipt_settings","bank_receipts","receipt_admin_notices","retail_redelivery","retail_change_options","retail_support_settings","retail_lifecycle_notices"}:
            _upgrade_v10(conn)
            conn.commit()
            return
        if app_id == APP_ID and version == 9 and tables == expected | {"payments","receipt_settings","bank_receipts","receipt_admin_notices","retail_redelivery","retail_change_options"} | {"retail_support_settings"}:
            _upgrade_v9(conn)
            _upgrade_v10(conn)
            conn.commit()
            return
        if app_id == APP_ID and version == 8 and tables == expected | {"payments","receipt_settings","bank_receipts","receipt_admin_notices","retail_redelivery","retail_change_options"}:
            _upgrade_v8(conn)
            _upgrade_v9(conn)
            _upgrade_v10(conn)
            conn.commit()
            return
        if app_id == APP_ID and version == 1 and tables == expected:
            _upgrade_v1(conn)
            _upgrade_v2(conn)
            _upgrade_v3(conn)
            _upgrade_v4(conn)
            _upgrade_v5(conn)
            _upgrade_v6(conn)
            _upgrade_v7(conn)
            _upgrade_v8(conn)
            _upgrade_v9(conn)
            _upgrade_v10(conn)
            conn.commit()
            return
        if app_id == APP_ID and version == 2 and tables == expected | {"payments"}:
            _upgrade_v2(conn)
            _upgrade_v3(conn)
            _upgrade_v4(conn)
            _upgrade_v5(conn)
            _upgrade_v6(conn)
            _upgrade_v7(conn)
            _upgrade_v8(conn)
            _upgrade_v9(conn)
            _upgrade_v10(conn)
            conn.commit()
            return
        if app_id == APP_ID and version == 3 and tables == expected | {"payments","receipt_settings","bank_receipts"}:
            _upgrade_v3(conn)
            _upgrade_v4(conn)
            _upgrade_v5(conn)
            _upgrade_v6(conn)
            _upgrade_v7(conn)
            _upgrade_v8(conn)
            _upgrade_v9(conn)
            _upgrade_v10(conn)
            conn.commit()
            return
        if app_id == APP_ID and version == 4 and tables == expected | {"payments","receipt_settings","bank_receipts"}:
            _upgrade_v4(conn)
            _upgrade_v5(conn)
            _upgrade_v6(conn)
            _upgrade_v7(conn)
            _upgrade_v8(conn)
            _upgrade_v9(conn)
            _upgrade_v10(conn)
            conn.commit()
            return
        if app_id == APP_ID and version == 5 and tables == expected | {"payments","receipt_settings","bank_receipts","receipt_admin_notices"}:
            _upgrade_v5(conn)
            _upgrade_v6(conn)
            _upgrade_v7(conn)
            _upgrade_v8(conn)
            _upgrade_v9(conn)
            _upgrade_v10(conn)
            conn.commit()
            return
        if app_id == APP_ID and version == 6 and tables == expected | {"payments","receipt_settings","bank_receipts","receipt_admin_notices","retail_redelivery"}:
            _upgrade_v6(conn)
            _upgrade_v7(conn)
            _upgrade_v8(conn)
            _upgrade_v9(conn)
            _upgrade_v10(conn)
            conn.commit()
            return
        if app_id == APP_ID and version == 7 and tables == expected | {"payments","receipt_settings","bank_receipts","receipt_admin_notices","retail_redelivery","retail_change_options"}:
            _upgrade_v7(conn)
            _upgrade_v8(conn)
            _upgrade_v9(conn)
            _upgrade_v10(conn)
            conn.commit()
            return
        if app_id != 0 or version != 0 or tables:
            raise RuntimeError("not an empty or supported Retail database")
        conn.execute("""CREATE TABLE customers (
            id INTEGER PRIMARY KEY,
            telegram_user_id INTEGER NOT NULL UNIQUE CHECK(telegram_user_id>0),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("""CREATE TABLE products (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            service_type TEXT NOT NULL CHECK(service_type IN ('ssh','v2ray','v2ray_vol')),
            duration_days INTEGER NOT NULL,
            quota_bytes INTEGER,
            users_limit INTEGER,
            price_stars INTEGER NOT NULL CHECK(price_stars>0),
            active INTEGER NOT NULL CHECK(active IN (0,1)),
            replaces_id INTEGER UNIQUE REFERENCES products(id),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("""CREATE TABLE orders (
            id TEXT PRIMARY KEY NOT NULL,
            operation_id TEXT NOT NULL UNIQUE,
            customer_id INTEGER NOT NULL REFERENCES customers(id),
            product_id INTEGER NOT NULL REFERENCES products(id),
            title TEXT NOT NULL,
            service_type TEXT NOT NULL,
            duration_days INTEGER NOT NULL,
            quota_bytes INTEGER,
            users_limit INTEGER,
            price_stars INTEGER NOT NULL,
            currency TEXT NOT NULL DEFAULT 'XTR' CHECK(currency='XTR'),
            state TEXT NOT NULL DEFAULT 'PENDING_PAYMENT'
                CHECK(state IN ('PENDING_PAYMENT','CANCELED')),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        conn.execute("CREATE INDEX orders_customer ON orders(customer_id, created_at)")
        conn.execute(f"PRAGMA application_id={APP_ID}")
        _upgrade_v1(conn)
        _upgrade_v2(conn)
        _upgrade_v3(conn)
        _upgrade_v4(conn)
        _upgrade_v5(conn)
        _upgrade_v6(conn)
        _upgrade_v7(conn)
        _upgrade_v8(conn)
        _upgrade_v9(conn)
        _upgrade_v10(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _check(conn):
    if (conn.execute("PRAGMA application_id").fetchone()[0] != APP_ID
            or conn.execute("PRAGMA user_version").fetchone()[0] not in (7, 8, 9, 10, SCHEMA_VERSION)
            or conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1):
        raise RuntimeError("Retail database is not initialized")


@contextmanager
def _write(conn):
    if conn.in_transaction:
        raise RuntimeError("Retail write requires an idle connection")
    _check(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _rows(conn, query, params=()):
    cur = conn.execute(query, params)
    names = [item[0] for item in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def publish_product(conn, *, title, service_type, duration_days, price_stars=None,
                    price_toman=None, quota_bytes=None, users_limit=None, replaces_id=None):
    """Trusted admin use only. Price is explicit; no Legacy price import."""
    if (type(title) is not str or not title.strip() or len(title) > 80
            or any(ord(c) < 32 or ord(c) == 127 for c in title)):
        raise ValueError("invalid title")
    if price_stars is not None:
        core._integer(price_stars, "price_stars")
    if price_toman is not None:
        core._integer(price_toman, "price_toman")
    if price_stars is None and price_toman is None:
        raise ValueError("explicit price required")
    # Keep the existing NOT NULL Stars column compatible; a placeholder
    # is never eligible for Stars checkout when stars_configured=0.
    stars_configured = int(price_stars is not None)
    price_stars = price_stars if stars_configured else 1
    # Reuse the existing contract instead of duplicating product validation.
    core.OperationRequest(operation_id=str(uuid.uuid4()), order_id=str(uuid.uuid4()),
        customer_id=1, product_version_id=1, service_type=service_type, action="create",
        duration_days=duration_days, quota_bytes=quota_bytes, users_limit=users_limit)
    with _write(conn):
        if replaces_id is not None:
            core._integer(replaces_id, "replaces_id")
            if conn.execute("UPDATE products SET active=0 WHERE id=? AND active=1",
                            (replaces_id,)).rowcount != 1:
                raise ValueError("active version not found")
        cur = conn.execute("""INSERT INTO products
            (title,service_type,duration_days,quota_bytes,users_limit,price_stars,active,replaces_id,price_toman,stars_configured)
            VALUES (?,?,?,?,?,?,1,?,?,?)""",
            (title.strip(),service_type,duration_days,quota_bytes,users_limit,price_stars,replaces_id,price_toman,stars_configured))
        return cur.lastrowid


def retire_product(conn, product_id):
    core._integer(product_id, "product_id")
    with _write(conn):
        return conn.execute("UPDATE products SET active=0 WHERE id=? AND active=1",
                            (product_id,)).rowcount == 1


def catalog(conn):
    _check(conn)
    return _rows(conn, """SELECT id,title,service_type,duration_days,quota_bytes,
                          users_limit,price_stars,price_toman,stars_configured FROM products WHERE active=1 ORDER BY id""")


def register_customer(conn, *, telegram_user_id):
    """Remember a private Retail bot visitor without creating an order."""
    core._integer(telegram_user_id, "telegram_user_id")
    with _write(conn):
        conn.execute("INSERT INTO customers(telegram_user_id) VALUES (?) ON CONFLICT DO NOTHING",
                     (telegram_user_id,))


def announcement_recipients(conn):
    _check(conn)
    return tuple(row[0] for row in conn.execute(
        "SELECT telegram_user_id FROM customers ORDER BY id"))


def create_order(conn, *, telegram_user_id, product_id, order_id, checkout_mode='PREVIEW',
                 payment_method='STARS'):
    """Use a server-issued UUID. A retry returns the original snapshot."""
    core._integer(telegram_user_id, "telegram_user_id")
    core._integer(product_id, "product_id")
    core._uuid(order_id, "order_id")
    if type(checkout_mode) is not str or checkout_mode not in ("PREVIEW", "LIVE"):
        raise ValueError("invalid checkout mode")
    if payment_method not in ("STARS", "RECEIPT"):
        raise ValueError("invalid payment method")
    # LIVE is for trusted checkout handlers only.
    with _write(conn):
        existing = _rows(conn, """SELECT o.*,c.telegram_user_id FROM orders o
            JOIN customers c ON c.id=o.customer_id WHERE o.id=?""", (order_id,))
        if existing:
            row = existing[0]
            if (row["action"] != "create" or row["telegram_user_id"] != telegram_user_id or row["product_id"] != product_id
                    or row["checkout_mode"] != checkout_mode or row["payment_method"] != payment_method):
                raise core.OperationConflict("order identity conflict")
            return row
        product = _rows(conn, "SELECT * FROM products WHERE id=? AND active=1", (product_id,))
        if not product:
            raise ValueError("product unavailable")
        p = product[0]
        if payment_method == "RECEIPT" and p["price_toman"] is None:
            raise ValueError("receipt price unavailable")
        if payment_method == "STARS" and not p["stars_configured"]:
            raise ValueError("Stars price unavailable")
        conn.execute("INSERT INTO customers(telegram_user_id) VALUES (?) ON CONFLICT DO NOTHING",
                     (telegram_user_id,))
        customer_id = conn.execute("SELECT id FROM customers WHERE telegram_user_id=?",
                                   (telegram_user_id,)).fetchone()[0]
        operation_id = str(uuid.uuid4())
        conn.execute("""INSERT INTO orders
            (id,operation_id,customer_id,product_id,title,service_type,duration_days,
             quota_bytes,users_limit,price_stars,checkout_mode,price_toman,payment_method)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (order_id,operation_id,customer_id,product_id,p["title"],p["service_type"],
             p["duration_days"],p["quota_bytes"],p["users_limit"],p["price_stars"],checkout_mode,p["price_toman"],payment_method))
        return _rows(conn, """SELECT o.*,c.telegram_user_id FROM orders o
            JOIN customers c ON c.id=o.customer_id WHERE o.id=?""", (order_id,))[0]


def customer_orders(conn, telegram_user_id):
    _check(conn)
    core._integer(telegram_user_id, "telegram_user_id")
    return _rows(conn, """SELECT o.* FROM orders o JOIN customers c ON c.id=o.customer_id
        WHERE c.telegram_user_id=? ORDER BY o.created_at DESC,o.id DESC LIMIT 50""",
        (telegram_user_id,))


def cancel_order(conn, telegram_user_id, order_id):
    core._integer(telegram_user_id, "telegram_user_id")
    core._uuid(order_id, "order_id")
    with _write(conn):
        return conn.execute("""UPDATE orders SET state='CANCELED'
            WHERE id=? AND state='PENDING_PAYMENT' AND payment_state='UNPAID'
            AND checkout_id IS NULL
            AND NOT EXISTS (SELECT 1 FROM bank_receipts r WHERE r.order_id=orders.id AND r.state IN ('PENDING','APPROVED'))
            AND customer_id IN
            (SELECT id FROM customers WHERE telegram_user_id=?)""",
            (order_id,telegram_user_id)).rowcount == 1
