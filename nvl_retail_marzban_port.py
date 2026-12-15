"""R01-B3: isolated authenticated Marzban HTTP port.

Not wired to production. Trusted Core config supplies credentials, backend
identity, approved URL and shared operation fences; never accept these from
the Telegram client. No redirect, no implicit retry, no raw error logging.
"""
from dataclasses import dataclass, field
import json
import re
from urllib.parse import urlsplit

import httpx

from marzban_admin import build_user_inbounds
from nvl_retail_marzban_execution import Observation
from nvl_retail_core_contract import MAX_INT

_USER = re.compile(r"[A-Za-z0-9_-]{3,32}", re.ASCII)
_BACKEND = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", re.ASCII)
_NOTE = re.compile(r"IP_LIMIT:[1-9][0-9]{0,18}", re.ASCII)
_MAX_QUOTA = 100 * 1024**4
_MAX_BODY = 2 * 1024**2


@dataclass(frozen=True)
class HttpResult:
    status: int | None
    payload: object = field(default=None, repr=False)


def _valid_int(value, maximum=MAX_INT):
    return type(value) is int and 0 <= value <= maximum


def _user_path(username):
    if type(username) is not str or _USER.fullmatch(username) is None:
        raise ValueError("invalid backend username")
    return f"/api/user/{username}"


def _base_url(value):
    if type(value) is not str or not value or any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise ValueError("invalid backend URL")
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment
            or "\\" in value or "%" in parts.netloc):
        raise ValueError("trusted HTTPS backend required")
    # Reject ambiguous encoded/relative path components.
    if "%" in parts.path or any(p in {".", ".."} for p in parts.path.split("/")):
        raise ValueError("invalid backend URL path")
    base = value.rstrip("/")
    if base.endswith("/api"):
        base = base[:-4]
    return base


async def _decode(response):
    """Bound memory and accept only JSON objects for the typed API."""
    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=65536):
        body.extend(chunk)
        if len(body) > _MAX_BODY:
            return None
    try:
        value = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        return None
    return value if type(value) is dict else None


class HttpxMarzbanTransport:
    """One authenticated request, fresh token, no retry even on 401.

    TLS verification remains enabled. No proxy environment or redirects.
    Token responses and HTTP bodies are never logged. A timeout is UNKNOWN.
    """

    def __init__(self, base_url, username, password, *, client_factory=None):
        self._base = _base_url(base_url)
        if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password:
            raise ValueError("backend credentials required")
        self._username = username
        self._password = password
        self._client_factory = client_factory or httpx.AsyncClient

    async def request(self, method, path, *, json_data=None):
        allowed = ((method == "GET" and path == "/api/inbounds")
                   or (method == "POST" and path == "/api/user")
                   or (method in {"GET", "PUT"} and type(path) is str
                       and path.startswith("/api/user/")
                       and _USER.fullmatch(path[len("/api/user/"):]) is not None))
        if not allowed:
            raise ValueError("unsupported retail endpoint")
        timeout = httpx.Timeout(15.0)
        try:
            async with self._client_factory(
                timeout=timeout, trust_env=False, follow_redirects=False,
                transport=httpx.AsyncHTTPTransport(retries=0, trust_env=False),
            ) as session:
                async with session.stream(
                    "POST",
                    self._base + "/api/admin/token",
                    data={"username": self._username, "password": self._password,
                          "grant_type": "password", "scope": "", "client_id": "", "client_secret": ""},
                    headers={"Accept": "application/json"},
                    follow_redirects=False,
                ) as auth:
                    if auth.status_code != 200:
                        return HttpResult(None)
                    token_payload = await _decode(auth)
                token = token_payload.get("access_token") if token_payload else None
                if (type(token) is not str or not token or len(token) > 16384
                        or any(ord(c) < 33 or ord(c) > 126 for c in token)):
                    return HttpResult(None)
                async with session.stream(
                    method, self._base + path, json=json_data,
                    headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
                    follow_redirects=False,
                ) as response:
                    return HttpResult(response.status_code, await _decode(response))
        except Exception:
            return HttpResult(None)


