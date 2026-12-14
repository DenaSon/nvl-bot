"""R01-B2: durable Marzban execution against an injected trusted port.

Not connected to any bot, live backend or Master DB. The production adapter
must enforce paid-order admission, actual ownership, global username
reservation, legacy shared fences and backend identity. A matching backend
read is evidence only; finalization and reconciliation are intentionally
separate. No automatic replay of a dispatched request is allowed.
"""
from dataclasses import asdict, dataclass, field
import json
import re
import sqlite3

import nvl_retail_core_contract as core
import nvl_retail_marzban_verification as verify


class AdmissionDenied(RuntimeError):
    pass


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", re.ASCII)


def _identifier(value):
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise ValueError("invalid backend or service identifier")
    return value


@dataclass(frozen=True)
class Observation:
    """Only an authenticated, authoritative 404 may produce ABSENT.

    The legacy Marzban API wrapper cannot currently supply this distinction.
    UNKNOWN must be used for timeouts, auth and unstructured failures.
    """
    kind: str
    payload: object = field(default=None, repr=False)

    def __post_init__(self):
        if type(self.kind) is not str or self.kind not in {"ABSENT", "PRESENT", "UNKNOWN"}:
            raise ValueError("invalid observation")
        if self.kind == "PRESENT" and type(self.payload) is not dict:
            raise ValueError("missing user payload")
        if self.kind != "PRESENT" and self.payload is not None:
            raise ValueError("unexpected payload")


