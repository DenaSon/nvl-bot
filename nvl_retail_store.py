"""Independent SQLite catalog and orders for the NVL Retail MVP.

No Master DB writes, provisioning, payment acceptance or automatic migrations.
A published product is an immutable price/parameter version. The pending
order itself is the durable purchase intent; no extra queue is needed yet.
"""
from contextlib import contextmanager
import sqlite3
import uuid

import nvl_retail_core_contract as core

APP_ID = 0x4E564C52  # NVLR
SCHEMA_VERSION = 1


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
        if app_id == APP_ID and version == SCHEMA_VERSION and tables == expected:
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
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _check(conn):
    if (conn.execute("PRAGMA application_id").fetchone()[0] != APP_ID
            or conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION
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


def publish_product(conn, *, title, service_type, duration_days, price_stars,
                    quota_bytes=None, users_limit=None, replaces_id=None):
    """Trusted admin use only. Price is explicit; no Legacy price import."""
    if (type(title) is not str or not title.strip() or len(title) > 80
            or any(ord(c) < 32 or ord(c) == 127 for c in title)):
        raise ValueError("invalid title")
    core._integer(price_stars, "price_stars")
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
            (title,service_type,duration_days,quota_bytes,users_limit,price_stars,active,replaces_id)
            VALUES (?,?,?,?,?,?,1,?)""",
            (title.strip(),service_type,duration_days,quota_bytes,users_limit,price_stars,replaces_id))
        return cur.lastrowid


def retire_product(conn, product_id):
    core._integer(product_id, "product_id")
    with _write(conn):
        return conn.execute("UPDATE products SET active=0 WHERE id=? AND active=1",
                            (product_id,)).rowcount == 1


def catalog(conn):
    _check(conn)
    return _rows(conn, """SELECT id,title,service_type,duration_days,quota_bytes,
                          users_limit,price_stars FROM products WHERE active=1 ORDER BY id""")


def create_order(conn, *, telegram_user_id, product_id, order_id):
    """Use a server-issued UUID. A retry returns the original snapshot."""
    core._integer(telegram_user_id, "telegram_user_id")
    core._integer(product_id, "product_id")
    core._uuid(order_id, "order_id")
    with _write(conn):
        existing = _rows(conn, """SELECT o.*,c.telegram_user_id FROM orders o
            JOIN customers c ON c.id=o.customer_id WHERE o.id=?""", (order_id,))
        if existing:
            row = existing[0]
            if row["telegram_user_id"] != telegram_user_id or row["product_id"] != product_id:
                raise core.OperationConflict("order identity conflict")
            return row
        product = _rows(conn, "SELECT * FROM products WHERE id=? AND active=1", (product_id,))
        if not product:
            raise ValueError("product unavailable")
        p = product[0]
        conn.execute("INSERT INTO customers(telegram_user_id) VALUES (?) ON CONFLICT DO NOTHING",
                     (telegram_user_id,))
        customer_id = conn.execute("SELECT id FROM customers WHERE telegram_user_id=?",
                                   (telegram_user_id,)).fetchone()[0]
        operation_id = str(uuid.uuid4())
        conn.execute("""INSERT INTO orders
            (id,operation_id,customer_id,product_id,title,service_type,duration_days,
             quota_bytes,users_limit,price_stars)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (order_id,operation_id,customer_id,product_id,p["title"],p["service_type"],
             p["duration_days"],p["quota_bytes"],p["users_limit"],p["price_stars"]))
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
            WHERE id=? AND state='PENDING_PAYMENT' AND customer_id IN
            (SELECT id FROM customers WHERE telegram_user_id=?)""",
            (order_id,telegram_user_id)).rowcount == 1
