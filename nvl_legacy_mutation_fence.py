"""Durable admission for manually initiated Legacy account mutations.

Schema installation is explicit and offline. Old installations retain their
original behavior. Once Retail schema exists, partial schema, ownership and
held fences fail closed. No DB transaction spans remote I/O.
"""
from contextlib import contextmanager
import logging
import sqlite3
import uuid

import nvl_shared_account_fence as fence

log = logging.getLogger(__name__)
SCHEMA = frozenset(("nvl_shared_account_fence", "retail_master_ownership",
                    "retail_ssh_ownership"))


def schema_mode(conn):
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?,?)",
        tuple(sorted(SCHEMA)))}
    return "LEGACY" if not names else "FENCED" if names == SCHEMA else "BLOCKED"


class Mutation:
    def __init__(self, *, allowed, lease=None):
        self.allowed = allowed
        self.lease = lease
        self.dispatched = False
        self.verified = False

    @property
    def fenced(self):
        return self.lease is not None

    def mark_dispatched(self):
        if not self.allowed:
            raise RuntimeError("mutation not admitted")
        self.dispatched = True

    async def verify_user(self, service, username, **expected):
        """Call only after local settlement commits. Acknowledgement is not proof."""
        if not self.fenced:
            return True
        if not self.dispatched or not expected:
            return False
        try:
            ok, user = await service.get_user(username)
            self.verified = (ok is True and isinstance(user, dict)
                             and user.get("username") == username
                             and all(type(user.get(k)) is type(v) and user.get(k) == v
                                     for k, v in expected.items()))
        except Exception:
            log.warning("Legacy mutation readback failed for %s", self.lease.username_key)
            self.verified = False
        return self.verified


@contextmanager
def mutation(connect, username):
    """Acquire before reads, preserve uncertainty after dispatch, never replay.

    A read-only/validation exit can release safely. A dispatched write must
    have authoritative readback and committed local settlement to release.
    Uncertain deletion is intentionally retained for reconciliation.
    """
    state = Mutation(allowed=False)
    try:
        with connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            mode = schema_mode(conn)
            if mode == "LEGACY":
                state = Mutation(allowed=True)
            elif mode == "FENCED":
                lease = fence.acquire_in_transaction(
                    conn, username, actor="legacy", operation_id=str(uuid.uuid4()))
                state = Mutation(allowed=True, lease=lease)
    except (sqlite3.Error, fence.FenceConflict, ValueError, RuntimeError):
        log.warning("Legacy mutation admission denied")
        state = Mutation(allowed=False)
    try:
        yield state
    finally:
        if state.lease is not None:
            if not state.dispatched or state.verified:
                try:
                    with connect() as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        fence.release_after_finalization(conn, state.lease)
                except (sqlite3.Error, fence.FenceConflict, RuntimeError):
                    log.exception("Legacy fence release requires reconciliation: %s",
                                  state.lease.username_key)
            else:
                log.warning("Legacy mutation HOLD: %s operation=%s",
                            state.lease.username_key, state.lease.operation_id)
