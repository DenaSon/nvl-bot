"""Receipt-based Retail payments. All writes are confined to Retail DB.

Approval records a manually verified bank payment; it never creates a
service directly. The provisioning worker must claim the paid order later.
"""
import hashlib
import re
import sqlite3

import nvl_retail_core_contract as core
import nvl_retail_store as store


def set_card(conn, *, card_number, card_holder):
    if (type(card_number) is not str or re.fullmatch(r"[0-9]{16}", card_number) is None
            or type(card_holder) is not str or not card_holder.strip()
            or len(card_holder) > 80 or any(ord(c) < 32 for c in card_holder)):
        raise ValueError("invalid card details")
    with store._write(conn):
        conn.execute("""INSERT INTO receipt_settings(id,card_number,card_holder)
            VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET
            card_number=excluded.card_number,card_holder=excluded.card_holder""",
            (card_number,card_holder.strip()))


def card(conn):
    store._check(conn)
    row = conn.execute("SELECT card_number,card_holder FROM receipt_settings WHERE id=1").fetchone()
    return tuple(row) if row else None


def order(conn, *, telegram_user_id, order_id):
    store._check(conn)
    core._integer(telegram_user_id, "telegram_user_id")
    core._uuid(order_id, "order_id")
    rows = store._rows(conn, """SELECT o.*,
        (SELECT state FROM bank_receipts r WHERE r.order_id=o.id ORDER BY r.id DESC LIMIT 1) AS receipt_state,
        (SELECT reason FROM bank_receipts r WHERE r.order_id=o.id ORDER BY r.id DESC LIMIT 1) AS receipt_reason
        FROM orders o JOIN customers c ON c.id=o.customer_id
        WHERE o.id=? AND c.telegram_user_id=? AND o.payment_method='RECEIPT'""",
        (order_id,telegram_user_id))
    return rows[0] if rows else None


def submit(conn, *, telegram_user_id, order_id, file_unique_id, photo):
    if (type(photo) is not bytes or not 1 <= len(photo) <= 2097152
            or not photo.startswith(b"\xff\xd8") or not photo.endswith(b"\xff\xd9")
            or type(file_unique_id) is not str or not 1 <= len(file_unique_id) <= 256):
        raise ValueError("invalid receipt photo")
    digest = hashlib.sha256(photo).hexdigest()
    with store._write(conn):
        o = order(conn,telegram_user_id=telegram_user_id,order_id=order_id)
        if (not o or o["checkout_mode"] != "LIVE" or o["state"] != "PENDING_PAYMENT"
                or o["payment_state"] != "UNPAID" or not o["price_toman"]):
            raise ValueError("order not eligible")
        existing = conn.execute("""SELECT id,order_id,state FROM bank_receipts
            WHERE file_unique_id=? OR sha256=?""",(file_unique_id,digest)).fetchall()
        if existing:
            if len(existing)==1 and existing[0][1]==order_id and existing[0][2]=="PENDING":
                return existing[0][0]
            raise ValueError("receipt already submitted")
        try:
            return conn.execute("""INSERT INTO bank_receipts(order_id,file_unique_id,sha256,photo)
                VALUES(?,?,?,?)""",(order_id,file_unique_id,digest,photo)).lastrowid
        except sqlite3.IntegrityError:
            raise ValueError("order already has a receipt") from None


def pending(conn):
    store._check(conn)
    return store._rows(conn, """SELECT r.id,o.title,o.price_toman,c.telegram_user_id
        FROM bank_receipts r JOIN orders o ON o.id=r.order_id
        JOIN customers c ON c.id=o.customer_id WHERE r.state='PENDING'
        ORDER BY r.id LIMIT 30""")


def detail(conn, *, receipt_id):
    store._check(conn)
    core._integer(receipt_id,"receipt_id")
    rows = store._rows(conn, """SELECT r.id,r.photo,r.state,o.title,o.price_toman,c.telegram_user_id
        FROM bank_receipts r JOIN orders o ON o.id=r.order_id
        JOIN customers c ON c.id=o.customer_id WHERE r.id=?""",(receipt_id,))
    return rows[0] if rows else None


def review(conn, *, receipt_id, reviewer_id, approve, reason=None):
    """Trusted superadmin adapter must reauthorize before calling this method."""
    core._integer(receipt_id,"receipt_id")
    core._integer(reviewer_id,"reviewer_id")
    if type(approve) is not bool:
        raise ValueError("invalid decision")
    if not approve and (type(reason) is not str or not reason.strip() or len(reason)>200):
        raise ValueError("rejection reason required")
    with store._write(conn):
        row = conn.execute("""SELECT r.state,r.order_id,o.state,o.payment_state,o.checkout_mode,
            o.payment_method,o.price_toman FROM bank_receipts r JOIN orders o ON o.id=r.order_id
            WHERE r.id=?""",(receipt_id,)).fetchone()
        if not row or row[0]!="PENDING" or row[2:6]!=("PENDING_PAYMENT","UNPAID","LIVE","RECEIPT") or not row[6]:
            return False
        state = "APPROVED" if approve else "REJECTED"
        conn.execute("""UPDATE bank_receipts SET state=?,reviewer_id=?,reason=?,reviewed_at=CURRENT_TIMESTAMP
            WHERE id=? AND state='PENDING'""",(state,reviewer_id,None if approve else reason,receipt_id))
        if approve:
            changed=conn.execute("""UPDATE orders SET payment_state='PAID'
                WHERE id=? AND payment_state='UNPAID' AND payment_method='RECEIPT'""",(row[1],)).rowcount
            if changed!=1:
                raise core.OperationConflict("receipt state conflict")
        return True
