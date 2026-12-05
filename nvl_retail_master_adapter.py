"""R01-B4: Master DB adapter for retail V2Ray ownership and persistence.

No automatic schema installation or live wiring. All calls are trusted Core
operations under a shared external fence; payment/product admission is an
explicit local callback, not a proof supplied by a Telegram client.
"""
from datetime import datetime
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import nvl_retail_core_contract as core
import nvl_retail_marzban_execution as execution

_RESERVED = "⏳ درحال ساخت"
_ACTIVE = "🟢 فعال"
_INACTIVE = "🔴 غیرفعال"
_TYPES = frozenset({"v2ray", "v2ray_vol"})
_COLUMNS = frozenset({
    "username", "password", "expire_date", "creation_date", "users_limit",
    "status", "agent_id", "conn_mode", "service_type", "data_limit",
    "sub_url", "hold_active", "hold_deadline", "hold_duration_days",
})
_USERNAME = re.compile(r"[A-Za-z0-9_-]{3,32}", re.ASCII)


def install_schema(conn):
    """Require the existing real Master DB shape; never create fake accounts."""
    if not _COLUMNS.issubset({r[1] for r in conn.execute("PRAGMA table_info(ssh_accounts)")}):
        raise RuntimeError("Master account schema incompatible")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("foreign keys must be enabled")
    execution.install_schema(conn)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS retail_master_ownership (
            service_ref TEXT PRIMARY KEY NOT NULL,
            username TEXT NOT NULL UNIQUE,
            backend_id TEXT NOT NULL,
            customer_id INTEGER NOT NULL CHECK(customer_id > 0),
            service_type TEXT NOT NULL CHECK(service_type IN ('v2ray','v2ray_vol')),
            first_operation_id TEXT NOT NULL UNIQUE,
            state TEXT NOT NULL CHECK(state IN ('RESERVED','ACTIVE')),
            expiry_epoch INTEGER,
            quota_bytes INTEGER,
            CHECK ((state='RESERVED' AND expiry_epoch IS NULL AND quota_bytes IS NULL)
                   OR (state='ACTIVE' AND expiry_epoch IS NOT NULL AND quota_bytes IS NOT NULL))
        )
    """)
    # Keep owner records even if a legacy tool deletes an account. Missing
    # Master metadata fails closed; no automatic adoption or username reuse.
    conn.execute("""CREATE INDEX IF NOT EXISTS retail_master_customer
                    ON retail_master_ownership(customer_id,service_ref)""")


def cleanup_legacy_reservations(conn):
    """Replacement for the current unqualified startup DELETE.

    Does not install a schema. Existing databases retain their old behavior.
    Runtime callsite must adopt this helper before retail is enabled.
    """
    exists = conn.execute("""SELECT 1 FROM sqlite_master
                             WHERE type='table' AND name='retail_master_ownership'""").fetchone()
    if exists:
        return conn.execute("""DELETE FROM ssh_accounts WHERE status=?
            AND NOT EXISTS (SELECT 1 FROM retail_master_ownership r
                            WHERE r.username=ssh_accounts.username)""", (_RESERVED,)).rowcount
    return conn.execute("DELETE FROM ssh_accounts WHERE status=?", (_RESERVED,)).rowcount


def _owner(conn, service_ref):
    row = conn.execute("""SELECT username,backend_id,customer_id,service_type,first_operation_id,
                                 state,expiry_epoch,quota_bytes
                          FROM retail_master_ownership WHERE service_ref=?""",
                       (service_ref,)).fetchone()
    return tuple(row) if row is not None else None


def _account(conn, username):
    row = conn.execute("""SELECT agent_id,service_type,conn_mode,status
                          FROM ssh_accounts WHERE username=?""", (username,)).fetchone()
    return tuple(row) if row is not None else None


def _int(value):
    if type(value) is not int or not 0 <= value <= core.MAX_INT:
        raise ValueError("invalid backend numeric value")
    return value


def _origin(url):
    p = urlsplit(url)
    if (p.scheme != "https" or not p.hostname or p.username is not None
            or p.password is not None or p.fragment):
        raise ValueError("invalid HTTPS subscription origin")
    return (p.scheme, p.hostname.lower(), p.port or 443)


class MasterAdapter:
    """Source-only adapter; all configuration is trusted and explicit."""

    def __init__(self, *, backend_id, calendar_zone, subscription_base,
                 approved_subscription_origins, authorize, assert_fence):
        self.backend_id = execution._identifier(backend_id)
        self.zone = ZoneInfo(calendar_zone)
        self.base = subscription_base.rstrip("/")
        base = urlsplit(self.base)
        if base.query or base.path not in ("", "/"):
            raise ValueError("subscription base must be an origin")
        self.origins = frozenset(_origin(x) for x in approved_subscription_origins)
        if _origin(self.base) not in self.origins:
            raise ValueError("subscription base not approved")
        if not callable(authorize) or not callable(assert_fence):
            raise TypeError("explicit policy and shared fence required")
        self.authorize = authorize
        self.assert_fence = assert_fence

    def _policy(self, conn, req, backend, username, ref):
        if (backend != self.backend_id or req.service_type not in _TYPES
                or type(username) is not str or _USERNAME.fullmatch(username) is None):
            return False
        # Both are local trusted checks; they must never commit or do I/O.
        return (self.assert_fence(conn, req, backend, username, ref) is True
                and self.authorize(conn, req, backend, username, ref) is True)

    def _binding(self, conn, req, backend, username, ref):
        if not self._policy(conn, req, backend, username, ref):
            return False
        row = _owner(conn, ref)
        if row is None or row[:4] != (username, backend, req.customer_id, req.service_type):
            return False
        acct = _account(conn, username)
        if req.action == "create":
            return row[4:6] == (req.operation_id, "RESERVED") and acct == (
                0, req.service_type, "v2ray", _RESERVED)
        if row[5] != "ACTIVE" or acct not in (
                (0, req.service_type, "v2ray", _ACTIVE),
                (0, req.service_type, "v2ray", _INACTIVE)):
            return False
        local = conn.execute("SELECT expire_date,data_limit FROM ssh_accounts WHERE username=?", (username,)).fetchone()
        try:
            expected_date = self._date(row[6]) if row[6] else "نامحدود"
        except (ValueError, OverflowError, OSError):
            return False
        if local is None or tuple(local) != (expected_date, row[7]):
            return False
        return (row[6] if req.action == "renew" else row[7]) == req.expected_value

    def admit(self, conn, req, backend, username, ref):
        """Callback for execution.prepare; reserve in the same transaction."""
        if not conn.in_transaction:
            raise RuntimeError("transaction required")
        if not self._policy(conn, req, backend, username, ref):
            return False
        if req.action != "create":
            return self._binding(conn, req, backend, username, ref)
        if _owner(conn, ref) is not None or _account(conn, username) is not None:
            return False
        if conn.execute("SELECT 1 FROM retail_master_ownership WHERE username=?", (username,)).fetchone():
            return False
        conn.execute("""
            INSERT INTO ssh_accounts
            (username,password,expire_date,creation_date,users_limit,status,agent_id,
             conn_mode,service_type,hold_active)
            VALUES (?,'','','',0,?,0,'v2ray',?,0)
        """, (username, _RESERVED, req.service_type))
        conn.execute("""
            INSERT INTO retail_master_ownership
            (service_ref,username,backend_id,customer_id,service_type,first_operation_id,state)
            VALUES(?,?,?,?,?,?,'RESERVED')
        """, (ref, username, backend, req.customer_id, req.service_type, req.operation_id))
        return True

    def before_dispatch(self, conn, req, backend, username, ref):
        return self._binding(conn, req, backend, username, ref)

    def _subscription(self, payload):
        value = payload.get("subscription_url")
        if (type(value) is not str or not value or len(value) > 8192
                or any(ord(c) < 33 or ord(c) == 127 for c in value) or "\\" in value):
            raise ValueError("invalid subscription URL")
        if value.startswith("/") and not value.startswith("//"):
            value = self.base + value
        if _origin(value) not in self.origins:
            raise ValueError("subscription origin not approved")
        return value

    def _date(self, epoch):
        return datetime.fromtimestamp(epoch, self.zone).strftime("%Y-%m-%d")

    def persist_verified(self, conn, req, backend, username, ref, payload):
        """Finalizer callback; the enclosing transaction commits the journal."""
        if not conn.in_transaction:
            raise RuntimeError("transaction required")
        if not self._binding(conn, req, backend, username, ref):
            return False
        if payload.get("username") != username or payload.get("status") != "active":
            return False
        try:
            if "expire" not in payload or "data_limit" not in payload:
                return False
            expiry = _int(0 if payload["expire"] is None else payload["expire"])
            quota = _int(0 if payload["data_limit"] is None else payload["data_limit"])
            if quota > 100 * 1024**4 or (req.service_type == "v2ray" and (quota or not expiry)):
                return False
            if req.service_type == "v2ray_vol" and not quota:
                return False
            sub = self._subscription(payload)
            date = self._date(expiry) if expiry else "نامحدود"
            if req.action == "create":
                # Creation date is derived from the immutable saved intent,
                # not the wall clock on a delayed finalization attempt.
                raw = conn.execute("""SELECT intent_json FROM retail_marzban_execution
                                      WHERE operation_id=? AND customer_id=?""",
                                   (req.operation_id, req.customer_id)).fetchone()
                if raw is None:
                    return False
                import json
                intent = json.loads(raw[0])
                # Zero-expiry volume needs an explicit immutable anchor.
                anchor = conn.execute("""SELECT created_at FROM retail_core_operations
                                         WHERE operation_id=?""", (req.operation_id,)).fetchone()
                if expiry:
                    created = self._date(expiry - req.duration_days * 86400)
                else:
                    created = datetime.fromisoformat(anchor[0] + "+00:00").astimezone(self.zone).strftime("%Y-%m-%d")
                if expiry != intent["expire"] or quota != intent["quota_bytes"]:
                    return False
                cur = conn.execute("""
                    UPDATE ssh_accounts SET password='-',expire_date=?,creation_date=?,
                    users_limit=?,status=?,data_limit=?,sub_url=?,hold_active=0,
                    hold_deadline=NULL,hold_duration_days=NULL
                    WHERE username=? AND agent_id=0 AND service_type=? AND conn_mode='v2ray' AND status=?
                """, (date,created,req.users_limit or 0,_ACTIVE,quota,sub,username,req.service_type,_RESERVED))
            else:
                old = _owner(conn,ref)
                if (req.action == "renew" and (expiry != req.target_value or quota != old[7])
                        or req.action == "add_volume" and (quota != req.target_value or expiry != old[6])):
                    return False
                cur = conn.execute("""
                    UPDATE ssh_accounts SET expire_date=?,status=?,data_limit=?,sub_url=?
                    WHERE username=? AND agent_id=0 AND service_type=? AND conn_mode='v2ray'
                    AND status IN (?,?)
                """, (date,_ACTIVE,quota,sub,username,req.service_type,_ACTIVE,_INACTIVE))
            if cur.rowcount != 1:
                return False
            cur = conn.execute("""UPDATE retail_master_ownership
                                SET state='ACTIVE',expiry_epoch=?,quota_bytes=?
                                WHERE service_ref=? AND customer_id=? AND username=?""",
                               (expiry,quota,ref,req.customer_id,username))
            return cur.rowcount == 1
        except (ValueError, OverflowError, OSError):
            return False

    def prepare(self, conn, req, *, username, service_ref, anchor_epoch=None, inbound_tags=None):
        execution.prepare(conn,req,backend_id=self.backend_id,username=username,
                          service_ref=service_ref,admission=self.admit,
                          anchor_epoch=anchor_epoch,inbound_tags=inbound_tags)

    async def execute(self, conn, operation_id, customer_id, port):
        return await execution.execute(conn,operation_id,customer_id,port,
                                       before_dispatch=self.before_dispatch)

    async def finalize(self, conn, operation_id, customer_id, port):
        return await execution.finalize_verified(conn,operation_id,customer_id,port,
                                                 self.persist_verified)

    def owned_service(self, conn, customer_id, service_ref):
        """Metadata only; no subscription URL or credentials returned."""
        core._integer(customer_id,"customer_id")
        row = _owner(conn, execution._identifier(service_ref))
        if row is None or row[1] != self.backend_id or row[2] != customer_id or row[5] != "ACTIVE":
            return None
        acct = _account(conn,row[0])
        if acct not in ((0,row[3],"v2ray",_ACTIVE),(0,row[3],"v2ray",_INACTIVE)):
            return None
        return {"service_ref":service_ref,"service_type":row[3],
                "expiry_epoch":row[6],"quota_bytes":row[7],"status":acct[3]}
