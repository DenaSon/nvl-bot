"""R01-A: Telegram-independent retail/Core operation contract and journal.

This module performs NO provisioning and is not wired to either bot.
Only a trusted Core adapter may register/claim/finish requests. Customer IDs
are internal retail IDs, not authorization proofs. The caller must enforce
ownership, paid-order admission, product policy and existing Core fences.
"""
from dataclasses import asdict, dataclass
import hashlib
import json
import re
import sqlite3
import uuid


MAX_INT = (1 << 63) - 1
SERVICES = frozenset({"ssh", "v2ray", "v2ray_vol"})
ACTIONS = frozenset({"create", "renew", "add_volume"})
STATES = frozenset({"PENDING", "RUNNING", "SUCCEEDED", "HOLD_RECONCILE"})
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", re.ASCII)


class OperationConflict(RuntimeError):
    """Conflicting immutable operation, order, or journal transition."""


def _integer(value, name, minimum=1):
    if type(value) is not int or not minimum <= value <= MAX_INT:
        raise ValueError(f"invalid {name}")


def _uuid(value, name):
    if type(value) is not str:
        raise ValueError(f"invalid {name}")
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise ValueError(f"invalid {name}") from None


def _ref(value, name):
    if type(value) is not str or _REF.fullmatch(value) is None:
        raise ValueError(f"invalid {name}")


@dataclass(frozen=True)
class OperationRequest:
    """Immutable paid-order intent, assembled from trusted records, not callbacks.

    A create uses duration_days (zero only for volume/no expiry), quota_bytes
    (positive only for volume) and users_limit (positive for timed services).
    A change uses a stable Core service_ref, expected_value and target_value.
    Values are absolute, not deltas: UTC epoch seconds, hold duration in days,
    or quota bytes. The live adapter must verify the actual state before any
    mutation; conversion from an approved product into targets is a later step.
    """
    operation_id: str
    order_id: str
    customer_id: int
    product_version_id: int
    service_type: str
    action: str
    service_ref: str | None = None
    duration_days: int | None = None
    quota_bytes: int | None = None
    users_limit: int | None = None
    value_kind: str | None = None
    expected_value: int | None = None
    target_value: int | None = None

    def __post_init__(self):
        _uuid(self.operation_id, "operation_id")
        _uuid(self.order_id, "order_id")
        _integer(self.customer_id, "customer_id")
        _integer(self.product_version_id, "product_version_id")
        if type(self.service_type) is not str or self.service_type not in SERVICES:
            raise ValueError("invalid service_type")
        if type(self.action) is not str or self.action not in ACTIONS:
            raise ValueError("invalid action")

        if self.action == "create":
            if any(v is not None for v in (
                self.service_ref, self.value_kind, self.expected_value, self.target_value,
            )):
                raise ValueError("create cannot specify change fields")
            _integer(self.duration_days, "duration_days",
                     0 if self.service_type == "v2ray_vol" else 1)
            if self.service_type == "v2ray_vol":
                _integer(self.quota_bytes, "quota_bytes")
                if self.users_limit is not None:
                    raise ValueError("volume user limit not supported by this contract")
            else:
                _integer(self.users_limit, "users_limit")
                if self.quota_bytes is not None:
                    raise ValueError("timed service cannot specify quota")
            return

        _ref(self.service_ref, "service_ref")
        if any(v is not None for v in (self.duration_days, self.quota_bytes, self.users_limit)):
            raise ValueError("change cannot specify create fields")
        _integer(self.expected_value, "expected_value")
        _integer(self.target_value, "target_value")
        if self.target_value <= self.expected_value:
            raise ValueError("target must increase")
        if self.action == "add_volume":
            if self.service_type != "v2ray_vol" or self.value_kind != "quota_bytes":
                raise ValueError("invalid volume change")
        else:
            allowed = {"expiry_epoch"}
            if self.service_type == "ssh":
                allowed.add("hold_days")
            if type(self.value_kind) is not str or self.value_kind not in allowed:
                raise ValueError("invalid renewal change")
            # Volume validity extension is not admitted until its policy is approved.
            if self.service_type == "v2ray_vol":
                raise ValueError("volume validity renewal not admitted in R01-A")

    def canonical_json(self):
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    def fingerprint(self):
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class OperationRecord:
    operation_id: str
    order_id: str
    customer_id: int
    state: str
    service_ref: str | None
    reason_code: str | None


def install_schema(conn: sqlite3.Connection):
    """Install only into an explicitly selected Core-owned DB; no implicit commit."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS retail_core_operations (
            operation_id TEXT PRIMARY KEY NOT NULL,
            order_id TEXT NOT NULL UNIQUE,
            customer_id INTEGER NOT NULL CHECK(customer_id > 0),
            request_json TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN
                ('PENDING','RUNNING','SUCCEEDED','HOLD_RECONCILE')),
            target_ref TEXT,
            service_ref TEXT,
            reason_code TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CHECK ((state = 'SUCCEEDED') = (service_ref IS NOT NULL)),
            CHECK ((state = 'HOLD_RECONCILE') = (reason_code IS NOT NULL))
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS retail_core_operations_owner
        ON retail_core_operations(customer_id, operation_id)
    """)


