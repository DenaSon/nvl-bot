from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from marzban_node_bootstrap import (NodeBootstrapBusy, NodeBootstrapError, NodeBootstrapSession,
    MANAGED_MARKER_CHECK, inspect_managed_container)
from marzban_node_xray_core import target_version, archive_for_architecture, executable_path, assets_path, INSTALL_SCRIPT, INSTALL_SCRIPT_PATH
from server_migration.ssh import ParamikoRemoteExecutor


APP_NAME = "marzban-node"
APP_DIR = "/opt/marzban-node"
DATA_DIR = "/var/lib/marzban-node"
COMPOSE_PATH = f"{APP_DIR}/docker-compose.yml"
CERT_PATH = f"{DATA_DIR}/cert.pem"
MANAGED_MARKER = f"{DATA_DIR}/.nvl-managed"
IMAGE = "gozargah/marzban-node:latest"
IMAGE_ENV = "NVL_MARZBAN_NODE_IMAGE"


def target_image():
    value = os.environ.get(IMAGE_ENV, IMAGE)
    if not re.fullmatch(r"gozargah/marzban-node(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}|@sha256:[a-f0-9]{64})", value):
        raise ValueError("invalid Marzban-node image reference")
    return value


class NodeInstallError(NodeBootstrapError):
    def __init__(self, stage: str, message: str, *, exit_code=None, signals=()):
        super().__init__(message)
        self.stage = str(stage)
        self.exit_code = exit_code
        self.signals = tuple(signals)


@dataclass(frozen=True)
class NodeInstallReport:
    node_id: int
    host: str
    ssh_port: int
    service_port: int
    api_port: int
    success: bool
    stage: str
    docker_installed_now: bool = False
    docker_version: str = ""
    compose_version: str = ""
    container_running: bool = False
    service_port_listening: bool = False
    api_port_listening: bool = False
    image_id: str = ""
    xray_core_version: str = ""
    xray_core_executable: str = ""
    managed_retry: bool = False
    observed_at: str = ""
    error: str = ""
    connection: NodeConnectionReport | None = None
    diagnostic_codes: tuple[str, ...] = ()
    listeners_rechecked: bool = False
    exit_code: int | None = None
    error_signals: tuple[str, ...] = ()
    attempt_id: int | None = None
    history_saved: bool = False

    def to_dict(self) -> dict[str, Any]:
        # Certificate and SSH password are intentionally absent.
        return asdict(self)


@dataclass(frozen=True)
class NodeConnectionReport:
    status: str = "unknown"
    xray: str = ""
    reason: str = "PENDING"
    reconnect_attempts: int = 0

    @property
    def connected(self) -> bool:
        return self.status == "connected" and self.reason == "CONNECTED"


# Only fixed evidence labels and bounded numeric error codes are persisted.
# Never copy raw remote logs, API response bodies, certificates or passwords.
_SCRIPT_SIGNALS = frozenset({
    "XRAY_INVALID_VERSION", "XRAY_UNSUPPORTED_ARCHIVE", "XRAY_ARCHIVE_DOWNLOAD_FAILED",
    "XRAY_DIGEST_DOWNLOAD_FAILED", "XRAY_DIGEST_INVALID", "XRAY_DIGEST_MISMATCH",
    "XRAY_ARCHIVE_MEMBER_INVALID", "XRAY_BINARY_VERSION_MISMATCH",
    "XRAY_EXISTING_BINARY_MISMATCH", "XRAY_EXISTING_ASSETS_MISMATCH",
})
_ERROR_PATTERNS = (
    ("DNS_RESOLUTION_FAILED", ("could not resolve", "temporary failure in name resolution", "name or service not known")),
    ("CONNECTION_REFUSED", ("connection refused",)),
    ("NETWORK_UNREACHABLE", ("network is unreachable", "no route to host")),
    ("TIMEOUT", ("timed out", "timeout", "time-out")),
    ("SSH_AUTH_FAILED", ("authentication failed", "authenticationexception", "permission denied (publickey")),
    ("SSH_HOST_KEY_MISMATCH", ("host key mismatch", "fingerprint mismatch", "host key fingerprint")),
    ("TLS_CERTIFICATE_FAILED", ("certificate verify failed", "bad certificate", "ssl certificate problem")),
    ("TLS_HANDSHAKE_FAILED", ("tls handshake", "ssl error")),
    ("DISK_FULL", ("no space left on device",)),
    ("PERMISSION_DENIED", ("permission denied", "operation not permitted")),
    ("EXEC_FORMAT_ERROR", ("exec format error", "wrong architecture")),
    ("EXECUTABLE_MISSING", ("executable file not found", "command not found", "no such file or directory")),
    ("PORT_CONFLICT", ("address already in use", "bind: address", "ports are occupied")),
    ("GEOIP_ERROR", ("geoip.dat", "failed to load geoip")),
    ("GEOSITE_ERROR", ("geosite.dat", "failed to load geosite")),
    ("XRAY_CONFIG_ERROR", ("failed to load config", "failed to parse", "invalid config", "unknown field")),
    ("XRAY_START_FAILED", ("failed to start xray", "failed to start core", "failed to restart xray")),
    ("XRAY_VERSION_MISMATCH", ("version mismatch", "does not match pinned target")),
    ("IMAGE_PULL_FAILED", ("manifest unknown", "pull access denied", "no matching manifest")),
    ("DOCKER_DAEMON_UNAVAILABLE", ("cannot connect to the docker daemon",)),
    ("UNMANAGED_INSTALL", ("refusing to overwrite", "unverified existing container")),
    ("CERTIFICATE_MISMATCH", ("existing certificate differs", "invalid pem")),
)


