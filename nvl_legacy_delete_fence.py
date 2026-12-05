"""Shared-fence integration for the existing Legacy V2Ray delete workflow.

Only enabled after explicit schema installation. No automatic release on
uncertain remote outcomes; even acknowledged DELETE needs authoritative
absence verification before an account identity may be reused.
"""
import uuid

import nvl_shared_account_fence as fence


def schema_mode(conn):
    names = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
        "('nvl_shared_account_fence','retail_master_ownership')")}
    if "nvl_shared_account_fence" in names:
        return "FENCED"
    if "retail_master_ownership" in names:
        return "BLOCKED"
    return "LEGACY"


async def guarded_delete(connect, username, delete):
    """Acquire before any read, refund or remote write in the delete workflow.

    connect is the trusted Master DB context manager. No DB transaction
    spans the await. The existing delete callback performs local settlement.
    Do not release here: the legacy HTTP wrapper does not distinguish an
    authenticated absence from network errors. B6 must reconcile the lease.
    """
    with connect() as conn:
        mode = schema_mode(conn)
        if mode == "BLOCKED":
            return False, "قفل مشترک آماده نیست؛ عملیات انجام نشد.", ""
        if mode == "FENCED":
            try:
                fence.acquire(conn, username, actor="legacy",
                              operation_id=str(uuid.uuid4()))
            except (fence.FenceConflict, ValueError):
                return False, "حساب تحت مالکیت فروشگاه یا قفل عملیات است؛ حذف انجام نشد.", ""
    result = await delete(username)
    if mode == "LEGACY":
        return result
    if type(result) is tuple and len(result) == 3 and result[0] is True:
        # Acknowledged deletion and local settlement are not an absence proof.
        # Preserve the successful result for UI, while preventing reuse.
        return (True, result[1], result[2] +
                "\n⚠️ رزرو نام حساب تا تطبیق نهایی حذف حفظ می‌شود.")
    return (False, "نتیجه حذف نیازمند بررسی است؛ قفل حفظ شد و تلاش مجدد مجاز نیست.", "")
