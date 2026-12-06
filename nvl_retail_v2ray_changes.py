"""Core-only V2Ray renewal/top-up worker using the existing fenced adapter.

A change never creates an account or owns a new service_ref. The original
creation journal and owner mapping remain the authoritative service identity.
No public checkout or automatic retry of remote writes is enabled here.
"""
import json
import logging
import time

import nvl_retail_changes as changes
import nvl_retail_core_contract as core
import nvl_retail_fulfillment as creation
import nvl_retail_fenced_adapter as fenced
import nvl_retail_master_adapter as master
import nvl_retail_store as store

log=logging.getLogger(__name__)
_ELIGIBLE="""o.action IN ('renew','add_volume') AND o.service_type IN ('v2ray','v2ray_vol')
    AND o.checkout_mode='LIVE' AND o.payment_method='RECEIPT'
    AND o.payment_state='PAID' AND o.state='PENDING_PAYMENT'
    AND o.service_ref IS NULL AND o.price_toman>0
    AND EXISTS (SELECT 1 FROM bank_receipts b WHERE b.order_id=o.id
                AND b.state='APPROVED' AND b.reviewer_id>0)"""


def load(conn,order_id):
    store._check(conn)
    rows=store._rows(conn,"""SELECT o.*,c.telegram_user_id FROM orders o
        JOIN customers c ON c.id=o.customer_id WHERE o.id=? AND """+_ELIGIBLE,(order_id,))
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
        if row["service_type"]!="v2ray" or row["duration_days"]!=option[2] or row["quota_bytes"] is not None:
            return None
    elif (row["service_type"]!="v2ray_vol" or row["duration_days"]!=0
          or row["quota_bytes"]!=option[2]*1024**3):
        return None
    return row,source


def selected(conn,uid,phase):
    store._check(conn)
    core._integer(uid,"telegram_user_id")
    if phase not in ("WAITING","RUNNING","READY"):
        raise ValueError("invalid phase")
    return [r[0] for r in conn.execute("""SELECT o.id FROM orders o
        JOIN customers c ON c.id=o.customer_id WHERE """+_ELIGIBLE+
        " AND c.telegram_user_id=? AND o.fulfillment_state=? ORDER BY o.created_at,o.id LIMIT 5",(uid,phase))]


def claim(conn,order_id,uid):
    with store._write(conn):
        binding=load(conn,order_id)
        if not binding or binding[0]["telegram_user_id"]!=uid or binding[0]["fulfillment_state"]!="WAITING":
            return None
        if conn.execute("UPDATE orders SET fulfillment_state='RUNNING' WHERE id=? AND fulfillment_state='WAITING'",
                        (order_id,)).rowcount!=1:
            raise core.OperationConflict("change claim conflict")
        return binding


def transition(conn,order_id,uid,expected,target):
    if (expected,target) not in (("RUNNING","HOLD"),("RUNNING","READY"),("READY","DELIVERED")):
        raise ValueError("invalid change transition")
    with store._write(conn):
        binding=load(conn,order_id)
        if not binding or binding[0]["telegram_user_id"]!=uid:
            raise core.OperationConflict("change binding missing")
        return conn.execute("UPDATE orders SET fulfillment_state=? WHERE id=? AND fulfillment_state=?",
                            (target,order_id,expected)).rowcount==1