def error_signals(text):
    """Extract evidence without retaining arbitrary user/backend text."""
    text=str(text or "")[-32000:]
    low=text.lower()
    codes=[code for code, patterns in _ERROR_PATTERNS if any(p in low for p in patterns)]
    codes.extend(sorted(set(re.findall(r"\bXRAY_[A-Z_]+\b",text)) & _SCRIPT_SIGNALS))
    codes.extend("CURL_EXIT_"+x for x in re.findall(r"curl:\s*\((\d{1,2})\)",text))
    codes.extend("HTTP_"+x for x in re.findall(r"(?:returned error:\s*|HTTP(?:/\d(?:\.\d)?)?\s+|status(?: code)?[:=]\s*)([45]\d\d)\b",text,re.I))
    return tuple(dict.fromkeys(codes))[:24]


_CONNECTING = set()


def _matches_destination(node, expected):
    if expected is None:
        return True
    try:
        return (str(node.get("address") or "").rstrip(".").casefold()
                == str(expected[0]).rstrip(".").casefold()
                and int(node.get("port")) == int(expected[1])
                and int(node.get("api_port")) == int(expected[2]))
    except (TypeError, ValueError):
        return False


def _panel_reason(node):
    # Classify only; never persist or publish arbitrary backend error bodies.
    message = str(node.get("message") or "").lower()
    if any(s in message for s in ("address already in use", "bind: address")):
        return "PORT_CONFLICT"
    if any(s in message for s in ("geoip.dat", "geosite.dat", "failed to load geosite", "failed to load geoip")):
        return "XRAY_ASSETS_ERROR"
    if any(s in message for s in ("certificate", "ssl", "tls", "handshake")):
        return "TLS_ERROR"
    if any(s in message for s in ("connection refused", "timed out", "timeout", "no route", "unreachable")):
        return "NETWORK_ERROR"
    if any(s in message for s in ("xray", "config", "failed to start", "failed to restart")):
        return "XRAY_ERROR"
    return "PANEL_ERROR"


async def verify_node_connection(service, node_id, *, expected=None, timeout=120, interval=2, force_reconnect=False):
    """Bounded panel verification; no install, enable, address or firewall writes."""
    if node_id in _CONNECTING:
        return NodeConnectionReport(reason="BUSY")
    _CONNECTING.add(node_id)
    deadline = time.monotonic() + max(0.01, float(timeout))
    attempts = 0
    last_status = "unknown"
    last_xray = ""
    last_reason = "PANEL_UNAVAILABLE"
    last_panel_error = None
    accepted = False
    retry_at = None

    async def call(fn):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, None
        try:
            return await asyncio.wait_for(fn(node_id), timeout=min(15, remaining))
        except Exception:
            return False, None

    try:
        while time.monotonic() < deadline:
            ok, node = await call(service.get_node)
            if ok and isinstance(node, dict):
                if not _matches_destination(node, expected):
                    return NodeConnectionReport(reason="DESTINATION_CHANGED", reconnect_attempts=attempts)
                last_status = str(node.get("status") or "unknown").lower()
                last_xray = str(node.get("xray_version") or "")[:80]
                if last_status == "disabled":
                    return NodeConnectionReport(last_status, last_xray, "DISABLED", attempts)
                if last_status == "connected" and not (force_reconnect and attempts == 0):
                    reason = "RECONNECT_FAILED" if force_reconnect and attempts and not accepted else "CONNECTED"
                    return NodeConnectionReport(last_status, last_xray, reason, attempts)
                if last_status == "error":
                    last_reason = _panel_reason(node)
                    last_panel_error = last_reason
                else:
                    last_reason = "PENDING"
                # An accepted reconnect is not replayed while connecting.
                # Retry once only after the panel explicitly reports error.
                if attempts == 0 or (attempts == 1 and last_status == "error"
                        and retry_at is not None and time.monotonic() >= retry_at):
                    attempts += 1
                    accepted, _ = await call(service.reconnect_node)
                    retry_at = time.monotonic() + (30 if accepted else 5)
                    if not accepted:
                        last_reason = "RECONNECT_FAILED"
            else:
                last_reason = "PANEL_UNAVAILABLE"
            remaining = deadline - time.monotonic()
            if remaining > 0:
                await asyncio.sleep(min(max(0.01, float(interval)), remaining))
        if attempts and not accepted and last_reason == "PENDING":
            last_reason = "RECONNECT_FAILED"
        elif last_reason == "PENDING" and last_panel_error is not None:
            last_reason = last_panel_error
        return NodeConnectionReport(last_status, last_xray, last_reason, attempts)
    finally:
        _CONNECTING.discard(node_id)


