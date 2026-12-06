"""Shared in-memory connection presentation and QR helpers for NVL.

No credentials or QR payloads are written to disk or sent to third-party services.
"""
import base64
import io
import json
from dataclasses import dataclass
from html import escape

import qrcode
from telegram import CopyTextButton, InlineKeyboardButton


@dataclass(frozen=True, repr=False)
class SSHConnection:
    """Resolved Core connection fields; contains credentials, never log or persist it.

    The caller must resolve routing and verify ownership before constructing or
    delivering this value. This module has no database or network access.
    """
    host: str
    port: int
    username: str
    password: str
    conn_mode: str
    udpgw_port: int
    udpgw_transparent_dns: bool

    def npv_uri(self) -> str:
        tls = self.conn_mode == "tls"
        cfg = {
            "sshConfigType": "SSH-TLS" if tls else "SSH-Direct",
            "remarks": self.username,
            "sshHost": self.host,
            "sshPort": int(self.port),
            "sshUsername": self.username,
            "sshPassword": self.password,
            "sni": self.host if tls else "",
            "tlsVersion": "DEFAULT" if tls else "",
            "httpProxy": "",
            "authenticateProxy": False,
            "proxyUsername": "",
            "proxyPassword": "",
            "payload": "",
            "dnsTTMode": "UDP",
            "dnsServer": "",
            "nameserver": "",
            "publicKey": "",
            "udpgwPort": int(self.udpgw_port),
            "udpgwTransparentDNS": self.udpgw_transparent_dns,
        }
        code = base64.b64encode(json.dumps(cfg, separators=(",", ":")).encode()).decode()
        return f"npvt-ssh://{code}"


@dataclass(frozen=True, repr=False)
class SSHDelivery:
    """Verified private invoice and its resolved connection; never persist."""
    invoice: str
    connection: SSHConnection


def credential_fields_text(host: str, username: str, password: str, port) -> str:
    """Keep visible credentials available as selectable text alongside copy buttons."""
    return (
        f"🌐 <b>سرور:</b> <code>{escape(str(host))}</code>\n"
        f"👤 <b>نام کاربری:</b> <code>{escape(str(username))}</code>\n"
        f"🔑 <b>رمز عبور:</b> <code>{escape(str(password))}</code>\n"
        f"🔌 <b>پورت:</b> <code>{escape(str(port))}</code>"
    )


def _copy_button(label: str, value) -> InlineKeyboardButton | None:
    """Telegram CopyTextButton supports only 1–256 characters."""
    value = str(value) if value is not None else ""
    if not 1 <= len(value) <= 256:
        return None
    return InlineKeyboardButton(label, copy_text=CopyTextButton(text=value))


def ssh_connection_action_rows(
    username: str,
    password: str,
    host: str,
    port,
    *,
    qr_callback: str,
    text_callback: str,
) -> list[list[InlineKeyboardButton]]:
    """Two link actions and copyable individual fields; never attempt a 512-char copy."""
    rows = [
        [
            InlineKeyboardButton("📱 نمایش QR اتصال", callback_data=qr_callback),
            InlineKeyboardButton("🔗 لینک متنی", callback_data=text_callback),
        ]
    ]
    for items in (
        [("👤 کپی نام کاربری", username), ("🔑 کپی رمز", password)],
        [("🌐 کپی سرور", host), ("🔌 کپی پورت", port)],
    ):
        buttons = [button for label, value in items if (button := _copy_button(label, value))]
        if buttons:
            rows.append(buttons)
    return rows


def _qr_png(payload: str, *, error_correction, border, version=None,
            optimize=0, filename=None) -> io.BytesIO:
    """Encode the full payload locally; no filesystem or external QR service."""
    qr = qrcode.QRCode(version=version, error_correction=error_correction,
                       box_size=8, border=border)
    qr.add_data(payload, optimize=optimize)
    qr.make(fit=True)
    buffer = io.BytesIO()
    qr.make_image(fill_color="black", back_color="white").save(buffer, format="PNG")
    if filename is not None:
        buffer.name = filename
    buffer.seek(0)
    return buffer


def napsternet_qr_png(link: str) -> io.BytesIO:
    """Encode the exact full npvt-ssh URI, including its scheme, in memory."""
    if not link.startswith("npvt-ssh://"):
        raise ValueError("Expected npvt-ssh URI")
    return _qr_png(link, error_correction=qrcode.constants.ERROR_CORRECT_M,
                   border=4, filename="nvl-ssh-connection.png")


def subscription_qr_png(link: str) -> io.BytesIO:
    """Encode the verified subscription URL, preserving legacy QR settings.

    Ownership and the trusted subscription origin are checked by Core callers,
    not by this presentation-only encoder.
    """
    return _qr_png(link, error_correction=qrcode.constants.ERROR_CORRECT_L,
                   border=2, version=1, optimize=20)
