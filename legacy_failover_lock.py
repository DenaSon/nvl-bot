"""Original legacy failover lease and historical recovery fences.

Preserves the single failover_operations journal and existing stale-lock policy.
Historical protected HOLD records remain fail-closed even after feature retirement.
"""
from __future__ import annotations

from datetime import datetime
import json
from typing import Callable

from safe_failover import (
    FAILOVER_MODE_MANUAL, FAILOVER_STATUS_RUNNING,
    FAILOVER_STATUS_ABORTED_STALE,
)

MANUAL_RECOVERY_PHASE = "EGRESS_RECOVERY_REQUIRED"

# Phases written BEFORE the first customer-route mutation or any later
# uncertain DB/DNS change. Existing Phase 6G stale lock recovery MUST NOT
# treat these as ordinary expired operations.
EGRESS_HOLD_PHASES = frozenset({
    "ARM_FAIL_CLOSED", "SELECT_TARGET_EGRESS", "VERIFY_CUSTOMER_EGRESS",
    "SOURCE_ACCOUNT_CAS", "EDGE_ONLY_DNS_CUTOVER", "VERIFY_FINAL",
    "PROTECTED_EGRESS_MAPPING_CAS", "VERIFY_PUBLIC_INGRESS_DNS_UNCHANGED",
    MANUAL_RECOVERY_PHASE,
    # Staging also produces host-local secret files. If a remote stage step
    # outlives the old 6G stale timeout, a second operation must not claim
    # the same Edge resources. Operator reconciliation is required on crash.
    "RECHECK_SOURCE", "READ_ONLY_PREFLIGHT", "HOST_LOCAL_PUBLIC_KEYS",
    "RESERVE_RESOURCE_IDENTITY", "STAGE_EDGE", "STAGE_CORE",
    "RECHECK_OWNERSHIP", "MARK_STAGED_NOT_READY",
    "EGRESS_PREPARE_RECOVERY_REQUIRED",
    # D1-C3B protected-UID canary: never auto-clear an ambiguous kernel guard.
    "EGRESS_UID_ARM_GUARD", "EGRESS_UID_START_SHADOW",
    "EGRESS_UID_ATTACH_ROUTE", "EGRESS_UID_PROVE_IPV4",
    "EGRESS_UID_PROVE_IPV6_DNS", "EGRESS_UID_STOP_SHADOW",
    "EGRESS_UID_RESTORE_CANARY", "EGRESS_UID_RECOVERY_REQUIRED",
    # Guarded 6G/6H candidate staging may mutate dedicated Edge resources.
    "EGRESS_GUARDED_CANDIDATE_STAGE",
    "EGRESS_GUARDED_DEDICATED_PEER_REKEY",
    "EGRESS_GUARDED_EXTERNAL_EGRESS_PROOF",
    "EGRESS_GUARDED_REVALIDATE_OWNERSHIP_AND_ALLOCATION",
    # F2 protected UID runtime: never auto-clear the shared 6G lease after
    # possible host mutation or after durable admission BLOCK intent.
    "EGRESS_UID_RUNTIME_BLOCK_INTENT",
    "EGRESS_UID_RUNTIME_ACCOUNT_IDLE",
    "EGRESS_UID_RUNTIME_ARM_GUARD",
    "EGRESS_UID_RUNTIME_START_EDGE",
    "EGRESS_UID_RUNTIME_ATTACH",
    "EGRESS_UID_RUNTIME_PROVE",
    "EGRESS_UID_RUNTIME_COMMIT_PROTECTED",
    "EGRESS_UID_RUNTIME_FREEZE",
    "EGRESS_UID_RUNTIME_RECOVERY_REQUIRED",
    # F3 pinned-shadow staging/verification can mutate dedicated peers.
    "EGRESS_F3_SHADOW_START_POSSIBLE",
    "EGRESS_F3_SHADOW_PROOF",
    "EGRESS_F3_SHADOW_STOP",
    "EGRESS_F3_RECORD_LAB_PROOF",
    "EGRESS_F3_SHADOW_RECOVERY_REQUIRED",
    # J: durable account-admission freeze and source-session drain are
    # protected mutations; stale 6G leases must never auto-unlock these.
    "ADMISSION_FENCE", "DRAIN_SOURCE_SESSIONS",
    "EDGE_ONLY_PROTECTED_DNS_CUTOVER",
    # P3-A journal-before-host-write; RUNNING must survive legacy stale-lock
    # recovery even when the executor is interrupted or host state is unknown.
    "EGRESS_P3_EXECUTE_INTENT", "EGRESS_P3_RECOVERY_REQUIRED",
    "EGRESS_P1_TRANSPORT_INTENT", "EGRESS_P1_TRANSPORT_RECOVERY_REQUIRED",
})


