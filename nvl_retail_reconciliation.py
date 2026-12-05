"""R01-B6a: read-only evidence for interrupted Retail Marzban operations.

Trusted Core only. This module never replays requests, changes a journal,
releases a fence, settles money, or returns subscription URLs or tokens.
Matching backend fields are evidence, not proof of ownership or success.
"""
from dataclasses import dataclass
import json

import nvl_retail_core_contract as core
import nvl_retail_marzban_execution as execution
import nvl_retail_marzban_verification as verify
import nvl_shared_account_fence as fence


@dataclass(frozen=True)
class Assessment:
    phase: str
    evidence: str


def _snapshot(conn, operation_id, customer_id):
    return conn.execute("""
        SELECT e.state,e.backend_id,e.username,e.service_ref,e.intent_json,
               o.request_json,o.fingerprint,o.state,o.reason_code,e.reason_code,
               r.username,r.backend_id,r.customer_id,r.service_type,r.state,
               r.first_operation_id,r.expiry_epoch,r.quota_bytes,
               f.actor,f.operation_id,f.token,
               a.agent_id,a.service_type,a.conn_mode,a.status,a.expire_date,a.data_limit
        FROM retail_core_operations o
        JOIN retail_marzban_execution e
          ON e.operation_id=o.operation_id AND e.customer_id=o.customer_id
        LEFT JOIN retail_master_ownership r ON r.service_ref=e.service_ref
        LEFT JOIN nvl_shared_account_fence f ON f.username_key=lower(e.username)
        LEFT JOIN ssh_accounts a ON a.username=e.username
        WHERE o.operation_id=? AND o.customer_id=?
    """, (operation_id, customer_id)).fetchone()


def _intent(row, operation_id, customer_id):
    req = core.OperationRequest(**json.loads(row[5]))
    if (req.operation_id != operation_id or req.customer_id != customer_id
            or req.canonical_json() != row[5] or req.fingerprint() != row[6]):
        raise ValueError("invalid request binding")
    data = json.loads(row[4])
    if req.action == "create":
        if data.get("expire") == 0:
            anchor = 1
        else:
            anchor = data["expire"] - req.duration_days * 86400
        expected = verify.prepare_create(req, reserved_username=row[2],
                    anchor_epoch=anchor, inbound_tags=data["inbound_tags"])
    else:
        if req.service_ref != row[3]:
            raise ValueError("invalid service binding")
        expected = verify.prepare_change(req, owned_username=row[2])
    if execution._intent_json(expected) != row[4]:
        raise ValueError("invalid immutable intent")
    if tuple(row[10:14]) != (row[2], row[1], customer_id, req.service_type):
        raise ValueError("ownership mismatch")
    if req.action == "create":
        if tuple(row[14:18]) != ("RESERVED", operation_id, None, None):
            raise ValueError("reservation mismatch")
        if tuple(row[21:25]) != (0, req.service_type, "v2ray", "⏳ درحال ساخت"):
            raise ValueError("master reservation mismatch")
    else:
        if row[14] != "ACTIVE" or row[16 if req.action == "renew" else 17] != req.expected_value:
            raise ValueError("local target mismatch")
        if tuple(row[21:24]) != (0, req.service_type, "v2ray") or row[24] not in (
                "🟢 فعال", "🔴 غیرفعال"):
            raise ValueError("master account mismatch")
    if (tuple(row[18:20]) != ("retail", operation_id)
            or type(row[20]) is not str or not row[20]):
        raise ValueError("fence mismatch")
    fence._key(row[2])
    return expected


async def assess(conn, operation_id, customer_id, port):
    """Classify evidence with no mutation or automatic decision.

    DISPATCHED may still belong to a live worker: never treat this result as
    permission to take over. Caller must independently authorize admin access.
    Snapshot comparison detects local changes during the read; it is not a
    replacement for a shared fence or proof of remote ownership.
    """
    core._uuid(operation_id, "operation_id")
    core._integer(customer_id, "customer_id")
    if conn.in_transaction:
        raise RuntimeError("assessment requires an idle connection")
    raw = _snapshot(conn, operation_id, customer_id)
    if raw is None:
        return None
    row = tuple(raw)
    phase = row[0]
    if phase == "FINALIZED":
        return Assessment(phase, "FINALIZED_JOURNAL" if row[7] == "SUCCEEDED"
                          else "LOCAL_INCONSISTENT")
    if phase == "PREPARED":
        return Assessment(phase, "NOT_DISPATCHED" if row[7] == "PENDING"
                          else "LOCAL_INCONSISTENT")
    valid = {"DISPATCHED": "RUNNING", "VERIFIED_PENDING_FINALIZE": "RUNNING",
             "HOLD_RECONCILE": "HOLD_RECONCILE"}
    if phase not in valid or row[7] != valid[phase] or row[8] != row[9]:
        return Assessment(phase, "LOCAL_INCONSISTENT")
    try:
        if execution._identifier(port.backend_id) != row[1]:
            return Assessment(phase, "BACKEND_MISMATCH")
        intent = _intent(row, operation_id, customer_id)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return Assessment(phase, "LOCAL_INCONSISTENT")

    try:
        obs = await port.read(intent.username)
    except Exception:
        obs = None
    current = _snapshot(conn, operation_id, customer_id)
    if current is None or tuple(current) != row:
        return Assessment(phase, "LOCAL_CHANGED")
    if type(obs) is not execution.Observation or obs.kind == "UNKNOWN":
        return Assessment(phase, "REMOTE_UNKNOWN")
    if obs.kind == "ABSENT":
        return Assessment(phase, "REMOTE_ABSENT")
    evidence = (verify.inspect_create(intent, obs.payload)
                if type(intent) is verify.CreateIntent
                else verify.inspect_change(intent, obs.payload))
    if evidence == "UNKNOWN":
        evidence = "REMOTE_UNKNOWN"
    return Assessment(phase, evidence)
