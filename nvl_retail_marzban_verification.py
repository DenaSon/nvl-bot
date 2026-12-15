"""R01-B1: source-only Marzban request mapping and read-only verification.

No mutation, payment admission, ownership attestation or journal transition
is performed here. Field matches are evidence, not proof of provisioning.
The trusted Core worker must reserve the backend identity, pin its backend,
authorize ownership, acquire shared fences and reconcile before any write.
"""
from dataclasses import dataclass
import re

from nvl_retail_core_contract import OperationRequest, MAX_INT

_USERNAME = re.compile(r"[A-Za-z0-9_-]{3,32}", re.ASCII)
_MAX_QUOTA = 100 * 1024**4


def _username(value):
    if type(value) is not str or _USERNAME.fullmatch(value) is None:
        raise ValueError("invalid backend username")
    return value


def _integer(value, minimum=0, maximum=MAX_INT):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("invalid integer")
    return value


_SECONDS_PER_DAY = 86400


def extend_expiry(current_epoch, now_epoch, days):
    """Fixed 24-hour periods; preserve unused time on an active subscription."""
    _integer(current_epoch)
    _integer(now_epoch, 1)
    _integer(days, 1)
    return _integer(max(current_epoch, now_epoch) + days * _SECONDS_PER_DAY)


def remaining_days(expiry_epoch, now_epoch):
    """Display-only ceiling; zero means expired, None means unlimited."""
    _integer(expiry_epoch)
    _integer(now_epoch)
    if expiry_epoch == 0:
        return None
    return (max(0, expiry_epoch - now_epoch) + _SECONDS_PER_DAY - 1) // _SECONDS_PER_DAY


@dataclass(frozen=True)
class CreateIntent:
    """Fixed absolute values; persist these before making a POST."""
    username: str
    expire: int
    quota_bytes: int
    note: str
    inbound_tags: tuple[str, ...]

    def kwargs(self):
        return dict(data_limit_bytes=self.quota_bytes, expire=self.expire,
                    selected_inbound_tags=list(self.inbound_tags),
                    reset_strategy="no_reset", status="active", note=self.note)


def prepare_create(request: OperationRequest, *, reserved_username,
                   anchor_epoch, inbound_tags):
    """Use a trusted reservation, immutable clock anchor and explicit inbounds.

    No default/all-inbound fallback for public retail. Preserve the existing
    IP_LIMIT note format; remote ownership proof is a separate release gate.
    """
    if type(request) is not OperationRequest or request.action != "create":
        raise ValueError("expected create request")
    if request.service_type not in {"v2ray", "v2ray_vol"}:
        raise ValueError("unsupported service")
    username = _username(reserved_username)
    _integer(anchor_epoch, 1)
    if type(inbound_tags) not in (tuple, list) or not inbound_tags:
        raise ValueError("explicit inbound selection required")
    if any(type(tag) is not str or not tag or tag.strip() != tag
           or len(tag) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in tag)
           for tag in inbound_tags):
        raise ValueError("invalid inbound tag")
    if len(set(inbound_tags)) != len(inbound_tags):
        raise ValueError("duplicate inbound tags")
    expire = extend_expiry(0, anchor_epoch, request.duration_days) if request.duration_days else 0
    _integer(expire)
    quota = request.quota_bytes if request.service_type == "v2ray_vol" else 0
    _integer(quota, 0, _MAX_QUOTA)
    note = f"IP_LIMIT:{request.users_limit}" if request.service_type == "v2ray" else ""
    return CreateIntent(username, expire, quota, note, tuple(inbound_tags))


@dataclass(frozen=True)
class ChangeIntent:
    """Absolute value CAS candidate; no implicit enable/reset or increment."""
    username: str
    field: str
    expected: int
    target: int
    service_type: str

    def kwargs(self):
        return {self.field: self.target}


def prepare_change(request: OperationRequest, *, owned_username):
    """The supplied username must come from an authoritative Core owner mapping."""
    if type(request) is not OperationRequest:
        raise ValueError("expected operation request")
    if request.action == "renew" and request.service_type == "v2ray":
        field = "expire"
    elif request.action == "add_volume" and request.service_type == "v2ray_vol":
        field = "data_limit"
        _integer(request.target_value, 1, _MAX_QUOTA)
    else:
        raise ValueError("unsupported change")
    return ChangeIntent(_username(owned_username), field, request.expected_value,
                        request.target_value, request.service_type)


