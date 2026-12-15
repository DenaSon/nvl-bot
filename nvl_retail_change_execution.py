"""Shared paid service-change admission and order transitions.

No backend mutation, no credentials. Each worker explicitly selects its
supported service types; purchase fulfillment stays separate.
"""
import nvl_retail_changes as changes
import nvl_retail_core_contract as core
import nvl_retail_store as store

_ELIGIBLE="""o.action IN ('renew','add_volume')
    AND o.checkout_mode='LIVE' AND o.payment_method='RECEIPT'
    AND o.payment_state='PAID' AND o.state='PENDING_PAYMENT'
    AND o.service_ref IS NULL AND o.price_toman>0
    AND EXISTS (SELECT 1 FROM bank_receipts b WHERE b.order_id=o.id
                AND b.state='APPROVED' AND b.reviewer_id>0)"""


_V2RAY=("v2ray","v2ray_vol")
_SSH=("ssh",)


def _type_filter(types):
    if types not in (_V2RAY,_SSH):
        raise ValueError("invalid change service types")
    return " AND o.service_type IN ("+",".join("?" for _ in types)+")"


def load(conn,order_id,types=_V2RAY):
    store._check(conn)
    rows=store._rows(conn,"""SELECT o.*,c.telegram_user_id FROM orders o
        JOIN customers c ON c.id=o.customer_id WHERE o.id=? AND """+_ELIGIBLE+
        _type_filter(types),(order_id,*types))
    if not rows:
        return None
    row=rows[0]
    source=changes._source(conn,row["telegram_user_id"],row["source_order_id"])
    if (source is None or source["customer_id"]!=row["customer_id"]
            or source["service_type"]!=row["service_type"]
            or source["product_id"]!=row["product_id"]):
        return None
    option=conn.execute("""SELECT service_type,action,quantity,price_toman
        FROM retail_change_options WHERE id=?""",(row["change_option_id"],)).fetchone()
    if not option or tuple(option[:2])!=(row["service_type"],row["action"]) or option[3]!=row["price_toman"]:
        return None
    if row["action"]=="renew":
        if (row["service_type"] not in ("v2ray","ssh") or row["duration_days"]!=option[2]
                or row["quota_bytes"] is not None or row["users_limit"]!=source["users_limit"]):
            return None
    elif (row["service_type"]!="v2ray_vol" or row["duration_days"]!=0
          or row["quota_bytes"]!=option[2]*1024**3):
        return None
    return row,source


def selected(conn,uid,phase,types=_V2RAY):
    store._check(conn)
    if uid is not None:
        core._integer(uid,"telegram_user_id")
    if phase not in ("WAITING","RUNNING","READY"):
        raise ValueError("invalid phase")
    return [r[0] for r in conn.execute("""SELECT o.id FROM orders o
        JOIN customers c ON c.id=o.customer_id WHERE """+_ELIGIBLE+
        _type_filter(types)+(" AND c.telegram_user_id=?" if uid is not None else "")+
        " AND o.fulfillment_state=? ORDER BY o.created_at,o.id LIMIT 5",
        (*types,*(() if uid is None else (uid,)),phase))]


def claim(conn,order_id,uid,types=_V2RAY):
    with store._write(conn):
        binding=load(conn,order_id,types)
        if (not binding or binding[0]["telegram_user_id"]!=uid or binding[0]["fulfillment_state"]!="WAITING"
                or store.status_blocked(conn,binding[0]["source_order_id"])):
            return None
        if conn.execute("UPDATE orders SET fulfillment_state='RUNNING' WHERE id=? AND fulfillment_state='WAITING'",
                        (order_id,)).rowcount!=1:
            raise core.OperationConflict("change claim conflict")
        return binding


def transition(conn,order_id,uid,expected,target,types=_V2RAY):
    if (expected,target) not in (("RUNNING","HOLD"),("RUNNING","READY"),("READY","DELIVERED")):
        raise ValueError("invalid change transition")
    with store._write(conn):
        binding=load(conn,order_id,types)
        if not binding or binding[0]["telegram_user_id"]!=uid:
            raise core.OperationConflict("change binding missing")
        return conn.execute("UPDATE orders SET fulfillment_state=? WHERE id=? AND fulfillment_state=?",
                            (target,order_id,expected)).rowcount==1