class MarzbanRetailPort:
    """Concrete execution port. Use only under a trusted Core shared fence."""

    strict_create_verification=True

    def __init__(self, backend_id, transport):
        if type(backend_id) is not str or _BACKEND.fullmatch(backend_id) is None:
            raise ValueError("invalid backend identifier")
        self._backend_id = backend_id
        self._transport = transport
        self.last_create_reason=None
        self.last_create_inbounds=None

    @property
    def backend_id(self):
        return self._backend_id

    async def _request(self, method, path, *, json_data=None):
        try:
            result = await self._transport.request(method, path, json_data=json_data)
        except Exception:
            return HttpResult(None)
        return result if type(result) is HttpResult else HttpResult(None)

    async def read(self, username):
        result = await self._request("GET", _user_path(username))
        if result.status == 200 and type(result.payload) is dict and result.payload.get("username") == username:
            return Observation("PRESENT", result.payload)
        # Conservative Marzban-specific 404 contract; a generic reverse proxy
        # 404 or login failure is never absence. Confirm against production
        # Marzban version before enabling any writes.
        if (result.status == 404 and type(result.payload) is dict
                and result.payload == {"detail": "User not found"}):
            return Observation("ABSENT")
        return Observation("UNKNOWN")

    async def list_inbounds(self):
        found=await self._request("GET","/api/inbounds")
        if found.status!=200 or type(found.payload) is not dict:
            raise RuntimeError("inbound catalog unavailable")
        from marzban_admin import flatten_marzban_inbounds
        grouped={}
        for row in flatten_marzban_inbounds(found.payload):
            grouped.setdefault(row["tag"],set()).add(row["protocol"])
        return {tag:next(iter(protocols)) for tag,protocols in grouped.items()
                if len(protocols)==1 and tag.strip()==tag and 0<len(tag)<=256
                and not any(ord(c)<32 or ord(c)==127 for c in tag)}

    async def create(self, username, *, data_limit_bytes, expire, selected_inbound_tags,
                     reset_strategy, status, note):
        self.last_create_reason=None
        self.last_create_inbounds=None
        _user_path(username)
        if not _valid_int(data_limit_bytes, _MAX_QUOTA) or not _valid_int(expire):
            raise ValueError("invalid create limits")
        if reset_strategy != "no_reset" or status != "active":
            raise ValueError("unsupported create policy")
        if type(note) is not str or (note and _NOTE.fullmatch(note) is None):
            raise ValueError("invalid create note")
        if (data_limit_bytes == 0 and (not note or expire == 0)
                or data_limit_bytes > 0 and note):
            raise ValueError("invalid service combination")
        if (type(selected_inbound_tags) is not list or not selected_inbound_tags
                or any(type(t) is not str or not t or t.strip() != t
                       or len(t) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in t)
                       for t in selected_inbound_tags)
                or len(set(selected_inbound_tags)) != len(selected_inbound_tags)):
            raise ValueError("explicit inbound selection required")
        found = await self._request("GET", "/api/inbounds")
        if found.status != 200 or type(found.payload) is not dict:
            self.last_create_reason="INBOUND_UNAVAILABLE"
            return False
        # Reject ambiguous tags advertised for different protocols.
        from marzban_admin import flatten_marzban_inbounds
        rows = flatten_marzban_inbounds(found.payload)
        for tag in selected_inbound_tags:
            if len({r["protocol"] for r in rows if r["tag"] == tag}) != 1:
                self.last_create_reason="INBOUND_MISMATCH"
                return False
        try:
            inbounds = build_user_inbounds(found.payload, selected_inbound_tags)
        except ValueError:
            self.last_create_reason="INBOUND_MISMATCH"
            return False
        payload = dict(username=username, proxies={p: {} for p in inbounds},
                       inbounds=inbounds, data_limit=data_limit_bytes, expire=expire,
                       status=status, data_limit_reset_strategy=reset_strategy, note=note)
        result = await self._request("POST", "/api/user", json_data=payload)
        accepted=(result.status in {200,201} and type(result.payload) is dict
                  and result.payload.get("username")==username)
        if not accepted:
            self.last_create_reason=("CREATE_REJECTED" if result.status in {400,401,403,409,422}
                                     else "BACKEND_UNCERTAIN")
            return False
        self.last_create_inbounds=inbounds
        # Exact protocol mapping is verified against the actual POST intent.
        from nvl_retail_marzban_verification import protocols_match
        if not protocols_match(result.payload,inbounds):
            self.last_create_reason="PROTOCOL_MISMATCH"
            return False
        return True

    async def modify(self, username, **changes):
        path = _user_path(username)
        if set(changes) == {"expire"}:
            valid = _valid_int(changes["expire"]) and changes["expire"] > 0
        elif set(changes) == {"data_limit"}:
            valid = _valid_int(changes["data_limit"], _MAX_QUOTA) and changes["data_limit"] > 0
        else:
            valid = False
        if not valid:
            raise ValueError("unsupported absolute change")
        result = await self._request("PUT", path, json_data=changes)
        return (result.status == 200 and type(result.payload) is dict
                and result.payload.get("username") == username)

    async def set_status(self, username, status):
        if status not in ("active","disabled"):
            raise ValueError("unsupported status")
        result=await self._request("PUT",_user_path(username),json_data={"status":status})
        return (result.status==200 and type(result.payload) is dict
                and result.payload.get("username")==username
                and result.payload.get("status")==status)
