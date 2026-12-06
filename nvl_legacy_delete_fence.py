"""Durable admission guard for manual Legacy account deletion.

Unmigrated DBs keep their existing behavior. Once Retail ownership or the
shared fence is installed, missing/incompatible schemas fail closed. No lease
is released following dispatch without authoritative absence and settlement
evidence (the F03 reconciliation gate).
"""
import sqlite3
import uuid

import nvl_shared_account_fence as fence

_NAMES = ("nvl_shared_account_fence", "retail_master_ownership", "retail_ssh_ownership")


class DeleteBlocked(RuntimeError):
    """No delete was dispatched."""


def begin_delete(connect, username):
    """Acquire before remote I/O; return None only on an unmigrated DB."""
    try:
        with connect() as conn:
            names = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?,?)",
                _NAMES)}
            if not names:
                return None
            if set(_NAMES) != names:
                raise DeleteBlocked("incomplete retail schema")
            return fence.acquire(conn, username, actor="legacy",
                                 operation_id="legacy-delete:"+str(uuid.uuid4()))
    except (sqlite3.Error, fence.FenceConflict, ValueError, RuntimeError) as exc:
        raise DeleteBlocked("account protected or fence unavailable") from exc


def release_before_dispatch(connect, lease):
    """Only call after a proven no-effect preflight failure."""
    if lease is None:
        return
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            fence.release_after_finalization(conn, lease)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


async def guarded_delete(connect, username, delete):
    try:
        lease = begin_delete(connect, username)
    except DeleteBlocked:
        return False, "حساب تحت حفاظت فروشگاه یا قفل عملیات است؛ حذف انجام نشد.", ""
    result = await delete(username)
    if lease is None:
        return result
    if type(result) is tuple and len(result) == 3 and result[0] is True:
        return True, result[1], result[2] + "\nرزرو نام حساب تا تطبیق نهایی حذف حفظ می‌شود."
    return False, "نتیجه حذف نیازمند بررسی است؛ قفل حفظ شد و تلاش مجدد مجاز نیست.", ""