def _remote_diagnostics(executor, session, connection):
    """Read-only post-connect probe; no raw logs or credentials in result."""
    codes = []
    ports = None
    running = None
    try:
        ports = _listener_ports(executor)
        if session.service_port not in ports:
            codes.append("SERVICE_NOT_LISTENING")
        if session.api_port not in ports:
            codes.append("XRAY_API_NOT_LISTENING" if connection.connected else "XRAY_API_PENDING")
    except Exception:
        codes.append("LISTENER_CHECK_FAILED")
    try:
        state = executor.run("docker inspect -f '{{.State.Running}} {{.RestartCount}}' marzban-node", timeout=20)
        values = state.stdout.strip().split()
        if state.exit_code != 0 or len(values) != 2 or values[0] not in {"true", "false"}:
            codes.append("CONTAINER_CHECK_FAILED")
        else:
            running = values[0] == "true"
            if not running:
                codes.append("CONTAINER_STOPPED")
            if int(values[1]) > 0:
                codes.append("CONTAINER_RESTARTED")
    except Exception:
        codes.append("CONTAINER_CHECK_FAILED")
    if not connection.connected or codes:
        try:
            logs = executor.run("docker logs --since 5m --tail 80 marzban-node", timeout=20)
            if logs.exit_code != 0:
                codes.append("LOG_CHECK_FAILED")
            else:
                raw = logs.stdout + "\n" + logs.stderr
                codes.extend(error_signals(raw))
                content = raw.lower()
                if any(s in content for s in ("certificate verify failed", "bad certificate", "tls handshake", "ssl error")):
                    codes.append("TLS_LOG_ERROR")
                if any(s in content for s in ("geoip.dat", "geosite.dat", "failed to load geosite", "failed to load geoip")):
                    codes.append("XRAY_ASSETS_ERROR")
                if any(s in content for s in ("failed to start xray", "failed to start core", "failed to load config", "failed to parse", "invalid config")):
                    codes.append("XRAY_LOG_ERROR")
                if any(s in content for s in ("address already in use", "bind: address")):
                    codes.append("PORT_CONFLICT")
        except Exception:
            codes.append("LOG_CHECK_FAILED")
    return ports, running, tuple(dict.fromkeys(codes))