def _quota(payload):
    # Marzban may represent an unlimited quota as null or zero.
    if "data_limit" not in payload:
        return None
    val = payload["data_limit"]
    if val is None:
        return 0
    return val if type(val) is int and 0 <= val <= _MAX_QUOTA else None


def _expiry(payload):
    if "expire" not in payload:
        return None
    val = payload["expire"]
    if val is None:
        return 0
    return val if type(val) is int and 0 <= val <= MAX_INT else None


def _tags(payload):
    value = payload.get("inbounds")
    if type(value) is not dict or not value:
        return None
    result = []
    for group in value.values():
        if type(group) is not list or not group or any(type(tag) is not str or not tag for tag in group):
            return None
        result.extend(group)
    return frozenset(result) if len(result) == len(set(result)) else None


def protocols_match(payload, expected=None):
    """Require a valid protocol-to-inbound mapping and enabled proxy entries."""
    if type(payload) is not dict:
        return False
    groups=payload.get("inbounds")
    proxies=payload.get("proxies")
    if type(groups) is not dict or not groups or type(proxies) is not dict:
        return False
    if set(groups)!=set(proxies) or not set(groups)<={"vless","vmess","trojan","shadowsocks"}:
        return False
    if any(type(v) is not dict for v in proxies.values()) or _tags(payload) is None:
        return False
    return expected is None or (set(groups)==set(expected) and all(
        frozenset(groups[key])==frozenset(expected[key]) for key in groups))


def inspect_create(intent: CreateIntent, payload, *, require_proxies=False, expected_inbounds=None):
    """FIELD_MATCH is deliberately not SUCCEEDED or ownership evidence."""
    if type(payload) is not dict:
        return "UNKNOWN"
    if payload.get("username") != intent.username:
        return "MISMATCH"
    quota, expire, tags = _quota(payload), _expiry(payload), _tags(payload)
    if quota is None or expire is None or tags is None:
        return "UNKNOWN"
    if (quota != intent.quota_bytes or expire != intent.expire
            or tags != frozenset(intent.inbound_tags)
            or payload.get("status") != "active"
            or payload.get("data_limit_reset_strategy") != "no_reset"
            or payload.get("note") != intent.note):
        return "MISMATCH"
    if require_proxies and not protocols_match(payload,expected_inbounds):
        return "PROTOCOL_MISMATCH"
    if not isinstance(payload.get("subscription_url"), str) or not payload["subscription_url"].strip():
        return "UNKNOWN"
    return "FIELD_MATCH"


def inspect_change(intent: ChangeIntent, payload):
    if type(payload) is not dict:
        return "UNKNOWN"
    if payload.get("username") != intent.username:
        return "MISMATCH"
    quota = _quota(payload)
    if quota is None:
        return "UNKNOWN"
    if (intent.service_type == "v2ray" and quota != 0
            or intent.service_type == "v2ray_vol" and quota == 0):
        return "MISMATCH"
    if payload.get("status") not in {"active", "expired", "limited"}:
        # Never silently re-enable a disabled or on-hold service.
        return "MISMATCH"
    if intent.field == "data_limit" and payload.get("data_limit_reset_strategy") != "no_reset":
        return "MISMATCH"
    current = _expiry(payload) if intent.field == "expire" else quota
    if current is None:
        return "UNKNOWN"
    if current == intent.target:
        return "TARGET_MATCH"
    if current == intent.expected:
        return "EXPECTED_MATCH"
    return "MISMATCH"


async def inspect_backend(service, intent):
    """Adapt MarzbanAdminService.get_user without misclassifying failed reads.

    The legacy API returns (False, payload) for both 404 and other errors.
    Never treat that response as absent. Do not propagate raw backend details.
    """
    if type(intent) not in (CreateIntent, ChangeIntent):
        raise TypeError("invalid intent")
    try:
        ok, payload = await service.get_user(intent.username)
    except Exception:
        return "UNKNOWN"
    if ok is not True:
        return "UNKNOWN"
    if type(intent) is CreateIntent:
        return inspect_create(intent, payload)
    return inspect_change(intent, payload)
