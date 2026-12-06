import ast
import asyncio
import base64
import io
import json
import unittest
from pathlib import Path

import qrcode
from PIL import Image

from ssh_credential_ui import (
    SSHConnection,
    credential_fields_text,
    subscription_qr_png,
    napsternet_qr_png,
    ssh_connection_action_rows,
)


class TestSSHCredentialUI(unittest.TestCase):
    def test_credential_text_is_visible_escaped_and_ordered(self):
        rendered = credential_fields_text("host<&", "user", "p<&", 2252)
        self.assertIn("<code>host&lt;&amp;</code>", rendered)
        self.assertIn("<code>user</code>", rendered)
        self.assertIn("<code>p&lt;&amp;</code>", rendered)
        self.assertIn("<code>2252</code>", rendered)
        self.assertLess(rendered.index("سرور"), rendered.index("نام کاربری"))
        self.assertLess(rendered.index("نام کاربری"), rendered.index("رمز عبور"))

    def test_copy_buttons_retain_fields_and_do_not_copy_long_link(self):
        rows = ssh_connection_action_rows(
            "nevel-1362", "pass-secret", "n1.nvlsup.com", 2252,
            qr_callback="uact_niinv_nevel-1362",
            text_callback="uact_nitxtinv_nevel-1362",
        )
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][0].callback_data, "uact_niinv_nevel-1362")
        self.assertEqual(rows[0][1].callback_data, "uact_nitxtinv_nevel-1362")
        self.assertTrue(all(button.copy_text is None for button in rows[0]))
        self.assertEqual(
            [button.copy_text.text for row in rows[1:] for button in row],
            ["nevel-1362", "pass-secret", "n1.nvlsup.com", "2252"],
        )

    def test_oversized_copy_value_is_omitted(self):
        rows = ssh_connection_action_rows(
            "u", "x" * 257, "example.com", 22,
            qr_callback="q", text_callback="t",
        )
        values = [button.copy_text.text for row in rows[1:] for button in row]
        self.assertNotIn("x" * 257, values)
        self.assertEqual(values, ["u", "example.com", "22"])

    def test_qr_encodes_full_512_character_npvt_uri_as_png(self):
        link = "npvt-ssh://" + "A" * (512 - len("npvt-ssh://"))
        result = napsternet_qr_png(link)
        self.assertEqual(result.getvalue()[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(result.tell(), 0)
        image = Image.open(result)
        self.assertEqual(image.format, "PNG")
        self.assertEqual(image.size[0], image.size[1])
        self.assertGreater(image.width, 200)

        expected = qrcode.QRCode(
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=4,
        )
        expected.add_data(link, optimize=0)
        expected.make(fit=True)
        expected_buffer = io.BytesIO()
        expected.make_image(fill_color="black", back_color="white").save(
            expected_buffer, format="PNG"
        )
        self.assertEqual(result.getvalue(), expected_buffer.getvalue())

    def test_qr_rejects_non_npvt_payload(self):
        with self.assertRaises(ValueError):
            napsternet_qr_png("https://example.com")

    def test_shared_connection_serializes_legacy_exact_payload(self):
        for mode, host, port in (("direct", "example.com", 2252), ("tls", "tls.example.com", 2088)):
            with self.subTest(mode=mode):
                connection = SSHConnection(host, port, "fixture-user", "fixture-password",
                                           mode, 7300, True)
                link = connection.npv_uri()
                expected = {
                    "sshConfigType": "SSH-TLS" if mode == "tls" else "SSH-Direct",
                    "remarks": "fixture-user", "sshHost": host, "sshPort": port,
                    "sshUsername": "fixture-user", "sshPassword": "fixture-password",
                    "sni": host if mode == "tls" else "",
                    "tlsVersion": "DEFAULT" if mode == "tls" else "",
                    "httpProxy": "", "authenticateProxy": False,
                    "proxyUsername": "", "proxyPassword": "", "payload": "",
                    "dnsTTMode": "UDP", "dnsServer": "", "nameserver": "",
                    "publicKey": "", "udpgwPort": 7300, "udpgwTransparentDNS": True,
                }
                encoded = base64.b64encode(json.dumps(expected, separators=(",", ":")).encode()).decode()
                self.assertEqual(link, "npvt-ssh://" + encoded)
                self.assertNotIn("fixture-password", repr(connection))
                self.assertNotIn("fixture-user", repr(connection))

    def test_core_resolver_and_legacy_wrapper_use_current_routing(self):
        source = (Path(__file__).resolve().parents[1] / "bot_final_v49-2.py").read_text(encoding="utf-8")
        nodes = [node for node in ast.parse(source).body
                 if isinstance(node, ast.AsyncFunctionDef)
                 and node.name in ("_build_napsternet_connection", "_build_napsternet_link")]
        self.assertEqual(len(nodes), 2)
        settings = {"public_domain": "public.example.com", "dns_current_ip": "192.0.2.10",
                    "udpgw_port": "8510", "udpgw_transparent_dns": "0",
                    "tls_domain": "tls.example.com", "tls_port": "2088"}
        ports = []
        def port_lookup(host, fallback):
            ports.append((host, fallback))
            return 2252
        scope = {"asyncio": asyncio, "_db_get_setting": lambda k, d: settings.get(k, d),
                 "_db_get_host_service_port": port_lookup}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "<resolver>", "exec"), scope)
        resolve, link = scope["_build_napsternet_connection"], scope["_build_napsternet_link"]
        direct = asyncio.run(resolve("192.0.2.20", 22, "u", "p"))
        self.assertEqual((direct.host, direct.port, direct.udpgw_port, direct.udpgw_transparent_dns),
                         ("public.example.com", 2252, 8510, False))
        self.assertEqual(ports, [("192.0.2.10", 22)])
        self.assertEqual(asyncio.run(link("192.0.2.20", 22, "u", "p")), direct.npv_uri())
        tls = asyncio.run(resolve("192.0.2.20", 22, "u", "p", "tls"))
        self.assertEqual((tls.host, tls.port, tls.conn_mode), ("tls.example.com", 2088, "tls"))
        settings["public_domain"] = ""
        direct = asyncio.run(resolve("192.0.2.20", 22, "u", "p"))
        self.assertEqual(direct.host, "192.0.2.20")
        self.assertEqual(ports[-1], ("192.0.2.20", 22))

    def test_subscription_qr_preserves_legacy_bytes(self):
        link = "https://example.com/sub/fixture-token?x=1&y=2"
        expected = qrcode.QRCode(version=1, error_correction=qrcode.constants.ERROR_CORRECT_L,
                                 box_size=8, border=2)
        expected.add_data(link)
        expected.make(fit=True)
        buffer = io.BytesIO()
        expected.make_image(fill_color="black", back_color="white").save(buffer, format="PNG")
        actual = subscription_qr_png(link)
        self.assertEqual(actual.tell(), 0)
        self.assertEqual(actual.getvalue(), buffer.getvalue())
        # Exercise the actual legacy entrypoint without importing its runtime dependencies.
        source = (Path(__file__).resolve().parents[1] / "v2ray_engine.py").read_text(encoding="utf-8")
        node = next(n for n in ast.parse(source).body
                    if isinstance(n, ast.FunctionDef) and n.name == "generate_qr")
        scope = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<v2ray-qr>", "exec"), scope)
        self.assertEqual(scope["generate_qr"](link).getvalue(), buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
