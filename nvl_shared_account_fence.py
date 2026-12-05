"""R01-B5a: persistent shared account fence, not wired to live handlers.

All participants must acquire the same Master DB fence before reading or
mutating a service, hold it across remote I/O and local finalization, and
release only after an authoritative, committed outcome. No TTL or automatic
release after process death. This is a trusted internal primitive, not an
authorization boundary; it must not be exposed to Telegram clients.
"""
from dataclasses import dataclass, field
import re
import secrets
import sqlite3

_USERNAME = re.compile(r"[A-Za-z0-9_-]{1,128}", re.ASCII)
_OPERATION = re.compile(r"[A-Za-z0-9_.:-]{1,128}", re.ASCII)


class FenceConflict(RuntimeError):
    pass


@dataclass(frozen=True)
class Lease:
    username_key: str
    actor: str
    operation_id: str
    token: str = field(repr=False)


def _key(username):
    if type(username) is not str or _USERNAME.fullmatch(username) is None:
        raise ValueError("invalid account identity")
    # Conservative collision protection across backend and case variants.
    return username.lower()


def install_schema(conn):
    """Explicit migration only; never invoked automatically by Legacy."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS nvl_shared_account_fence (
            username_key TEXT PRIMARY KEY NOT NULL,
            actor TEXT NOT NULL CHECK(actor IN ('legacy','retail')),
            operation_id TEXT NOT NULL,
            token TEXT NOT NULL UNIQUE,
            acquired_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)


def acquire_in_transaction(conn, username, *, actor, operation_id):
    """Acquire in the caller's BEGIN IMMEDIATE transaction.

    The lease is not durable until the enclosing transaction commits. No
    remote calls may run before commit. This permits an atomic Retail
    reservation + fence + journal, without orphan locks on admission errors.
    """
    if not conn.in_transaction:
        raise RuntimeError("acquire requires a write transaction")
    key = _key(username)
    if type(actor) is not str or actor not in ('legacy', 'retail'):
        raise ValueError("invalid fence actor")
    if type(operation_id) is not str or _OPERATION.fullmatch(operation_id) is None:
        raise ValueError("invalid operation identifier")
    lease = Lease(key, actor, operation_id, secrets.token_hex(32))
    if actor == 'legacy':
        for table in ("retail_master_ownership", "retail_ssh_ownership"):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if exists and conn.execute(
                f"SELECT 1 FROM {table} WHERE lower(username)=?", (key,)
            ).fetchone():
                raise FenceConflict("account is reserved for retail")
    try:
        conn.execute("""
            INSERT INTO nvl_shared_account_fence(username_key,actor,operation_id,token)
            VALUES (?,?,?,?)
        """, (key, actor, operation_id, lease.token))
    except sqlite3.IntegrityError:
        raise FenceConflict("account already fenced") from None
    return lease


def acquire(conn, username, *, actor, operation_id):
    """Commit a durable exclusive lease before any remote I/O."""
    if conn.in_transaction:
        raise RuntimeError("acquire requires an idle connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        lease = acquire_in_transaction(
            conn, username, actor=actor, operation_id=operation_id)
        conn.commit()
        return lease
    except BaseException:
        conn.rollback()
        raise


def assert_held(conn, lease):
    """Read-only check suitable for the adapter's local policy callback."""
    if type(lease) is not Lease:
        return False
    return conn.execute("""
        SELECT 1 FROM nvl_shared_account_fence
        WHERE username_key=? AND actor=? AND operation_id=? AND token=?
    """, (lease.username_key, lease.actor, lease.operation_id, lease.token)).fetchone() is not None


def release_after_finalization(conn, lease):
    """Remove only this lease inside the caller's finalization transaction.

    The caller must already have verified the outcome and persisted local
    metadata/journal. Rollback restores the fence. Unknown results must keep
    it. This function does not itself verify remote or financial evidence.
    """
    if not conn.in_transaction:
        raise RuntimeError("finalization transaction required")
    if type(lease) is not Lease:
        raise FenceConflict("invalid lease")
    changed = conn.execute("""
        DELETE FROM nvl_shared_account_fence
        WHERE username_key=? AND actor=? AND operation_id=? AND token=?
    """, (lease.username_key, lease.actor, lease.operation_id, lease.token)).rowcount
    if changed != 1:
        raise FenceConflict("lease no longer held")
