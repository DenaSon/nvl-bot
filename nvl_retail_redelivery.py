"""Durable, owner-scoped requests to resend existing connection information.

Retail never stores a password, subscription URL, or user-supplied service
reference. Only the trusted Core runtime resolves and sends the information.
"""
import time
import uuid

import nvl_retail_core_contract as core
import nvl_retail_store as store

_ELIGIBLE = """o.action='create' AND o.checkout_mode='LIVE' AND o.payment_method='RECEIPT'
    AND o.payment_state='PAID' AND o.state='PENDING_PAYMENT'
    AND o.fulfillment_state='DELIVERED' AND o.service_ref IS NOT NULL
    AND EXISTS (SELECT 1 FROM bank_receipts b WHERE b.order_id=o.id
                AND b.state='APPROVED' AND b.reviewer_id>0)"""
_COOLDOWN=60
_LEASE=120
_MAX_AGE=600


def request(conn, *, telegram_user_id, order_id, kind="DETAILS"):
    core._integer(telegram_user_id,"telegram_user_id")
    core._uuid(order_id,"order_id")
    if kind not in ("DETAILS", "QR", "LINK"):
        raise ValueError("invalid connection request")
    now=int(time.time())
    with store._write(conn):
        supported=store.connection_actions_supported(conn)
        if not supported and kind!="DETAILS":
            return "UNAVAILABLE"
        row=conn.execute("""SELECT 1 FROM orders o JOIN customers c ON c.id=o.customer_id
            WHERE o.id=? AND c.telegram_user_id=? AND """+_ELIGIBLE,
            (order_id,telegram_user_id)).fetchone()
        if row is None:
            return "UNAVAILABLE"
        old=conn.execute("SELECT state,requested_at,attempted_at FROM retail_redelivery WHERE order_id=?",
                         (order_id,)).fetchone()
        if old:
            state,created,attempted=old
            if state=="PENDING" and (created>now-_MAX_AGE or
                                    (attempted is not None and attempted>now-_LEASE)):
                return "PENDING"
            if created>now-_COOLDOWN:
                return "COOLDOWN"
        if supported:
            conn.execute("""INSERT INTO retail_redelivery(order_id,requested_at,state,request_kind)
                VALUES(?,?,'PENDING',?) ON CONFLICT(order_id) DO UPDATE SET
                requested_at=excluded.requested_at,state='PENDING',request_kind=excluded.request_kind,
                attempted_at=NULL,attempt_token=NULL""",(order_id,now,kind))
        else:
            conn.execute("""INSERT INTO retail_redelivery(order_id,requested_at,state)
                VALUES(?,?,'PENDING') ON CONFLICT(order_id) DO UPDATE SET
                requested_at=excluded.requested_at,state='PENDING',
                attempted_at=NULL,attempt_token=NULL""",(order_id,now))
        return "QUEUED"


def pending(conn, *, telegram_user_id=None):
    if telegram_user_id is not None:
        core._integer(telegram_user_id,"telegram_user_id")
    store._check(conn)
    now=int(time.time())
    kind_column="d.request_kind" if store.connection_actions_supported(conn) else "'DETAILS'"
    return store._rows(conn, """SELECT d.order_id,o.service_type,c.telegram_user_id,"""+kind_column+""" AS request_kind FROM retail_redelivery d
        JOIN orders o ON o.id=d.order_id JOIN customers c ON c.id=o.customer_id
        WHERE d.state='PENDING' AND d.requested_at>=?
        AND (d.attempted_at IS NULL OR d.attempted_at<=?) AND """+_ELIGIBLE+
        (" AND c.telegram_user_id=?" if telegram_user_id is not None else "")+
        " ORDER BY d.requested_at,d.order_id LIMIT 5",
        (now-_MAX_AGE,now-_LEASE,*(() if telegram_user_id is None else (telegram_user_id,))))


def claim(conn, *, telegram_user_id, order_id, kind="DETAILS"):
    core._integer(telegram_user_id,"telegram_user_id")
    core._uuid(order_id,"order_id")
    now=int(time.time())
    if kind not in ("DETAILS", "QR", "LINK"):
        raise ValueError("invalid connection request")
    token=uuid.uuid4().hex
    with store._write(conn):
        supported=store.connection_actions_supported(conn)
        if not supported and kind!="DETAILS":
            return None
        kind_guard=" AND request_kind=?" if supported else ""
        count=conn.execute("""UPDATE retail_redelivery SET attempted_at=?,attempt_token=?
            WHERE order_id=? AND state='PENDING' AND requested_at>=?
            AND (attempted_at IS NULL OR attempted_at<=?)
            AND EXISTS (SELECT 1 FROM orders o JOIN customers c ON c.id=o.customer_id
                WHERE o.id=retail_redelivery.order_id AND c.telegram_user_id=? AND """+
            _ELIGIBLE+")"+kind_guard,(now,token,order_id,now-_MAX_AGE,now-_LEASE,telegram_user_id,
            *((kind,) if supported else ()))).rowcount
        return token if count==1 else None


def finish(conn, *, order_id, token, sent):
    with store._write(conn):
        return conn.execute("""UPDATE retail_redelivery SET state=?,attempt_token=NULL
            WHERE order_id=? AND attempt_token=? AND state='PENDING'""",
            ("SENT" if sent is True else "FAILED",order_id,token)).rowcount==1