def _require_transaction(conn):
    if not conn.in_transaction:
        raise RuntimeError("caller must open transaction before journal write")


def get_operation(conn, operation_id, customer_id):
    """Scoped lookup; never exposes another customer's journal."""
    _uuid(operation_id, "operation_id")
    _integer(customer_id, "customer_id")
    row = conn.execute(
        """SELECT operation_id,order_id,customer_id,state,service_ref,reason_code
           FROM retail_core_operations WHERE operation_id=? AND customer_id=?""",
        (operation_id, customer_id),
    ).fetchone()
    return OperationRecord(*row) if row is not None else None


def register(conn, request: OperationRequest):
    """Idempotent registration; one immutable operation per order in the MVP.

    Caller owns BEGIN IMMEDIATE/commit; do not make a backend call inside it.
    """
    _require_transaction(conn)
    if type(request) is not OperationRequest:
        raise TypeError("expected OperationRequest")
    conn.execute(
        """INSERT INTO retail_core_operations
           (operation_id,order_id,customer_id,request_json,fingerprint,state,target_ref)
           VALUES(?,?,?,?,?,'PENDING',?) ON CONFLICT DO NOTHING""",
        (request.operation_id, request.order_id, request.customer_id,
         request.canonical_json(), request.fingerprint(), request.service_ref),
    )
    row = conn.execute(
        """SELECT request_json,fingerprint FROM retail_core_operations
           WHERE operation_id=? AND customer_id=?""",
        (request.operation_id, request.customer_id),
    ).fetchone()
    if row is None or tuple(row) != (request.canonical_json(), request.fingerprint()):
        raise OperationConflict("operation or order conflict")
    return get_operation(conn, request.operation_id, request.customer_id)


def claim(conn, operation_id, customer_id):
    """One PENDING -> RUNNING transition. Commit BEFORE any external side effect.

    RUNNING after a crash is uncertain, not a retry invitation. R01-B/C must
    provide the reserved backend identity, per-service fences and reconciliation.
    """
    _require_transaction(conn)
    _uuid(operation_id, "operation_id")
    _integer(customer_id, "customer_id")
    return conn.execute(
        """UPDATE retail_core_operations SET state='RUNNING',
           updated_at=CURRENT_TIMESTAMP
           WHERE operation_id=? AND customer_id=? AND state='PENDING'""",
        (operation_id, customer_id),
    ).rowcount == 1


def mark_succeeded(conn, operation_id, customer_id, service_ref):
    """Record verified success only. Never store subscription URLs or passwords."""
    _require_transaction(conn)
    _uuid(operation_id, "operation_id")
    _integer(customer_id, "customer_id")
    _ref(service_ref, "service_ref")
    changed = conn.execute(
        """UPDATE retail_core_operations
           SET state='SUCCEEDED', service_ref=?, updated_at=CURRENT_TIMESTAMP
           WHERE operation_id=? AND customer_id=? AND state='RUNNING'
           AND (target_ref IS NULL OR target_ref=?)""",
        (service_ref, operation_id, customer_id, service_ref),
    ).rowcount
    if changed != 1:
        current = get_operation(conn, operation_id, customer_id)
        if current is None or current.state != "SUCCEEDED" or current.service_ref != service_ref:
            raise OperationConflict("invalid success transition")
    return get_operation(conn, operation_id, customer_id)


def mark_uncertain(conn, operation_id, customer_id, reason_code):
    """Quarantine an uncertain operation; no automatic replay or refund here."""
    _require_transaction(conn)
    _uuid(operation_id, "operation_id")
    _integer(customer_id, "customer_id")
    # Only structured codes, never raw exception text or backend response.
    if type(reason_code) is not str or reason_code not in {
        "BACKEND_UNCERTAIN", "WORKER_INTERRUPTED", "VERIFY_FAILED",
        "USERNAME_EXISTS", "INBOUND_UNAVAILABLE", "INBOUND_MISMATCH",
        "CREATE_REJECTED", "PROTOCOL_MISMATCH",
    }:
        raise ValueError("invalid reason_code")
    changed = conn.execute(
        """UPDATE retail_core_operations
           SET state='HOLD_RECONCILE', reason_code=?, updated_at=CURRENT_TIMESTAMP
           WHERE operation_id=? AND customer_id=? AND state='RUNNING'""",
        (reason_code, operation_id, customer_id),
    ).rowcount
    if changed != 1:
        current = get_operation(conn, operation_id, customer_id)
        if (current is None or current.state != "HOLD_RECONCILE"
                or current.reason_code != reason_code):
            raise OperationConflict("invalid hold transition")
    return get_operation(conn, operation_id, customer_id)
