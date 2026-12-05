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
                ('PREPARED','DISPATCHED','VERIFIED_PENDING_FINALIZE','HOLD_RECONCILE')),
            reason_code TEXT,
            UNIQUE(backend_id, username),
            UNIQUE(service_ref),
            FOREIGN KEY(operation_id) REFERENCES retail_core_operations(operation_id)
        )
    """)
    # Reservations deliberately remain locked after verification or HOLD.
    # A future atomic finalizer/reconciler must transfer/release them.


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


def _dispatch(conn, operation_id, customer_id, backend_id):
    """Atomically claim and persist DISPATCHED; no retry on crash."""
    _begin(conn)
    try:
        row = conn.execute("""SELECT e.backend_id,e.intent_json,o.request_json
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


async def execute(conn, operation_id, customer_id, port):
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
    intent = _dispatch(conn, operation_id, customer_id, backend_id)
    if intent is None:
        return state(conn, operation_id, customer_id)

    async def perform():
        pre = await port.read(intent.username)
        if type(pre) is not Observation:
            return "BACKEND_UNCERTAIN"
        if type(intent) is verify.CreateIntent:
            if pre.kind != "ABSENT":
                return "VERIFY_FAILED"
            accepted = await port.create(intent.username, **intent.kwargs())
        else:
            if pre.kind != "PRESENT" or verify.inspect_change(intent, pre.payload) != "EXPECTED_MATCH":
                return "VERIFY_FAILED"
            accepted = await port.modify(intent.username, **intent.kwargs())
        if accepted is not True:
            return "BACKEND_UNCERTAIN"
        post = await port.read(intent.username)
        if type(post) is not Observation or post.kind != "PRESENT":
            return "VERIFY_FAILED"
        match = (verify.inspect_create(intent, post.payload) if type(intent) is verify.CreateIntent
                 else verify.inspect_change(intent, post.payload))
        expected = "FIELD_MATCH" if type(intent) is verify.CreateIntent else "TARGET_MATCH"
        return None if match == expected else "VERIFY_FAILED"

    try:
        reason = await perform()
    except Exception:
        reason = "BACKEND_UNCERTAIN"
    # Cancellation/process death leaves DISPATCHED + RUNNING, never replayable.
    if reason is not None:
        return _record(conn, operation_id, customer_id, "HOLD_RECONCILE", reason)
    return _record(conn, operation_id, customer_id, "VERIFIED_PENDING_FINALIZE")
