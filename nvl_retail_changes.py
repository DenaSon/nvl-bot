"""Immutable renewal and quota top-up orders for existing Retail services.

Prices are explicitly configured, independent of new-account prices. A change
order has no service_ref of its own: its source order owns the account. The
existing create worker is never allowed to process these orders. The trusted
change worker and public checkout are deliberately not enabled here.
"""
import uuid

import nvl_retail_core_contract as core
import nvl_retail_store as store

_MAX_DAYS=3650
_MAX_GIB=100*1024
_TYPES={("ssh","renew"),("v2ray","renew"),("v2ray_vol","add_volume")}


def publish_option(conn, *, service_type, action, quantity, price_toman):
    if (service_type,action) not in _TYPES:
        raise ValueError("unsupported service change")
    core._integer(quantity,"quantity")
    core._integer(price_toman,"price_toman")
    if quantity>(_MAX_DAYS if action=="renew" else _MAX_GIB):
        raise ValueError("quantity exceeds allowed limit")
    with store._write(conn):
        return conn.execute("""INSERT INTO retail_change_options
            (service_type,action,quantity,price_toman) VALUES(?,?,?,?)""",
            (service_type,action,quantity,price_toman)).lastrowid


def retire_option(conn, *, option_id):
    core._integer(option_id,"option_id")
    with store._write(conn):
        return conn.execute("UPDATE retail_change_options SET active=0 WHERE id=? AND active=1",
                            (option_id,)).rowcount==1


def options(conn, *, service_type):
    store._check(conn)
    if service_type not in ("ssh","v2ray","v2ray_vol"):
        raise ValueError("unsupported service")
    return store._rows(conn,"""SELECT id,service_type,action,quantity,price_toman
        FROM retail_change_options WHERE service_type=? AND active=1 ORDER BY quantity,id""",(service_type,))


def _source(conn, uid, source_id):
    rows=store._rows(conn,"""SELECT o.* FROM orders o JOIN customers c ON c.id=o.customer_id
        WHERE o.id=? AND c.telegram_user_id=? AND o.action='create'
        AND o.checkout_mode='LIVE' AND o.payment_method='RECEIPT'
        AND o.payment_state='PAID' AND o.state='PENDING_PAYMENT'
        AND o.fulfillment_state='DELIVERED'
        AND o.service_ref='retail:'||o.operation_id
        AND EXISTS(SELECT 1 FROM bank_receipts b WHERE b.order_id=o.id
                   AND b.state='APPROVED' AND b.reviewer_id>0)""",(source_id,uid))
    return rows[0] if rows else None


def create_change_order(conn, *, telegram_user_id, source_order_id, option_id,
                        order_id, checkout_mode="PREVIEW", live_ready=False):
    """Trusted caller supplies the order identity; never accept a service ref
    or a price from a public callback. LIVE requires an explicitly ready worker.
    This module has no public handler enabling that path.
    """
    core._integer(telegram_user_id,"telegram_user_id")
    core._integer(option_id,"option_id")
    core._uuid(source_order_id,"source_order_id")
    core._uuid(order_id,"order_id")
    if checkout_mode not in ("PREVIEW","LIVE") or (checkout_mode=="LIVE" and live_ready is not True):
        raise ValueError("change checkout unavailable")
    with store._write(conn):
        existing=store._rows(conn,"""SELECT o.*,c.telegram_user_id FROM orders o
            JOIN customers c ON c.id=o.customer_id WHERE o.id=?""",(order_id,))
        if existing:
            row=existing[0]
            if (row["action"] not in ("renew","add_volume")
                    or row["telegram_user_id"]!=telegram_user_id
                    or row["source_order_id"]!=source_order_id
                    or row["change_option_id"]!=option_id
                    or row["checkout_mode"]!=checkout_mode
                    or row["payment_method"]!="RECEIPT"):
                raise core.OperationConflict("change order identity conflict")
            return row
        source=_source(conn,telegram_user_id,source_order_id)
        if source is None or store.status_blocked(conn,source_order_id):
            raise ValueError("owned delivered service unavailable")
        found=store._rows(conn,"SELECT * FROM retail_change_options WHERE id=? AND active=1",(option_id,))
        if not found or found[0]["service_type"]!=source["service_type"]:
            raise ValueError("change option unavailable")
        option=found[0]
        if (option["service_type"],option["action"]) not in _TYPES:
            raise ValueError("unsupported change")
        if conn.execute("""SELECT 1 FROM orders WHERE source_order_id=?
            AND checkout_mode=? AND state='PENDING_PAYMENT' AND fulfillment_state<>'DELIVERED'""",
            (source_order_id,checkout_mode)).fetchone():
            raise core.OperationConflict("another change order is pending")
        renew=option["action"]=="renew"
        title=("تمدید " if renew else "افزایش حجم ")+source["title"]
        conn.execute("""INSERT INTO orders
            (id,operation_id,customer_id,product_id,title,service_type,duration_days,
             quota_bytes,users_limit,price_stars,checkout_mode,price_toman,payment_method,
             action,source_order_id,change_option_id)
            VALUES(?,?,?,?,?,?,?,?,?,1,?,?,'RECEIPT',?,?,?)""",
            (order_id,str(uuid.uuid4()),source["customer_id"],source["product_id"],title,
             source["service_type"],option["quantity"] if renew else 0,
             None if renew else option["quantity"]*1024**3,
             source["users_limit"] if renew else None,checkout_mode,option["price_toman"],
             option["action"],source_order_id,option_id))
        return store._rows(conn,"""SELECT o.*,c.telegram_user_id FROM orders o
            JOIN customers c ON c.id=o.customer_id WHERE o.id=?""",(order_id,))[0]