def install_schema(conn: sqlite3.Connection):
    """Explicit installation only; no runtime migration or implicit commit."""
    old = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='retail_marzban_execution'"
    ).fetchone()
    if old is not None and "'FINALIZED'" not in old[0]:
        raise RuntimeError("legacy development schema needs explicit migration")
    core.install_schema(conn)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS retail_marzban_execution (
            operation_id TEXT PRIMARY KEY NOT NULL,
            customer_id INTEGER NOT NULL,
            backend_id TEXT NOT NULL,
            username TEXT NOT NULL,
            service_ref TEXT NOT NULL,
            intent_json TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN
                ('PREPARED','DISPATCHED','VERIFIED_PENDING_FINALIZE','HOLD_RECONCILE','FINALIZED')),
            reason_code TEXT,
            FOREIGN KEY(operation_id) REFERENCES retail_core_operations(operation_id)
        )
    """)
    # Preserve the immutable history while allowing a later admitted renewal
    # only after the previous operation was atomically finalized.
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS retail_marzban_backend_lock
        ON retail_marzban_execution(backend_id,username) WHERE state <> 'FINALIZED'
    """)
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS retail_marzban_service_lock
        ON retail_marzban_execution(service_ref) WHERE state <> 'FINALIZED'
    """)


def _tx(conn):
    if not conn.in_transaction:
        raise RuntimeError("caller must open transaction")


def _intent_json(intent):
    return json.dumps(asdict(intent), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def prepare(conn, request, *, backend_id, username, service_ref,
            admission, anchor_epoch=None, inbound_tags=None):
    """Persist exact intent and exclusive reservation before dispatch.

    admission(conn, request, backend_id, username, service_ref) must verify
    real payment, owner or fresh globally reserved identity, product policy
    and Core fences using trusted local data. No default allow, no I/O here.
    Caller supplies an explicit transaction and commits before execute().
    """
    _tx(conn)
    if type(request) is not core.OperationRequest:
        raise TypeError("expected operation request")
    backend_id, service_ref = _identifier(backend_id), _identifier(service_ref)
    if request.action == "create":
        intent = verify.prepare_create(request, reserved_username=username,
                                       anchor_epoch=anchor_epoch, inbound_tags=inbound_tags)
    else:
        if service_ref != request.service_ref or anchor_epoch is not None or inbound_tags is not None:
            raise ValueError("invalid change binding")
        intent = verify.prepare_change(request, owned_username=username)
    serialized = _intent_json(intent)
    row = conn.execute("""SELECT customer_id,backend_id,username,service_ref,intent_json
                          FROM retail_marzban_execution WHERE operation_id=?""",
                       (request.operation_id,)).fetchone()
    expected = (request.customer_id, backend_id, username, service_ref, serialized)
    if row is not None:
        if tuple(row) != expected:
            raise core.OperationConflict("immutable execution conflict")
        # Also validate the immutable underlying order, even on repeat.
        core.register(conn, request)
        return
    if admission(conn, request, backend_id, username, service_ref) is not True:
        raise AdmissionDenied("execution not admitted")
    if core.register(conn, request).state != "PENDING":
        raise core.OperationConflict("operation is not pending")
    try:
        conn.execute("""INSERT INTO retail_marzban_execution
                     (operation_id,customer_id,backend_id,username,service_ref,intent_json,state)
                     VALUES(?,?,?,?,?,?,'PREPARED')""",
                     (request.operation_id, *expected))
    except sqlite3.IntegrityError:
        raise core.OperationConflict("backend identity or service already reserved") from None


def state(conn, operation_id, customer_id):
    # Scope and validate identifiers via the existing journal.
    if core.get_operation(conn, operation_id, customer_id) is None:
        return None
    row = conn.execute("""SELECT state FROM retail_marzban_execution
                         WHERE operation_id=? AND customer_id=?""",
                       (operation_id, customer_id)).fetchone()
    return row[0] if row else None


def _begin(conn):
    if conn.in_transaction:
        raise RuntimeError("executor requires an idle connection")
    conn.execute("BEGIN IMMEDIATE")


def _dispatch(conn, operation_id, customer_id, backend_id, before_dispatch=None):
    """Atomically claim and persist DISPATCHED; no retry on crash."""
    _begin(conn)
    try:
        row = conn.execute("""SELECT e.backend_id,e.intent_json,o.request_json,e.username,e.service_ref
                            FROM retail_marzban_execution e JOIN retail_core_operations o
                            ON o.operation_id=e.operation_id AND o.customer_id=e.customer_id
                            WHERE e.operation_id=? AND e.customer_id=? AND e.state='PREPARED'""",
                           (operation_id, customer_id)).fetchone()
        if row is None:
            conn.commit()
            return None
        if row[0] != backend_id:
            raise AdmissionDenied("backend mismatch")
        req = core.OperationRequest(**json.loads(row[2]))
        data = json.loads(row[1])
        if req.action == "create":
            data["inbound_tags"] = tuple(data["inbound_tags"])
            intent = verify.CreateIntent(**data)
        else:
            intent = verify.ChangeIntent(**data)
        if before_dispatch is not None and before_dispatch(conn, req, backend_id, row[3], row[4]) is not True:
            raise AdmissionDenied("dispatch not admitted")
        if not core.claim(conn, operation_id, customer_id):
            raise core.OperationConflict("claim conflict")
        changed = conn.execute("""UPDATE retail_marzban_execution SET state='DISPATCHED'
                                WHERE operation_id=? AND customer_id=? AND state='PREPARED'""",
                               (operation_id, customer_id)).rowcount
        if changed != 1:
            raise core.OperationConflict("dispatch conflict")
        conn.commit()
        return intent
    except BaseException:
        conn.rollback()
        raise


def _record(conn, operation_id, customer_id, result, reason=None):
    _begin(conn)
    try:
        if result == "HOLD_RECONCILE":
            core.mark_uncertain(conn, operation_id, customer_id, reason)
        changed = conn.execute("""UPDATE retail_marzban_execution SET state=?,reason_code=?
                                 WHERE operation_id=? AND customer_id=? AND state='DISPATCHED'""",
                               (result, reason, operation_id, customer_id)).rowcount
        if changed != 1:
            raise core.OperationConflict("result conflict")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return result


async def execute(conn, operation_id, customer_id, port, *, before_dispatch=None):
    """One dispatch against a trusted pinned backend port.

    port.backend_id is a trusted configured identity. The port must provide
    async read(username) -> Observation; create/modify(username, **kwargs)
    -> bool, and hold the shared Core/legacy fence across the whole call.
    False/exception/ambiguous results are quarantined. No credentials in SQL.
    VERIFIED_PENDING_FINALIZE is not SUCCEEDED and cannot deliver a service.
    """
    # Validate scope and IDs before committing any side effect.
    if core.get_operation(conn, operation_id, customer_id) is None:
        return None
    backend_id = _identifier(port.backend_id)
    intent = _dispatch(conn, operation_id, customer_id, backend_id, before_dispatch)
    if intent is None:
        return state(conn, operation_id, customer_id)

    async def perform():
        pre = await port.read(intent.username)
        if type(pre) is not Observation:
            return "BACKEND_UNCERTAIN"
        if type(intent) is verify.CreateIntent:
            if pre.kind != "ABSENT":
                return "USERNAME_EXISTS" if pre.kind=="PRESENT" else "BACKEND_UNCERTAIN"
            accepted = await port.create(intent.username, **intent.kwargs())
        else:
            if pre.kind != "PRESENT" or verify.inspect_change(intent, pre.payload) != "EXPECTED_MATCH":
                return "VERIFY_FAILED"
            accepted = await port.modify(intent.username, **intent.kwargs())
        if accepted is not True:
            reason=getattr(port,"last_create_reason",None) if type(intent) is verify.CreateIntent else None
            return reason if reason in {"INBOUND_UNAVAILABLE","INBOUND_MISMATCH","CREATE_REJECTED","PROTOCOL_MISMATCH"} else "BACKEND_UNCERTAIN"
        post = await port.read(intent.username)
        if type(post) is not Observation or post.kind != "PRESENT":
            return "VERIFY_FAILED"
        match = (verify.inspect_create(intent, post.payload,require_proxies=getattr(port,"strict_create_verification",False) is True,expected_inbounds=getattr(port,"last_create_inbounds",None)) if type(intent) is verify.CreateIntent
                 else verify.inspect_change(intent, post.payload))
        expected = "FIELD_MATCH" if type(intent) is verify.CreateIntent else "TARGET_MATCH"
        return None if match == expected else "PROTOCOL_MISMATCH" if match=="PROTOCOL_MISMATCH" else "VERIFY_FAILED"

    try:
        reason = await perform()
    except Exception:
        reason = "BACKEND_UNCERTAIN"
    # Cancellation/process death leaves DISPATCHED + RUNNING, never replayable.
    if reason is not None:
        return _record(conn, operation_id, customer_id, "HOLD_RECONCILE", reason)
    return _record(conn, operation_id, customer_id, "VERIFIED_PENDING_FINALIZE")


def _finalization_binding(conn, operation_id, customer_id):
    return conn.execute("""
        SELECT e.state,e.backend_id,e.username,e.service_ref,e.intent_json,o.request_json
        FROM retail_marzban_execution e JOIN retail_core_operations o
        ON o.operation_id=e.operation_id AND o.customer_id=e.customer_id
        WHERE e.operation_id=? AND e.customer_id=?
    """, (operation_id, customer_id)).fetchone()


async def finalize_verified(conn, operation_id, customer_id, port, persist_verified):
    """Finalize only verified work under the caller's trusted shared fence.

    persist_verified(conn, request, backend_id, username, service_ref, payload)
    must recheck local ownership/payment/reservation and atomically persist
    authoritative service metadata on THIS connection; it must not commit,
    roll back, or perform I/O. No default allow. The actual Master DB adapter
    is not implemented here. A fresh backend match is necessary, not sufficient.
    """
    if conn.in_transaction:
        raise RuntimeError("finalizer requires an idle connection")
    if core.get_operation(conn, operation_id, customer_id) is None:
        return None
    binding = _finalization_binding(conn, operation_id, customer_id)
    if binding is None:
        return None
    phase, backend_id, username, service_ref, intent_json, request_json = tuple(binding)
    if backend_id != _identifier(port.backend_id):
        raise AdmissionDenied("backend mismatch")
    if phase == "FINALIZED":
        return core.get_operation(conn, operation_id, customer_id)
    if phase != "VERIFIED_PENDING_FINALIZE":
        raise core.OperationConflict("operation is not eligible for finalization")
    req = core.OperationRequest(**json.loads(request_json))
    values = json.loads(intent_json)
    if req.action == "create":
        values["inbound_tags"] = tuple(values["inbound_tags"])
        intent = verify.CreateIntent(**values)
    else:
        intent = verify.ChangeIntent(**values)
    try:
        observation = await port.read(username)
        verified = (
            type(observation) is Observation and observation.kind == "PRESENT"
            and observation.payload.get("status") == "active"
            and (verify.inspect_create(intent, observation.payload,require_proxies=getattr(port,"strict_create_verification",False) is True,expected_inbounds=getattr(port,"last_create_inbounds",None)) == "FIELD_MATCH"
                 if req.action == "create"
                 else verify.inspect_change(intent, observation.payload) == "TARGET_MATCH")
        )
    except Exception:
        verified = False

    _begin(conn)
    try:
        current = _finalization_binding(conn, operation_id, customer_id)
        if current is None or tuple(current) != tuple(binding):
            if current is not None and current[0] == "FINALIZED" and tuple(current)[1:] == tuple(binding)[1:]:
                result = core.get_operation(conn, operation_id, customer_id)
                conn.commit()
                return result
            raise core.OperationConflict("finalization binding changed")
        if not verified:
            result = core.mark_uncertain(conn, operation_id, customer_id, "VERIFY_FAILED")
            changed = conn.execute("""
                UPDATE retail_marzban_execution SET state='HOLD_RECONCILE',reason_code='VERIFY_FAILED'
                WHERE operation_id=? AND customer_id=? AND state='VERIFIED_PENDING_FINALIZE'
            """, (operation_id, customer_id)).rowcount
        else:
            if persist_verified(conn, req, backend_id, username, service_ref, observation.payload) is not True:
                raise AdmissionDenied("finalization not admitted")
            result = core.mark_succeeded(conn, operation_id, customer_id, service_ref)
            changed = conn.execute("""
                UPDATE retail_marzban_execution SET state='FINALIZED',reason_code=NULL
                WHERE operation_id=? AND customer_id=? AND state='VERIFIED_PENDING_FINALIZE'
            """, (operation_id, customer_id)).rowcount
        if changed != 1:
            raise core.OperationConflict("finalization transition conflict")
        conn.commit()
        return result
    except BaseException:
        conn.rollback()
        raise
