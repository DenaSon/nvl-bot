"""Trusted Core-side fulfillment of approved Retail receipt orders.

No daemon or live configuration is installed by this module. The worker
runs outside the public bot and reuses the fenced Marzban adapter. SSH
has a separate adapter; Stars is not admitted by either worker yet.
"""
import base64
import logging
import time
import uuid

import nvl_retail_core_contract as core
import nvl_retail_store as store
import nvl_retail_fenced_adapter as fenced
import nvl_retail_master_adapter as master
import nvl_retail_marzban_execution as execution

_ELIGIBLE = """o.action='create' AND o.checkout_mode='LIVE' AND o.payment_method='RECEIPT'
    AND o.payment_state='PAID' AND o.state='PENDING_PAYMENT'
    AND o.price_toman>0 AND EXISTS (SELECT 1 FROM bank_receipts r
        WHERE r.order_id=o.id AND r.state='APPROVED' AND r.reviewer_id>0)"""


log=logging.getLogger(__name__)

_V2RAY = ("v2ray","v2ray_vol")
_SSH = ("ssh",)


def _type_filter(service_types):
    if service_types not in (_V2RAY,_SSH):
        raise ValueError("unsupported fulfillment type")
    return " AND o.service_type IN ("+",".join("?" for _ in service_types)+")"


def _load(conn, order_id, service_types=_V2RAY):
    store._check(conn)
    rows=store._rows(conn, """SELECT o.*,c.telegram_user_id FROM orders o
        JOIN customers c ON c.id=o.customer_id WHERE o.id=? AND """+_ELIGIBLE+
        _type_filter(service_types),(order_id,*service_types))
    return rows[0] if rows else None


def _request(order):
    return core.OperationRequest(operation_id=order["operation_id"],
        order_id=order["id"],customer_id=order["customer_id"],
        product_version_id=order["product_id"],service_type=order["service_type"],
        action="create",duration_days=order["duration_days"],
        quota_bytes=order["quota_bytes"],users_limit=order["users_limit"])


def _identity(req):
    # Stable, reserved username; 29 ASCII characters within Marzban limit.
    encoded=base64.b32encode(uuid.UUID(req.operation_id).bytes).decode().rstrip("=").lower()
    return "rt_"+encoded, "retail:"+req.operation_id


def _stored_v2ray_identity(conn, req):
    """Resolve only the original owner binding; never regenerate a new name."""
    legacy, ref = _identity(req)
    owner = master._owner(conn, ref)
    if owner is None or owner[2:5] != (req.customer_id, req.service_type, req.operation_id):
        return None
    username = owner[0]
    if username != legacy and not fenced.readable_username(username,req.customer_id):
        return None
    return username, ref


def _stored_ssh_identity(conn, req):
    """Resolve the persisted reservation, including legacy UUID SSH names."""
    if req.service_type!="ssh":
        return None
    legacy,ref=_identity(req)
    row=conn.execute("""SELECT username,operation_id,customer_id
        FROM retail_ssh_ownership WHERE service_ref=?""",(ref,)).fetchone()
    if row is None or tuple(row[1:])!=(req.operation_id,req.customer_id):
        return None
    username=row[0]
    if username!=legacy and not fenced.readable_username(username,req.customer_id):
        return None
    return username,ref


def pending(conn, service_types=_V2RAY):
    store._check(conn)
    return [r[0] for r in conn.execute(
        "SELECT o.id FROM orders o WHERE "+_ELIGIBLE+_type_filter(service_types)+
        " AND o.fulfillment_state='WAITING' ORDER BY o.created_at,o.id LIMIT 20",service_types)]


def _claim(conn, order_id, service_types=_V2RAY):
    with store._write(conn):
        order=_load(conn,order_id,service_types)
        if not order or order["fulfillment_state"]!="WAITING":
            return None
        req=_request(order)
        changed=conn.execute("""UPDATE orders SET fulfillment_state='RUNNING'
            WHERE id=? AND fulfillment_state='WAITING'""",(order_id,)).rowcount
        if changed!=1:
            raise core.OperationConflict("fulfillment claim conflict")
        return req


def _finish(conn, req, state, service_ref=None):
    if state not in ("HOLD","READY") or (state=="READY")!=(service_ref is not None):
        raise ValueError("invalid fulfillment result")
    with store._write(conn):
        order=_load(conn,req.order_id,_SSH if req.service_type=="ssh" else _V2RAY)
        if (not order or _request(order)!=req
                or order["fulfillment_state"]!="RUNNING"):
            raise core.OperationConflict("fulfillment binding changed")
        conn.execute("""UPDATE orders SET fulfillment_state=?,service_ref=?
            WHERE id=? AND fulfillment_state='RUNNING'""",
            (state,service_ref,req.order_id))