class Worker:
    def __init__(self, *, adapter_options, ready, clock=time.time):
        self.options=dict(adapter_options)
        self.ready=ready
        self.clock=clock
        if not callable(ready) or not callable(self.options.get("authorize")):
            raise TypeError("explicit Core readiness required")
        self.reader=master.MasterAdapter(**self.options,assert_fence=lambda *a:False)

    def _owner(self,db,source):
        original=creation._request(source)
        username,ref=creation._identity(original)
        if source["service_ref"]!=ref:
            return None
        journal=db.execute("""SELECT o.request_json,o.fingerprint,o.state,o.service_ref,
            e.state,e.backend_id,e.username,e.service_ref FROM retail_core_operations o
            JOIN retail_marzban_execution e ON e.operation_id=o.operation_id AND e.customer_id=o.customer_id
            WHERE o.operation_id=? AND o.customer_id=?""",(original.operation_id,original.customer_id)).fetchone()
        if journal is None or tuple(journal)!=(original.canonical_json(),original.fingerprint(),
                "SUCCEEDED",ref,"FINALIZED",self.reader.backend_id,username,ref):
            return None
        owner=master._owner(db,ref)
        if owner is None or owner[:6]!=(username,self.reader.backend_id,source["customer_id"],
                source["service_type"],source["operation_id"],"ACTIVE"):
            return None
        meta=self.reader.owned_service(db,source["customer_id"],ref)
        if meta is None:
            return None
        return username,ref,meta

    def _request(self,row,ref,meta):
        if row["action"]=="renew":
            expected=meta["expiry_epoch"]
            target=max(expected,int(self.clock()))+row["duration_days"]*86400
            kind="expiry_epoch"
        else:
            expected=meta["quota_bytes"]
            target=expected+row["quota_bytes"]
            kind="quota_bytes"
        return core.OperationRequest(operation_id=row["operation_id"],order_id=row["id"],
            customer_id=row["customer_id"],product_version_id=row["change_option_id"],
            service_type=row["service_type"],action=row["action"],service_ref=ref,
            value_kind=kind,expected_value=expected,target_value=target)

    def _completed(self,db,row,source):
        owned=self._owner(db,source)
        if owned is None:
            return False
        username,ref,meta=owned
        saved=db.execute("""SELECT o.request_json,o.fingerprint,o.state,o.service_ref,
            e.state,e.backend_id,e.username,e.service_ref FROM retail_core_operations o
            JOIN retail_marzban_execution e ON e.operation_id=o.operation_id AND e.customer_id=o.customer_id
            WHERE o.operation_id=? AND o.customer_id=?""",(row["operation_id"],row["customer_id"])).fetchone()
        if saved is None or tuple(saved[2:])!=("SUCCEEDED",ref,"FINALIZED",self.reader.backend_id,username,ref):
            return False
        try:
            req=core.OperationRequest(**json.loads(saved[0]))
        except (ValueError,TypeError):
            return False
        if req.fingerprint()!=saved[1] or req.canonical_json()!=saved[0]:
            return False
        if (req.operation_id,req.order_id,req.customer_id,req.product_version_id,req.service_type,req.action,req.service_ref)!=(
                row["operation_id"],row["id"],row["customer_id"],row["change_option_id"],
                row["service_type"],row["action"],ref):
            return False
        if req.action=="renew":
            return (req.value_kind=="expiry_epoch" and req.target_value==meta["expiry_epoch"]
                    and req.target_value-req.expected_value>=row["duration_days"]*86400)
        return (req.value_kind=="quota_bytes" and req.target_value==meta["quota_bytes"]
                and req.target_value-req.expected_value==row["quota_bytes"])

    async def process(self,r,m,order_id,uid,port):
        if self.ready() is not True or port.backend_id!=self.reader.backend_id:
            return "UNAVAILABLE"
        binding=claim(r,order_id,uid)
        if binding is None:
            return "NOT_CLAIMED"
        row,source=binding
        success=False
        try:
            owned=self._owner(m,source)
            if owned is None:
                raise core.OperationConflict("source ownership mismatch")
            username,ref,meta=owned
            req=self._request(row,ref,meta)
            original=self.options["authorize"]
            def authorize(conn,actual,backend,name,service_ref):
                current=load(r,order_id)
                return (actual==req and backend==self.reader.backend_id and name==username
                    and service_ref==ref and current is not None and current[0]["fulfillment_state"]=="RUNNING"
                    and current[0]["telegram_user_id"]==uid and current[1]==source
                    and all(current[0][key]==row[key] for key in ("operation_id","customer_id","action",
                        "change_option_id","duration_days","quota_bytes","price_toman","source_order_id"))
                    and self.ready() is True and original(conn,actual,backend,name,service_ref) is True)
            adapter=fenced.prepare_new(m,req,username=username,service_ref=ref,
                adapter_options=dict(self.options,authorize=authorize))
            phase=await adapter.execute(m,req.operation_id,req.customer_id,port)
            if phase=="VERIFIED_PENDING_FINALIZE":
                record=await adapter.finalize(m,req.operation_id,req.customer_id,port)
                success=bool(record and record.state=="SUCCEEDED" and record.service_ref==ref)
        except Exception:
            log.warning("RETAIL_V2RAY_CHANGE_REQUIRES_REVIEW")
        # A committed Core success must remain recoverable if this separate
        # Retail transaction fails. Never convert that failure into HOLD.
        if success or self._completed(m,row,source):
            transition(r,order_id,uid,"RUNNING","READY")
            return "READY"
        transition(r,order_id,uid,"RUNNING","HOLD")
        return "HOLD"

    def recover_completed(self,r,m,order_id,uid):
        binding=load(r,order_id)
        if not binding or binding[0]["telegram_user_id"]!=uid or binding[0]["fulfillment_state"]!="RUNNING":
            return False
        if not self._completed(m,*binding):
            return False
        return transition(r,order_id,uid,"RUNNING","READY")

    async def deliver(self,r,m,order_id,uid,send_private):
        binding=load(r,order_id)
        if (self.ready() is not True or not binding or binding[0]["telegram_user_id"]!=uid
                or binding[0]["fulfillment_state"]!="READY" or not self._completed(m,*binding)):
            return False
        row,_=binding
        message=("اشتراک شما تمدید شد." if row["action"]=="renew" else "حجم اشتراک شما افزایش یافت.")
        try:
            if await send_private(uid,message) is not True:
                return False
        except Exception:
            return False
        return transition(r,order_id,uid,"READY","DELIVERED")