def is_egress_recovery_hold(detail_json) -> bool:
    """Recognize an unresolved protected handoff in Phase 6G's shared lock."""
    import json

    if not isinstance(detail_json, str) or not detail_json.strip():
        return False
    try:
        data = json.loads(detail_json)
    except (ValueError, TypeError):
        return False
    return isinstance(data, dict) and data.get("phase") in EGRESS_HOLD_PHASES


def acquire_original_6g(
    db_conn: Callable, source_host: str, target_host: str, *,
    mode: str=FAILOVER_MODE_MANUAL, stale_seconds: int,
    parse_datetime: Callable[[str],datetime],
    clock: Callable[[],datetime] = datetime.now,
    allow_legacy_stale_recovery: bool=False,
):
    """Same table and BEGIN IMMEDIATE semantics as original Phase 6G.

    The original bot explicitly opts into legacy stale recovery; K2 root does
    NOT. Never drop or turn an ambiguous P3 RUNNING into an idle lease.
    """
    if not callable(db_conn) or not callable(clock) or not callable(parse_datetime):
        raise ValueError("6G_ORIGINAL_ADAPTER_INVALID")
    now_dt=clock()
    now=now_dt.strftime("%Y-%m-%d %H:%M:%S")
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row=conn.execute(
            "SELECT id, updated_at, detail_json FROM failover_operations "
            "WHERE status=? ORDER BY id DESC LIMIT 1",
            (FAILOVER_STATUS_RUNNING,),
        ).fetchone()
        if row:
            lock_id,updated_at,detail_json=row
            if (is_egress_recovery_hold(detail_json)
                or not allow_legacy_stale_recovery):
                return None,lock_id
            try:
                age=(now_dt-parse_datetime(updated_at)).total_seconds()
            except Exception:
                age=stale_seconds+1
            if age<=stale_seconds:
                return None,lock_id
            conn.execute(
                "UPDATE failover_operations SET status=?, updated_at=?, finished_at=?, "
                "error=COALESCE(error, 'stale lock recovered by Phase 6G') WHERE id=?",
                (FAILOVER_STATUS_ABORTED_STALE,now,now,lock_id),
            )
        cur=conn.execute(
            "INSERT INTO failover_operations "
            "(mode, source_host, target_host, status, started_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (mode,source_host,target_host,FAILOVER_STATUS_RUNNING,now,now),
        )
        return cur.lastrowid,None


def update_original_6g(
    db_conn: Callable, operation_id: int, *,
    status=None, account_count=None, moved_count=None,
    previous_default_host=None, previous_dns_ip=None,
    core_fallback_ip=None, error=None, detail=None,
    finished=False, require_running=False,
    clock: Callable[[],datetime] = datetime.now,
):
    fields=["updated_at=?"]
    values=[clock().strftime("%Y-%m-%d %H:%M:%S")]
    updates={
        "status":status, "account_count":account_count,
        "moved_count":moved_count,
        "previous_default_host":previous_default_host,
        "previous_dns_ip":previous_dns_ip,
        "core_fallback_ip":core_fallback_ip,
        "error":error,
        "detail_json":None if detail is None else json.dumps(detail,ensure_ascii=False),
    }
    for name,value in updates.items():
        if value is not None:
            fields.append(f"{name}=?")
            values.append(value)
    if finished:
        fields.append("finished_at=?")
        values.append(clock().strftime("%Y-%m-%d %H:%M:%S"))
    values.append(operation_id)
    if require_running:
        values.append(FAILOVER_STATUS_RUNNING)
    with db_conn() as conn:
        cur=conn.execute(
            f"UPDATE failover_operations SET {', '.join(fields)} WHERE id=?"
            + (" AND status=?" if require_running else ""),
            values,
        )
        if require_running and cur.rowcount != 1:
            raise RuntimeError("SHARED_6G_LOCK_NO_LONGER_RUNNING")
