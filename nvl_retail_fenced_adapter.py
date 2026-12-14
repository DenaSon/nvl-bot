"""R01-B5b1: bind Retail admission and finalization to a durable fence.

No live handlers or automatic migrations are installed here. Trusted Core
must use this entrypoint and the same Master DB as all Legacy participants.
Interrupted leases remain held for the separate reconciliation phase.
"""
import nvl_retail_core_contract as core
import nvl_retail_marzban_execution as execution
import nvl_retail_master_adapter as master
import nvl_shared_account_fence as fence


class FencedMasterAdapter(master.MasterAdapter):
    def __init__(self, *, lease, customer_id, **options):
        if type(lease) is not fence.Lease or lease.actor != "retail":
            raise fence.FenceConflict("retail lease required")
        core._integer(customer_id, "customer_id")
        self._lease = lease
        self._customer_id = customer_id
        super().__init__(assert_fence=self._assert_bound_fence, **options)

    def _assert_bound_fence(self, conn, req, backend, username, ref):
        return (
            req.operation_id == self._lease.operation_id
            and req.customer_id == self._customer_id
            and fence._key(username) == self._lease.username_key
            and fence.assert_held(conn, self._lease)
        )

    def _check_scope(self, conn, operation_id, customer_id):
        if (operation_id != self._lease.operation_id
                or type(customer_id) is not int
                or customer_id != self._customer_id
                or not fence.assert_held(conn, self._lease)):
            raise fence.FenceConflict("retail lease not held for this operation")

    def prepare(self, conn, req, *, username, service_ref, **options):
        if not self._assert_bound_fence(
                conn, req, self.backend_id, username, service_ref):
            raise fence.FenceConflict("retail reservation not fenced")
        return super().prepare(conn, req, username=username,
                               service_ref=service_ref, **options)

    async def execute(self, conn, operation_id, customer_id, port):
        self._check_scope(conn, operation_id, customer_id)
        return await super().execute(conn, operation_id, customer_id, port)

    async def finalize(self, conn, operation_id, customer_id, port):
        self._check_scope(conn, operation_id, customer_id)
        return await super().finalize(conn, operation_id, customer_id, port)

    def persist_verified(self, conn, req, backend, username, ref, payload):
        if not super().persist_verified(conn, req, backend, username, ref, payload):
            return False
        # The enclosing executor still has to update the core and execution
        # journals. Any failure rolls back the service update AND this release.
        fence.release_after_finalization(conn, self._lease)
        return True


def _next_v2ray_username(conn, req):
    """Allocate a readable identity inside the existing reservation transaction."""
    if (not conn.in_transaction or req.action != "create"
            or req.service_type not in master._TYPES):
        raise ValueError("V2Ray creation reservation required")
    prefix = f"nvl_{req.customer_id}_"
    sequence = 0
    for (name,) in conn.execute(
            "SELECT username FROM retail_master_ownership WHERE customer_id=?",
            (req.customer_id,)):
        if name.startswith(prefix):
            suffix = name[len(prefix):]
            if suffix.isascii() and suffix.isdecimal():
                sequence = max(sequence, int(suffix))
    # Include local legacy accounts, case variants and outstanding fences.
    # A remote-only collision is still rejected by the existing preflight read.
    while True:
        sequence += 1
        name = f"{prefix}{sequence:02d}"
        if len(name) > 32:
            raise core.OperationConflict("retail username namespace exhausted")
        if conn.execute("SELECT 1 FROM ssh_accounts WHERE lower(username)=?", (name,)).fetchone():
            continue
        if conn.execute("SELECT 1 FROM retail_master_ownership WHERE lower(username)=?", (name,)).fetchone():
            continue
        if conn.execute("SELECT 1 FROM nvl_shared_account_fence WHERE username_key=?", (name,)).fetchone():
            continue
        ssh_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='retail_ssh_ownership'").fetchone()
        if ssh_table and conn.execute(
                "SELECT 1 FROM retail_ssh_ownership WHERE lower(username)=?", (name,)).fetchone():
            continue
        return name


def prepare_new(conn, req, *, username, service_ref, adapter_options,
                anchor_epoch=None, inbound_tags=None):
    """Atomically admit a new order and reserve its shared account fence.

    Repeated orders must be queried via the journal, not acquire a new
    lease. An interrupted or uncertain order cannot be reopened here.
    """
    if type(req) is not core.OperationRequest:
        raise TypeError("expected operation request")
    if conn.in_transaction:
        raise RuntimeError("reservation requires an idle connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute(
                "SELECT 1 FROM retail_core_operations WHERE operation_id=? OR order_id=?",
                (req.operation_id, req.order_id)).fetchone():
            raise core.OperationConflict("existing order requires journal lookup")
        if username is None:
            username = _next_v2ray_username(conn, req)
        lease = fence.acquire_in_transaction(
            conn, username, actor="retail", operation_id=req.operation_id)
        adapter = FencedMasterAdapter(lease=lease, customer_id=req.customer_id,
                                      **adapter_options)
        adapter.prepare(conn, req, username=username, service_ref=service_ref,
                        anchor_epoch=anchor_epoch, inbound_tags=inbound_tags)
        conn.commit()
        return adapter
    except BaseException:
        conn.rollback()
        raise