def install_history_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS marzban_node_install_history (
        id INTEGER PRIMARY KEY,
        node_id INTEGER NOT NULL,
        host TEXT NOT NULL,
        ssh_port INTEGER,
        service_port INTEGER NOT NULL,
        api_port INTEGER NOT NULL,
        operation TEXT NOT NULL CHECK(operation IN ('preflight','install','move-preflight','move-install','reconnect')),
        state TEXT NOT NULL CHECK(state IN ('RUNNING','READY','FAILED','INCOMPLETE')),
        stage TEXT NOT NULL,
        evidence_json TEXT NOT NULL DEFAULT '{}',
        started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        finished_at TEXT
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS marzban_node_install_history_node
        ON marzban_node_install_history(node_id,id DESC)""")


def start_history(conn, *, node_id, host, ssh_port, service_port, api_port, operation):
    from marzban_node_bootstrap import normalize_host, normalize_port
    return conn.execute("""INSERT INTO marzban_node_install_history
        (node_id,host,ssh_port,service_port,api_port,operation,state,stage)
        VALUES(?,?,?,?,?,?,'RUNNING','started')""",
        (int(node_id),normalize_host(host),normalize_port(ssh_port) if ssh_port is not None else None,
         normalize_port(service_port),normalize_port(api_port),operation)).lastrowid


def _safe_version(value):
    value=str(value or "")
    return value if re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9.-]{1,24})?",value) else ""


def _safe_labels(values):
    allowed=set(_SCRIPT_SIGNALS) | {code for code,_ in _ERROR_PATTERNS} | {
        "SERVICE_NOT_LISTENING","XRAY_API_NOT_LISTENING","XRAY_API_PENDING",
        "LISTENER_CHECK_FAILED","CONTAINER_CHECK_FAILED","CONTAINER_STOPPED",
        "CONTAINER_RESTARTED","LOG_CHECK_FAILED","TLS_LOG_ERROR","XRAY_LOG_ERROR",
        "XRAY_ASSETS_ERROR","LISTENER_OWNERSHIP_UNVERIFIED","SSH_AUTH","ROOT_ACCESS",
        "SUPPORTED_OS","SUPPORTED_ARCH","DOCKER","DOCKER_COMPOSE","NODE_PORTS_DISTINCT",
        "SERVICE_PORT","XRAY_API_PORT","MARZBAN_NODE_EXISTING","UNKNOWN_ERROR",
        "PANEL_UNAVAILABLE","DESTINATION_CHANGED","CERTIFICATE_UNAVAILABLE",
        "INSTALL_EXCEPTION","PREFLIGHT_EXCEPTION","RECONNECT_EXCEPTION",
        "CONNECTED","PENDING","BUSY","DISABLED","TLS_ERROR","NETWORK_ERROR",
        "XRAY_ERROR","PANEL_ERROR","RECONNECT_FAILED",
    }
    return list(dict.fromkeys(x for x in values if isinstance(x,str) and (
        x in allowed or re.fullmatch(r"(?:CURL_EXIT_[0-9]{1,2}|HTTP_[45][0-9]{2})",x))))[:32]


def history_result(report):
    """Build a bounded allowlisted record, never serialize a whole report."""
    if isinstance(report,NodeInstallReport):
        connection=report.connection
        ready=report.success and report.container_running and report.service_port_listening
        if connection is not None:
            ready=ready and connection.connected and report.api_port_listening and report.listeners_rechecked
        state="READY" if ready else "FAILED" if not report.success else "INCOMPLETE"
        codes=_safe_labels((*report.error_signals,*report.diagnostic_codes,
                            *error_signals(report.error)))
        if not report.success and not codes:
            codes=["UNKNOWN_ERROR"]
        info={"codes":codes,"exit_code":report.exit_code if type(report.exit_code) is int else None,
              "xray":_safe_version(report.xray_core_version),"container_running":bool(report.container_running),
              "service_listening":bool(report.service_port_listening),"api_listening":bool(report.api_port_listening),
              "listeners_rechecked":bool(report.listeners_rechecked),"managed_retry":bool(report.managed_retry)}
        if connection is not None:
            info.update(connection_evidence(connection))
        return state,report.stage,info
    if isinstance(report,NodeConnectionReport):
        return ("READY" if report.connected else "INCOMPLETE"),"panel-connect",connection_evidence(report)
    # NodePreflightReport: only check codes, no remote messages or fingerprints.
    from marzban_node_bootstrap import NodePreflightReport
    if isinstance(report,NodePreflightReport):
        codes=_safe_labels([c.code for c in report.blockers]+list(error_signals(report.error)))
        return ("READY" if report.ready else "FAILED"),"preflight",{"codes":codes}
    raise TypeError("unsupported diagnostic report")


def connection_evidence(report):
    reasons=_safe_labels([report.reason])
    return {"panel_reason":reasons[0] if reasons else "UNKNOWN_ERROR",
            "panel_status":report.status if report.status in {"connected","connecting","error","disabled","unknown"} else "unknown",
            "panel_xray":_safe_version(report.xray),"reconnect_attempts":max(0,min(2,int(report.reconnect_attempts)))}


def finish_history(conn, attempt_id, report=None, *, failure_code=None, stage="exception"):
    if report is None:
        state,info="FAILED",{"codes":_safe_labels([failure_code]) or ["UNKNOWN_ERROR"]}
    else:
        state,stage,info=history_result(report)
    # Stage names originate from the installer, not the backend response.
    if not re.fullmatch(r"[a-z0-9-]{1,64}",stage):
        stage="unknown"
    changed=conn.execute("""UPDATE marzban_node_install_history
        SET state=?,stage=?,evidence_json=?,finished_at=CURRENT_TIMESTAMP
        WHERE id=? AND state='RUNNING'""",
        (state,stage,json.dumps(info,ensure_ascii=True,separators=(",",":")),int(attempt_id))).rowcount
    if changed!=1:
        raise RuntimeError("installation history record unavailable")


def recent_history(conn, node_id, limit=8):
    limit=max(1,min(20,int(limit)))
    rows=conn.execute("""SELECT id,host,ssh_port,service_port,api_port,operation,state,stage,
        evidence_json,started_at,finished_at FROM marzban_node_install_history
        WHERE node_id=? ORDER BY id DESC LIMIT ?""",(int(node_id),limit))
    keys=[col[0] for col in rows.description]
    result=[]
    for row in rows:
        item=dict(zip(keys,row))
        item["evidence"]=json.loads(item.pop("evidence_json"))
        result.append(item)
    return result


def _now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_certificate(certificate: str) -> str:
    value = str(certificate or "").strip()
    if (
        "-----BEGIN CERTIFICATE-----" not in value
        or "-----END CERTIFICATE-----" not in value
    ):
        raise ValueError("Marzban returned an invalid PEM client certificate")
    return value + "\n"


def _compose_text(service_port: int, api_port: int, *, xray_version: str, image: str = IMAGE) -> str:
    return (
        "services:\n"
        "  marzban-node:\n"
        "    container_name: marzban-node\n"
        f"    image: {image}\n"
        "    restart: always\n"
        "    network_mode: host\n"
        "    environment:\n"
        '      SSL_CLIENT_CERT_FILE: "/var/lib/marzban-node/cert.pem"\n'
        f'      SERVICE_PORT: "{int(service_port)}"\n'
        f'      XRAY_API_PORT: "{int(api_port)}"\n'
        '      SERVICE_PROTOCOL: "rest"\n'
        f'      XRAY_EXECUTABLE_PATH: "{executable_path(xray_version)}"\n'
        f'      XRAY_ASSETS_PATH: "{assets_path(xray_version)}"\n'
        "    volumes:\n"
        "      - /var/lib/marzban-node:/var/lib/marzban\n"
        "      - /var/lib/marzban-node:/var/lib/marzban-node\n"
    )


def _run(executor, command: str, *, stage: str, timeout: int = 60):
    result = executor.run(command, timeout=timeout)
    if result.exit_code != 0:
        detail = (result.stderr or result.stdout or "").strip()
        detail = detail[-1200:] if detail else f"exit code {result.exit_code}"
        raise NodeInstallError(stage, detail, exit_code=result.exit_code,
                               signals=error_signals(result.stderr + "\n" + result.stdout))
    return result


def _listener_ports(executor) -> tuple[int, ...]:
    result = _run(
        executor,
        "ss -H -ltn",
        stage="verify-listeners",
        timeout=20,
    )
    ports: set[int] = set()
    for raw_line in result.stdout.splitlines():
        fields = raw_line.split()
        if len(fields) < 4:
            continue
        match = re.search(r":(\d+)$", fields[3])
        if match:
            port = int(match.group(1))
            if 1 <= port <= 65535:
                ports.add(port)
    return tuple(sorted(ports))


def prepare_install(session: NodeBootstrapSession) -> None:
    if session.busy:
        raise NodeBootstrapBusy("Node bootstrap is busy")
    if session.last_report is None or not session.last_report.ready:
        raise NodeBootstrapError("successful Phase 6 preflight is required")
    if session.stage not in {
        "PREFLIGHT_COMPLETE",
        "INSTALL_FAILED",
        "REMOTE_INSTALL_COMPLETE",
    }:
        raise NodeBootstrapError(
            f"Phase 7 cannot start from stage {session.stage!r}"
        )
    session.scrub_secret()
    session.stage = "INSTALL_PASSWORD"
    session.started_at = time.time()


def set_install_password(session: NodeBootstrapSession, password: str) -> None:
    if session.busy:
        raise NodeBootstrapBusy("Node bootstrap is busy")
    if session.stage != "INSTALL_PASSWORD":
        raise NodeBootstrapError("SSH password is not expected for Phase 7")
    value = str(password or "")
    if not value or len(value) > 1024:
        raise ValueError("invalid SSH password")
    session.password = value
    session.stage = "INSTALL_READY"


def run_install(
    session: NodeBootstrapSession,
    *,
    certificate: str,
    executor_factory=ParamikoRemoteExecutor,
    verify_connection=None,
) -> NodeInstallReport:
    """Install/reconcile Marzban-node using the current official Docker contract.

    The SSH host key remains pinned to the fingerprint confirmed in Phase 6.
    This function never creates or modifies the Marzban Node API record itself.
    """
    if session.busy:
        raise NodeBootstrapBusy("Node bootstrap is busy")
    if session.stage != "INSTALL_READY":
        session.scrub_secret()
        raise NodeBootstrapError("Phase 7 install is not ready")
    if session.last_report is None or not session.last_report.ready:
        session.scrub_secret()
        raise NodeBootstrapError("successful Phase 6 preflight is required")
    if not session.host_key_sha256:
        session.scrub_secret()
        raise NodeBootstrapError("confirmed SSH host-key fingerprint is missing")

    session.busy = True
    executor = None
    stage = "certificate"
    docker_installed_now = False
    docker_version = ""
    compose_version = ""
    image_id = ""
    managed_retry = False
    xray_version = ""
    xray_archive = ""
    image = IMAGE

    try:
        cert = _validate_certificate(certificate)
        stage = "ssh-connect"
        credentials = session.credentials()
        executor = executor_factory(
            credentials,
            expected_host_key_sha256=session.host_key_sha256,
            command_timeout=60,
        )

        stage = "root-check"
        uid = _run(executor, "id -u", stage=stage, timeout=20).stdout.strip()
        if uid != "0":
            raise NodeInstallError(stage, f"remote uid is {uid!r}; root is required")

        stage = "xray-core-plan"
        xray_version = target_version()
        xray_archive = archive_for_architecture(session.last_report.architecture)
        image = target_image()

        stage = "ownership-check"
        ownership = _run(
            executor,
            (
                "if [ -e /opt/marzban-node ] || [ -e /var/lib/marzban-node ]; "
                "then if [ -f /var/lib/marzban-node/.nvl-managed ]; "
                "then echo nvl; else echo unmanaged; fi; else echo fresh; fi"
            ),
            stage=stage,
            timeout=20,
        ).stdout.strip()
        if ownership not in {"fresh", "nvl"}:
            raise NodeInstallError(stage, "existing Marzban-node files are not marked as NVL-managed; refusing to overwrite")
        managed_retry = ownership == "nvl"
        existing = None
        owned_ports = frozenset()
        docker_probe = executor.run("command -v docker", timeout=20)
        if docker_probe.exit_code == 0:
            existing = _run(executor, "docker ps -a --format '{{.Names}}'", stage=stage, timeout=20)
        existing_container = existing is not None and "marzban-node" in existing.stdout.split()
        if managed_retry and not existing_container and executor.run(MANAGED_MARKER_CHECK, timeout=20).exit_code != 0:
            raise NodeInstallError(stage, "existing NVL marker is invalid; refusing to overwrite")
        if existing_container:
            if not managed_retry or executor.run(MANAGED_MARKER_CHECK, timeout=20).exit_code != 0:
                raise NodeInstallError("existing-running-node", "unverified existing container; refusing mutation")
            info = inspect_managed_container(executor, session.service_port, session.api_port)
            if info is None:
                raise NodeInstallError("existing-running-node", "existing container configuration or ownership is unverified")
            existing_state, owned_ports = info

        stage = "port-recheck"
        before_ports = _listener_ports(executor)
        conflicts = [port for port in (session.service_port, session.api_port)
                     if port in before_ports and port not in owned_ports]
        if conflicts:
            raise NodeInstallError(stage, "required ports are occupied by an unverified process: "
                                   + ", ".join(str(port) for port in conflicts))

        if existing_container:
            stage = "existing-certificate"
            expected_hash = hashlib.sha256(cert.encode()).hexdigest()
            cert_result = _run(executor, "sha256sum /var/lib/marzban-node/cert.pem", stage=stage, timeout=20)
            if not cert_result.stdout.split() or cert_result.stdout.split()[0] != expected_hash:
                raise NodeInstallError(stage, "existing certificate differs; refusing automatic replacement")
            if existing_state == "stopped":
                stage = "resume-container"
                _run(executor, "docker start marzban-node", stage=stage, timeout=60)
                _run(executor, "for i in $(seq 1 30); do ss -H -ltn | awk '{print $4}' | "
                     f"grep -Eq ':{int(session.service_port)}$' && exit 0; sleep 1; done; exit 1",
                     stage="service-listener", timeout=45)
            # Keep the existing container/image/config. Do not pull, recreate or overwrite.
            stage = "existing-running-node"
            core = _run(executor, "docker exec marzban-node sh -c 'exec \"$XRAY_EXECUTABLE_PATH\" version'",
                        stage=stage, timeout=30).stdout.strip().splitlines()
            parts = core[0].split() if core else []
            if len(parts)<2 or parts[0]!="Xray":
                raise NodeInstallError(stage, "existing Xray core could not be verified")
            observed_version = parts[1]
            _run(executor, "docker exec marzban-node sh -c 'test -s \"${XRAY_ASSETS_PATH:-/usr/local/share/xray}/geoip.dat\" && "
                 "test -r \"${XRAY_ASSETS_PATH:-/usr/local/share/xray}/geoip.dat\" && "
                 "test -s \"${XRAY_ASSETS_PATH:-/usr/local/share/xray}/geosite.dat\" && "
                 "test -r \"${XRAY_ASSETS_PATH:-/usr/local/share/xray}/geosite.dat\"'",
                 stage="xray-assets-verify",timeout=30)
            running = _run(executor, "docker inspect -f '{{.State.Running}}' marzban-node",stage=stage,timeout=20)
            if running.stdout.strip().lower() != "true":
                raise NodeInstallError(stage, "existing container is not running")
            ports = _listener_ports(executor)
            if session.service_port not in ports:
                raise NodeInstallError("service-listener", "existing service is not listening; inspect container logs")
            info = inspect_managed_container(executor,session.service_port,session.api_port)
            if info is None or info[0]!="running" or session.service_port not in info[1]:
                raise NodeInstallError(stage, "existing service listener ownership is unverified")
            ports = tuple(info[1])
            running = "true"
            connection = None
            diagnostic_codes = ()
            listeners_rechecked = False
            if verify_connection is not None:
                # The established SSH transport can be used without retaining the session password.
                session.scrub_secret()
                try:
                    connection = verify_connection()
                    if not isinstance(connection, NodeConnectionReport):
                        raise TypeError("invalid connection result")
                except Exception:
                    connection = NodeConnectionReport(reason="PANEL_UNAVAILABLE")
                updated_ports, updated_running, diagnostic_codes = _remote_diagnostics(executor, session, connection)
                if updated_ports is not None:
                    ports = updated_ports
                    listeners_rechecked = True
                if updated_running is not None:
                    running = str(updated_running).lower()

            if listeners_rechecked:
                # Port ownership is checked again after the connection starts Xray.
                info = inspect_managed_container(executor,session.service_port,session.api_port)
                if info is None or info[0] != "running":
                    ports = ()
                    diagnostic_codes = (*diagnostic_codes, "LISTENER_CHECK_FAILED")
                    listeners_rechecked = False
                else:
                    ports = tuple(info[1])
            report = NodeInstallReport(node_id=session.node_id,host=session.host,
                ssh_port=session.ssh_port,service_port=session.service_port,api_port=session.api_port,
                success=True,stage="remote-install-complete",container_running=running == "true",
                service_port_listening=session.service_port in ports,api_port_listening=session.api_port in ports,
                xray_core_version=observed_version,managed_retry=True,observed_at=_now_text(),
                connection=connection,diagnostic_codes=diagnostic_codes,listeners_rechecked=listeners_rechecked)
            session.stage = "REMOTE_INSTALL_COMPLETE"
            session.started_at = time.time()
            return report

        stage = "prerequisites"
        prereq_probe = executor.run(
            "command -v curl >/dev/null && "
            "command -v unzip >/dev/null && "
            "command -v sha256sum >/dev/null && "
            "dpkg -s ca-certificates >/dev/null 2>&1",
            timeout=20,
        )
        if prereq_probe.exit_code != 0:
            _run(
                executor,
                (
                    "apt-get update -qq && "
                    "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
                    "ca-certificates curl unzip"
                ),
                stage=stage,
                timeout=300,
            )

        stage = "docker"
        docker_probe = executor.run("command -v docker", timeout=20)
        if docker_probe.exit_code != 0:
            _run(
                executor,
                (
                    "rm -f /tmp/nvl-get-docker.sh && "
                    "curl -fsSL https://get.docker.com -o /tmp/nvl-get-docker.sh && "
                    "sh /tmp/nvl-get-docker.sh && "
                    "rm -f /tmp/nvl-get-docker.sh"
                ),
                stage=stage,
                timeout=600,
            )
            docker_installed_now = True

        _run(
            executor,
            "systemctl enable --now docker",
            stage="docker-service",
            timeout=120,
        )
        docker_version = _run(
            executor,
            "docker --version",
            stage="docker-version",
            timeout=20,
        ).stdout.strip()

        stage = "compose"
        compose_probe = executor.run("docker compose version", timeout=30)
        if compose_probe.exit_code != 0:
            _run(
                executor,
                (
                    "apt-get update -qq && "
                    "(DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
                    "docker-compose-plugin || "
                    "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
                    "docker-compose-v2)"
                ),
                stage=stage,
                timeout=300,
            )
        compose_version = _run(
            executor,
            "docker compose version",
            stage="compose-version",
            timeout=30,
        ).stdout.strip()
        _run(
            executor,
            "docker info >/dev/null",
            stage="docker-daemon",
            timeout=60,
        )

        stage = "directories"
        _run(
            executor,
            (
                "install -d -m 755 /opt/marzban-node && "
                "install -d -m 700 /var/lib/marzban-node"
            ),
            stage=stage,
            timeout=30,
        )

        # Claim only the fresh directories that passed the unmanaged-install
        # guard above. Writing this marker first makes interrupted installs
        # safely retryable without ever adopting third-party files.
        executor.write_text(
            MANAGED_MARKER,
            "managed-by=NVL\ncomponent=marzban-node\n",
            mode=0o600,
        )

        # Stage the pinned core before Compose references it.
        stage = "xray-core-install"
        executor.write_text(
            INSTALL_SCRIPT_PATH, INSTALL_SCRIPT, mode=0o700,
        )
        _run(
            executor,
            f"/bin/sh {INSTALL_SCRIPT_PATH} {xray_version} {xray_archive}",
            stage=stage,
            timeout=540,
        )

        stage = "write-config"
        executor.write_text(
            CERT_PATH,
            cert,
            mode=0o600,
        )
        executor.write_text(
            COMPOSE_PATH,
            _compose_text(session.service_port, session.api_port, xray_version=xray_version, image=image),
            mode=0o600,
        )

        _run(
            executor,
            (
                "test -s /var/lib/marzban-node/cert.pem && "
                "grep -q -- '-----BEGIN CERTIFICATE-----' "
                "/var/lib/marzban-node/cert.pem"
            ),
            stage="certificate-verify",
            timeout=20,
        )
        _run(
            executor,
            "docker compose -f /opt/marzban-node/docker-compose.yml config -q",
            stage="compose-validate",
            timeout=30,
        )

        stage = "image-pull"
        _run(
            executor,
            "docker compose -f /opt/marzban-node/docker-compose.yml -p marzban-node pull",
            stage=stage,
            timeout=600,
        )

        stage = "container-start"
        _run(
            executor,
            (
                "docker compose -f /opt/marzban-node/docker-compose.yml "
                "-p marzban-node up -d --remove-orphans"
            ),
            stage=stage,
            timeout=180,
        )

        stage = "container-verify"
        running = _run(
            executor,
            "docker inspect -f '{{.State.Running}}' marzban-node",
            stage=stage,
            timeout=30,
        ).stdout.strip().lower()
        if running != "true":
            raise NodeInstallError(stage, "Marzban-node container is not running")

        stage = "xray-core-verify"
        core_path = executable_path(xray_version)
        core_out = _run(
            executor,
            f"docker exec marzban-node {core_path} version",
            stage=stage,
            timeout=30,
        ).stdout.strip().splitlines()
        first_line = core_out[0].split() if core_out else []
        if len(first_line) < 2 or first_line[:2] != ["Xray", xray_version]:
            raise NodeInstallError(stage, "node Xray version does not match pinned target")
        stage = "xray-assets-verify"
        _run(executor, "docker exec marzban-node sh -c 'test -s \"$XRAY_ASSETS_PATH/geoip.dat\" && "
             "test -r \"$XRAY_ASSETS_PATH/geoip.dat\" && test -s \"$XRAY_ASSETS_PATH/geosite.dat\" && "
             "test -r \"$XRAY_ASSETS_PATH/geosite.dat\"'", stage=stage, timeout=30)

        stage = "service-listener"
        wait_command = (
            "for i in $(seq 1 30); do "
            "ss -H -ltn | awk '{print $4}' | "
            f"grep -Eq ':{int(session.service_port)}$' && exit 0; "
            "sleep 1; done; exit 1"
        )
        _run(executor, wait_command, stage=stage, timeout=45)

        ports = _listener_ports(executor)
        info = inspect_managed_container(executor,session.service_port,session.api_port)
        if info is None or info[0]!="running" or session.service_port not in info[1]:
            raise NodeInstallError("service-listener", "new service listener ownership is unverified")
        ports = tuple(info[1])
        image_result = executor.run(
            f"docker image inspect {image} --format '{{{{.Id}}}}'",
            timeout=30,
        )
        if image_result.exit_code == 0:
            image_id = image_result.stdout.strip()

        connection = None
        diagnostic_codes = ()
        listeners_rechecked = False
        if verify_connection is not None:
            # The established SSH transport can be used without retaining the session password.
            session.scrub_secret()
            try:
                connection = verify_connection()
                if not isinstance(connection, NodeConnectionReport):
                    raise TypeError("invalid connection result")
            except Exception:
                connection = NodeConnectionReport(reason="PANEL_UNAVAILABLE")
            updated_ports, updated_running, diagnostic_codes = _remote_diagnostics(executor, session, connection)
            if updated_ports is not None:
                ports = updated_ports
                listeners_rechecked = True
            if updated_running is not None:
                running = str(updated_running).lower()

        if listeners_rechecked:
            info = inspect_managed_container(executor, session.service_port, session.api_port)
            if info is None or info[0] != "running":
                ports = ()
                listeners_rechecked = False
                diagnostic_codes = (*diagnostic_codes, "LISTENER_CHECK_FAILED")
            else:
                ports = tuple(info[1])
                if session.service_port not in ports or (connection.connected and session.api_port not in ports):
                    diagnostic_codes = (*diagnostic_codes, "LISTENER_OWNERSHIP_UNVERIFIED")

        report = NodeInstallReport(
            node_id=session.node_id,
            host=session.host,
            ssh_port=session.ssh_port,
            service_port=session.service_port,
            api_port=session.api_port,
            success=True,
            stage="remote-install-complete",
            docker_installed_now=docker_installed_now,
            docker_version=docker_version,
            compose_version=compose_version,
            container_running=running == "true",
            service_port_listening=session.service_port in ports,
            api_port_listening=session.api_port in ports,
            image_id=image_id,
            xray_core_version=xray_version,
            xray_core_executable=executable_path(xray_version),
            managed_retry=managed_retry,
            observed_at=_now_text(),
            connection=connection,
            diagnostic_codes=diagnostic_codes,
            listeners_rechecked=listeners_rechecked,
        )
        session.stage = "REMOTE_INSTALL_COMPLETE"
        session.started_at = time.time()
        return report

    except Exception as exc:
        if isinstance(exc, NodeInstallError):
            failed_stage = exc.stage
            error_text = str(exc)
        else:
            failed_stage = stage
            error_text = f"{type(exc).__name__}: {exc}"
        failure_codes = ()
        if executor is not None and failed_stage in {"container-start","container-verify","xray-core-verify","xray-assets-verify","service-listener","existing-running-node","resume-container"}:
            _, _, failure_codes = _remote_diagnostics(executor, session, NodeConnectionReport(reason="INSTALL_FAILED"))
        session.stage = "INSTALL_FAILED"
        session.started_at = time.time()
        return NodeInstallReport(
            node_id=session.node_id,
            host=session.host,
            ssh_port=session.ssh_port,
            service_port=session.service_port,
            api_port=session.api_port,
            success=False,
            stage=failed_stage,
            docker_installed_now=docker_installed_now,
            docker_version=docker_version,
            compose_version=compose_version,
            image_id=image_id,
            managed_retry=managed_retry,
            observed_at=_now_text(),
            error=error_text.replace(session.password or '\x00', '[REDACTED]')[-1600:],
            exit_code=getattr(exc,"exit_code",None),
            error_signals=tuple(dict.fromkeys((*getattr(exc,"signals",()), *error_signals(error_text)))),
            xray_core_version=xray_version,
            diagnostic_codes=failure_codes,
        )
    finally:
        session.scrub_secret()
        session.busy = False
        if executor is not None:
            try:
                executor.close()
            except Exception:
                pass