class MarzbanFulfillment:
    def __init__(self, *, adapter_options, inbound_tags, ready, tag_provider=None):
        # The operator must supply real shared infrastructure admission policy.
        # Neither the paid flag alone nor a client-supplied value is sufficient.
        if not callable(ready) or not callable(adapter_options.get("authorize")):
            raise TypeError("explicit Core readiness and admission required")
        self.options=dict(adapter_options)
        self.tags=tuple(inbound_tags)
        self.tag_provider=tag_provider
        self.ready=ready
        self.reader=master.MasterAdapter(**self.options,assert_fence=lambda *a:False)

    def _authorize(self, retail_db, req):
        order=_load(retail_db,req.order_id)
        return bool(order and _request(order)==req and order["fulfillment_state"]=="RUNNING")

    async def process(self, retail_db, master_db, order_id, port):
        """One claim and one dispatch. Never replay a RUNNING/HOLD order."""
        core._uuid(order_id,"order_id")
        if port.backend_id!=self.reader.backend_id or self.ready() is not True:
            return "UNAVAILABLE"
        req=_claim(retail_db,order_id)
        if req is None:
            return "NOT_CLAIMED"
        _,ref=_identity(req)
        original=self.options["authorize"]
        def authorize(conn, actual, backend, name, service_ref):
            return (actual==req and service_ref==ref
                and self._authorize(retail_db,req)
                and original(conn,actual,backend,name,service_ref) is True)
        options=dict(self.options,authorize=authorize)
        try:
            tags=self.tag_provider(master_db) if self.tag_provider is not None else self.tags
            adapter=fenced.prepare_new(master_db,req,username=None,service_ref=ref,
                adapter_options=options,anchor_epoch=int(time.time()),inbound_tags=tags)
            phase=await adapter.execute(master_db,req.operation_id,req.customer_id,port)
            if phase=="VERIFIED_PENDING_FINALIZE":
                record=await adapter.finalize(master_db,req.operation_id,req.customer_id,port)
                if record and record.state=="SUCCEEDED" and record.service_ref==ref:
                    _finish(retail_db,req,"READY",ref)
                    return "READY"
        except Exception:
            # Never log raw backend responses, credentials or links.
            log.warning("RETAIL_V2RAY_CREATE_REQUIRES_REVIEW order=%s",order_id)
        record=core.get_operation(master_db,req.operation_id,req.customer_id)
        if record and record.state=="SUCCEEDED" and self._verified_link(master_db,req,ref) is not None:
            _finish(retail_db,req,"READY",ref)
            return "READY"
        log.warning("RETAIL_V2RAY_CREATE_HOLD order=%s reason=%s",order_id,
            record.reason_code if record and record.reason_code else "PREPARATION_FAILED")
        _finish(retail_db,req,"HOLD")
        return "HOLD"

    def recover_completed(self, retail_db, master_db, order_id):
        """Recover only a durably FINALIZED Core result; no backend writes."""
        order=_load(retail_db,order_id)
        if not order or order["fulfillment_state"]!="RUNNING":
            return False
        req=_request(order)
        _,ref=_identity(req)
        if self._verified_link(master_db,req,ref) is None:
            return False
        _finish(retail_db,req,"READY",ref)
        return True

    def _verified_link(self, master_db, req, ref):
        identity=_stored_v2ray_identity(master_db,req)
        if identity is None or ref!=identity[1]:
            return None
        username,expected_ref=identity
        row=master_db.execute("""SELECT o.request_json,o.fingerprint,o.state,o.service_ref,
            e.state,e.backend_id,e.username,e.service_ref,a.sub_url
            FROM retail_core_operations o JOIN retail_marzban_execution e
            ON e.operation_id=o.operation_id AND e.customer_id=o.customer_id
            JOIN ssh_accounts a ON a.username=e.username
            WHERE o.operation_id=? AND o.customer_id=?""",
            (req.operation_id,req.customer_id)).fetchone()
        if row is None or tuple(row[:8])!=(req.canonical_json(),req.fingerprint(),
                "SUCCEEDED",ref,"FINALIZED",self.reader.backend_id,username,ref):
            return None
        binding=master._owner(master_db,ref)
        if binding is None or binding[:6]!=(username,self.reader.backend_id,
                req.customer_id,req.service_type,req.operation_id,"ACTIVE"):
            return None
        owner=self.reader.owned_service(master_db,req.customer_id,ref)
        if not owner or owner["status"]!=master._ACTIVE or owner["service_type"]!=req.service_type:
            return None
        try:
            return self.reader._subscription({"subscription_url":row[8]})
        except (ValueError,TypeError):
            return None

    async def deliver(self, retail_db, master_db, order_id, send_private):
        """Deliver the existing verified subscription to its original owner.

        Failed Telegram sends leave READY; retry can duplicate a notification,
        never a purchase. No credentials are persisted in the Retail DB.
        """
        order=_load(retail_db,order_id)
        if not order or order["fulfillment_state"]!="READY" or self.ready() is not True:
            return False
        req=_request(order)
        link=self._verified_link(master_db,req,order["service_ref"])
        if link is None:
            return False
        # The transport is trusted and must use the dedicated Retail bot.
        try:
            sent=await send_private(order["telegram_user_id"],link)
        except Exception:
            return False
        if sent is not True:
            return False
        with store._write(retail_db):
            return retail_db.execute("""UPDATE orders SET fulfillment_state='DELIVERED'
                WHERE id=? AND fulfillment_state='READY' AND service_ref=?""",
                (order_id,order["service_ref"])).rowcount==1

    async def redeliver(self, retail_db, master_db, order_id, send_private):
        """Read existing verified ownership; never create or change a service."""
        order=_load(retail_db,order_id)
        if not order or order["fulfillment_state"]!="DELIVERED" or self.ready() is not True:
            return False
        req=_request(order)
        link=self._verified_link(master_db,req,order["service_ref"])
        if link is None:
            return False
        try:
            return await send_private(order["telegram_user_id"],link) is True
        except Exception:
            return False
