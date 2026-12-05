"""Retail payment ledger; trusted Telegram update integration only.

No Telegram handlers, provisioning, refund or live payments are enabled here.
An ambiguous or late receipt is retained for manual reconciliation, never
converted into a second purchase. Preview orders are permanently ineligible.
"""
import nvl_retail_core_contract as core
import nvl_retail_store as store


def _text(value, name, maximum):
    if (type(value) is not str or not value or len(value) > maximum
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError(f"invalid {name}")


def _order(conn, payload):
    return conn.execute("""SELECT o.id,o.price_stars,o.currency,o.state,
        o.checkout_mode,o.payment_state,o.invoice_issued,o.checkout_id,
        c.telegram_user_id,p.active,o.title,o.payment_method,p.stars_configured
        FROM orders o JOIN customers c ON c.id=o.customer_id
        JOIN products p ON p.id=o.product_id WHERE o.id=?""",
        (payload,)).fetchone()


def issue_invoice(conn, *, telegram_user_id, order_id, ready=False):
    """Return a fixed invoice quote; caller must independently verify readiness."""
    core._integer(telegram_user_id, "telegram_user_id")
    core._uuid(order_id, "order_id")
    if ready is not True:
        raise ValueError("checkout unavailable")
    with store._write(conn):
        row = _order(conn, order_id)
        if (row is None or row[8] != telegram_user_id or row[3:6] !=
                ("PENDING_PAYMENT","LIVE","UNPAID") or row[7] is not None
                or row[9] != 1 or row[11] != 'STARS' or row[12] != 1):
            raise ValueError("order not available for checkout")
        conn.execute("UPDATE orders SET invoice_issued=1 WHERE id=?", (order_id,))
        return {"payload":order_id, "amount":row[1], "currency":row[2], "title":row[10]}


def approve_checkout(conn, *, telegram_user_id, payload, amount, currency,
                     checkout_id, ready=False):
    """Persist approval before answering Telegram; only one checkout per order."""
    core._integer(telegram_user_id, "telegram_user_id")
    core._integer(amount, "amount")
    _text(payload, "payload", 128)
    _text(checkout_id, "checkout_id", 256)
    if ready is not True or currency != "XTR":
        return False
    with store._write(conn):
        row = _order(conn, payload)
        if (row is None or row[8] != telegram_user_id or row[1:3] != (amount,currency)
                or row[3:6] != ("PENDING_PAYMENT","LIVE","UNPAID")
                or row[6] != 1 or row[9] != 1 or row[11] != 'STARS' or row[12] != 1):
            return False
        if row[7] is not None:
            return row[7] == checkout_id
        if conn.execute("SELECT 1 FROM orders WHERE checkout_id=?", (checkout_id,)).fetchone():
            return False
        return conn.execute("UPDATE orders SET checkout_id=? WHERE id=? AND checkout_id IS NULL",
                            (checkout_id,payload)).rowcount == 1


def record_receipt(conn, *, telegram_user_id, payload, amount, currency, charge_id):
    """Record a trusted successful_payment update, even after shutdown or cancellation.

    The caller must receive it from the real Retail bot, not customer input.
    Invalid bindings and extra charges go to HOLD for operator review. No
    backend mutation is performed. Return a disposition, never a service.
    """
    core._integer(telegram_user_id, "telegram_user_id")
    core._integer(amount, "amount")
    _text(payload, "payload", 128)
    _text(currency, "currency", 8)
    _text(charge_id, "charge_id", 256)
    with store._write(conn):
        existing = conn.execute("""SELECT invoice_payload,telegram_user_id,amount,currency,
            disposition,reason FROM payments WHERE charge_id=?""", (charge_id,)).fetchone()
        if existing is not None:
            if existing[:4] != (payload,telegram_user_id,amount,currency):
                raise core.OperationConflict("conflicting payment receipt")
            return existing[4],existing[5]
        row = _order(conn, payload)
        order_id = row[0] if row is not None else None
        reason = "MATCHED"
        if row is None:
            reason = "UNKNOWN_ORDER"
        elif row[8] != telegram_user_id or row[1:3] != (amount,currency) or currency != "XTR":
            reason = "BINDING_MISMATCH"
        elif row[4] != "LIVE" or row[6] != 1 or row[7] is None or row[11] != "STARS" or row[12] != 1:
            reason = "NO_APPROVED_CHECKOUT"
        elif row[3] != "PENDING_PAYMENT":
            reason = "ORDER_NOT_PENDING"
        elif row[5] != "UNPAID":
            reason = "EXTRA_CHARGE"
        disposition = "ACCEPTED" if reason == "MATCHED" else "HOLD"
        conn.execute("""INSERT INTO payments
            (charge_id,order_id,invoice_payload,telegram_user_id,amount,currency,disposition,reason)
            VALUES (?,?,?,?,?,?,?,?)""",
            (charge_id,order_id,payload,telegram_user_id,amount,currency,disposition,reason))
        if disposition == "ACCEPTED":
            if conn.execute("""UPDATE orders SET payment_state='PAID'
                WHERE id=? AND payment_state='UNPAID'""", (order_id,)).rowcount != 1:
                raise core.OperationConflict("payment state conflict")
        return disposition,reason
