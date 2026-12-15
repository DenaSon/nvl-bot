import asyncio
import hashlib
import json
import pathlib
import os
import tempfile
import subprocess
import zipfile
import shutil
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
import unittest

import marzban_node_bootstrap as bootstrap
import marzban_node_install as installer
from server_migration.models import CommandResult


VALID_CERT = """-----BEGIN CERTIFICATE-----
MIIBFAKECERTIFICATE
-----END CERTIFICATE-----
"""


class InstallFakeExecutor:
    def __init__(
        self,
        credentials,
        *,
        expected_host_key_sha256=None,
        command_timeout=None,
        ownership="fresh",
        docker_present=False,
        compose_present=False,
        fail_stage=None,
        existing_running=False,
        core_version="26.6.1",
        existing_verified=False,
        existing_stopped=False,
    ):
        self.credentials = credentials
        self.expected_host_key_sha256 = expected_host_key_sha256
        self.command_timeout = command_timeout
        self.ownership = ownership
        self.docker_present = docker_present
        self.compose_present = compose_present
        self.fail_stage = fail_stage
        self.existing_running = existing_running
        self.core_version = core_version
        self.existing_verified = existing_verified
        self.existing_stopped = existing_stopped
        if existing_running:
            self.docker_present=True
            self.started=not existing_stopped
        if not existing_running:
            self.started = False
        self.commands = []
        self.writes = {}
        self.closed = False

    def run(self, command, timeout=None):
        self.commands.append(command)

        def ok(stdout=""):
            return CommandResult(command=command, exit_code=0, stdout=stdout, stderr="")

        def bad(stderr="failed"):
            return CommandResult(command=command, exit_code=1, stdout="", stderr=stderr)

        if self.fail_stage and self.fail_stage in command:
            return bad("forced failure")

        if command == bootstrap.MANAGED_MARKER_CHECK:
            return ok() if self.existing_verified or (self.ownership=='nvl' and not self.existing_running) else bad()
        if command == bootstrap.MANAGED_INSPECT:
            if self.existing_running and not self.existing_verified:
                return bad()
            labels={"com.docker.compose.project":"marzban-node","com.docker.compose.service":"marzban-node"}
            env=["SERVICE_PORT=62050","XRAY_API_PORT=62051","SSL_CLIENT_CERT_FILE=/var/lib/marzban-node/cert.pem","SERVICE_PROTOCOL=rest"]
            return ok("|".join(json.dumps(x) for x in (labels,env,"host",self.started)))
        if command == bootstrap.MANAGED_TOP:
            return ok("PID\n123\n")
        if command == bootstrap.MANAGED_LISTENERS:
            return ok("\n".join(f'LISTEN 0 4096 0.0.0.0:{p} 0.0.0.0:* users:(("node",pid=123,fd=3))' for p in (62050,62051)))
        if command == "sha256sum /var/lib/marzban-node/cert.pem":
            return ok(hashlib.sha256(VALID_CERT.encode()).hexdigest()+"  cert.pem")
        if command == "docker start marzban-node":
            self.started=True
            return ok()
        if command.startswith("docker exec marzban-node sh -c"):
            return ok(f"Xray {self.core_version}\n")
        if command == "docker ps -a --format '{{.Names}}'":
            return ok("marzban-node\n" if self.existing_running else "")

        if command.startswith("docker exec marzban-node /var/lib/marzban-node/xray-core/"):
            return ok(f"Xray {self.core_version} (Xray, Penetrates Everything.)\n")

        if command == "id -u":
            return ok("0\n")

        if command.startswith("if [ -e /opt/marzban-node ]"):
            return ok(self.ownership + "\n")

        if command == "ss -H -ltn":
            ports = [22]
            if self.started:
                ports += [62050, 62051]
            return ok("\n".join(
                f"LISTEN 0 4096 0.0.0.0:{port} 0.0.0.0:*"
                for port in ports
            ))

        if command == "command -v curl":
            return ok("/usr/bin/curl\n")

        if command == "command -v docker":
            return ok("/usr/bin/docker\n") if self.docker_present else bad()

        if "https://get.docker.com" in command:
            self.docker_present = True
            self.compose_present = True
            return ok()

        if command == "systemctl enable --now docker":
            return ok()

        if command == "docker --version":
            return ok("Docker version 29.0.0\n")

        if command == "docker compose version":
            if self.compose_present or self.docker_present:
                self.compose_present = True
                return ok("Docker Compose version v2.40.0\n")
            return bad()

        if "docker-compose-plugin" in command or "docker-compose-v2" in command:
            self.compose_present = True
            return ok()

        if command == "docker info >/dev/null":
            return ok()

        if command.startswith("install -d -m 755 /opt/marzban-node"):
            return ok()

        if command.startswith("test -s /var/lib/marzban-node/cert.pem"):
            return ok()

        if command == "docker compose -f /opt/marzban-node/docker-compose.yml config -q":
            return ok()

        if command.endswith("-p marzban-node pull"):
            return ok()

        if "-p marzban-node up -d --remove-orphans" in command:
            self.started = True
            return ok()

        if command == "docker inspect -f '{{.State.Running}}' marzban-node":
            return ok("true\n")

        if command.startswith("for i in $(seq 1 30); do"):
            return ok()

        if command.startswith("docker image inspect gozargah/marzban-node:latest"):
            return ok("sha256:abc123\n")

        return ok()

    def write_text(self, remote_path, content, *, mode=0o600):
        self.writes[remote_path] = (content, mode)

    def close(self):
        self.closed = True


def install_ready_session(chat_id=500):
    report = bootstrap.NodePreflightReport(
        node_id=1,
        host="172.86.117.246",
        ssh_port=22,
        host_key_algorithm="ssh-ed25519",
        host_key_sha256="SHA256:pinned",
        os_id="ubuntu",
        os_version="24.04",
        os_pretty_name="Ubuntu 24.04.3 LTS",
        architecture="x86_64",
        service_port=62050,
        api_port=62051,
        ready=True,
    )
    session = bootstrap.NodeBootstrapSession(
        chat_id=chat_id,
        node_id=1,
        host="172.86.117.246",
        service_port=62050,
        api_port=62051,
        ssh_port=22,
        stage="PREFLIGHT_COMPLETE",
        host_key_algorithm="ssh-ed25519",
        host_key_sha256="SHA256:pinned",
        last_report=report,
    )
    installer.prepare_install(session)
    installer.set_install_password(session, "temporary-secret")
    return session


class NodeInstallSourceSafetyTests(unittest.TestCase):
    def test_phase7_never_recreates_marzban_node_or_mutates_firewall(self):
        source = pathlib.Path(installer.__file__).read_text(encoding="utf-8")
        self.assertNotIn("create_node(", source)
        self.assertNotIn("ufw ", source)
        self.assertNotIn("iptables", source)
        self.assertNotIn("nft ", source)

    def test_phase7_uses_current_official_container_contract(self):
        source = pathlib.Path(installer.__file__).read_text(encoding="utf-8")
        self.assertIn("gozargah/marzban-node:latest", source)
        self.assertIn("/var/lib/marzban-node/cert.pem", source)
        self.assertIn('SERVICE_PROTOCOL: "rest"', source)
        self.assertIn("https://get.docker.com", source)


class NodeInstallTests(unittest.TestCase):
    def test_fresh_install_matches_official_marzban_node_contract(self):
        session = install_ready_session()
        captured = {}

        def factory(credentials, **kwargs):
            executor = InstallFakeExecutor(credentials, **kwargs)
            captured["executor"] = executor
            return executor

        report = installer.run_install(
            session,
            certificate=VALID_CERT,
            executor_factory=factory,
        )

        self.assertTrue(report.success)
        self.assertTrue(report.container_running)
        self.assertTrue(report.service_port_listening)
        self.assertEqual(report.image_id, "sha256:abc123")
        self.assertEqual(report.xray_core_version, "26.6.1")
        self.assertEqual(report.xray_core_executable, "/var/lib/marzban-node/xray-core/xray-v26.6.1")
        self.assertTrue(report.docker_installed_now)
        self.assertEqual(session.stage, "REMOTE_INSTALL_COMPLETE")
        self.assertIsNone(session.password)
        executor = captured["executor"]
        self.assertTrue(executor.closed)
        self.assertEqual(executor.expected_host_key_sha256, "SHA256:pinned")

        cert, cert_mode = executor.writes[installer.CERT_PATH]
        compose, compose_mode = executor.writes[installer.COMPOSE_PATH]
        marker, marker_mode = executor.writes[installer.MANAGED_MARKER]

        self.assertEqual(cert_mode, 0o600)
        self.assertTrue(cert.endswith("\n"))
        self.assertIn("BEGIN CERTIFICATE", cert)
        self.assertEqual(compose_mode, 0o600)
        self.assertIn("image: gozargah/marzban-node:latest", compose)
        self.assertIn('SSL_CLIENT_CERT_FILE: "/var/lib/marzban-node/cert.pem"', compose)
        self.assertIn('SERVICE_PORT: "62050"', compose)
        self.assertIn('XRAY_API_PORT: "62051"', compose)
        self.assertIn('SERVICE_PROTOCOL: "rest"', compose)
        self.assertIn('XRAY_EXECUTABLE_PATH: "/var/lib/marzban-node/xray-core/xray-v26.6.1"', compose)
        self.assertIn('XRAY_ASSETS_PATH: "/var/lib/marzban-node/xray-core/assets-v26.6.1"', compose)
        install_script, install_mode = executor.writes[installer.INSTALL_SCRIPT_PATH]
        self.assertEqual(install_mode, 0o700)
        self.assertIn("sha256sum -c -", install_script)
        self.assertIn("Xray archive SHA256 verification failed", install_script)
        self.assertTrue(any("install-xray-core.sh 26.6.1 Xray-linux-64.zip" in c for c in executor.commands))
        self.assertIn("- /var/lib/marzban-node:/var/lib/marzban", compose)
        self.assertIn("- /var/lib/marzban-node:/var/lib/marzban-node", compose)
        self.assertEqual(marker_mode, 0o600)
        self.assertIn("managed-by=NVL", marker)

    def test_unmanaged_existing_install_is_fail_closed(self):
        session = install_ready_session()
        captured = {}

        def factory(credentials, **kwargs):
            executor = InstallFakeExecutor(
                credentials,
                ownership="unmanaged",
                **kwargs,
            )
            captured["executor"] = executor
            return executor

        report = installer.run_install(
            session,
            certificate=VALID_CERT,
            executor_factory=factory,
        )

        self.assertFalse(report.success)
        self.assertEqual(report.stage, "ownership-check")
        self.assertIn("refusing to overwrite", report.error)
        self.assertEqual(session.stage, "INSTALL_FAILED")
        self.assertIsNone(session.password)
        self.assertFalse(captured["executor"].writes)

    def test_nvl_managed_retry_is_allowed_and_idempotent(self):
        session = install_ready_session()
        captured = {}

        def factory(credentials, **kwargs):
            executor = InstallFakeExecutor(
                credentials,
                ownership="nvl",
                docker_present=True,
                compose_present=True,
                **kwargs,
            )
            captured["executor"] = executor
            return executor

        report = installer.run_install(
            session,
            certificate=VALID_CERT,
            executor_factory=factory,
        )

        self.assertTrue(report.success)
        self.assertTrue(report.managed_retry)
        self.assertFalse(report.docker_installed_now)
        self.assertNotIn(
            "https://get.docker.com",
            "\n".join(captured["executor"].commands),
        )

    def test_install_failure_is_stage_specific_and_scrubs_password(self):
        session = install_ready_session()

        def factory(credentials, **kwargs):
            return InstallFakeExecutor(
                credentials,
                fail_stage="-p marzban-node pull",
                **kwargs,
            )

        report = installer.run_install(
            session,
            certificate=VALID_CERT,
            executor_factory=factory,
        )

        self.assertFalse(report.success)
        self.assertEqual(report.stage, "image-pull")
        self.assertIn("forced failure", report.error)
        self.assertEqual(session.stage, "INSTALL_FAILED")
        self.assertIsNone(session.password)
        self.assertNotIn("temporary-secret", str(report.to_dict()))

    def test_invalid_certificate_is_safe_failure_and_scrubs_password(self):
        session = install_ready_session()

        report = installer.run_install(
            session,
            certificate="not-a-certificate",
            executor_factory=lambda *args, **kwargs: self.fail(
                "executor should not be created for invalid certificate"
            ),
        )

        self.assertFalse(report.success)
        self.assertEqual(report.stage, "certificate")
        self.assertIn("invalid PEM", report.error)
        self.assertIsNone(session.password)

    def test_run_install_precondition_race_scrubs_secret(self):
        session = install_ready_session()
        session.stage = "PREFLIGHT_COMPLETE"

        with self.assertRaises(bootstrap.NodeBootstrapError):
            installer.run_install(
                session,
                certificate=VALID_CERT,
                executor_factory=lambda *args, **kwargs: self.fail(
                    "executor must not start"
                ),
            )

        self.assertIsNone(session.password)

    def test_prepare_install_requires_successful_phase6(self):
        session = bootstrap.NodeBootstrapSession(
            chat_id=900,
            node_id=1,
            host="172.86.117.246",
            service_port=62050,
            api_port=62051,
            stage="PREFLIGHT_BLOCKED",
        )
        with self.assertRaises(bootstrap.NodeBootstrapError):
            installer.prepare_install(session)

    def test_install_fails_before_compose_if_xray_download_or_verification_fails(self):
        session = install_ready_session()
        captured = {}

        def factory(credentials, **kwargs):
            executor = InstallFakeExecutor(
                credentials, fail_stage="install-xray-core.sh", **kwargs
            )
            captured["executor"] = executor
            return executor

        report = installer.run_install(
            session, certificate=VALID_CERT, executor_factory=factory,
        )
        self.assertFalse(report.success)
        self.assertEqual(report.stage, "xray-core-install")
        self.assertNotIn(installer.COMPOSE_PATH, captured["executor"].writes)
        self.assertIsNone(session.password)

    def test_mismatched_running_xray_version_fails_closed(self):
        session = install_ready_session()
        report = installer.run_install(
            session,
            certificate=VALID_CERT,
            executor_factory=lambda credentials, **kwargs: InstallFakeExecutor(
                credentials, core_version="25.3.6", **kwargs
            ),
        )
        self.assertFalse(report.success)
        self.assertEqual(report.stage, "xray-core-verify")
        self.assertIn("does not match", report.error)

    def test_existing_running_node_is_not_implicitly_upgraded(self):
        session = install_ready_session()
        captured = {}

        def factory(credentials, **kwargs):
            executor = InstallFakeExecutor(
                credentials, ownership="nvl", existing_running=True, **kwargs,
            )
            captured["executor"] = executor
            return executor

        report = installer.run_install(
            session, certificate=VALID_CERT, executor_factory=factory,
        )
        self.assertFalse(report.success)
        self.assertEqual(report.stage, "existing-running-node")
        self.assertFalse(captured["executor"].writes)
        self.assertIsNone(session.password)



    def test_verified_existing_container_reused_without_writes_or_pull(self):
        for stopped in (False,True):
            with self.subTest(stopped=stopped):
                session=install_ready_session()
                captured=[]
                def factory(credentials,**kw):
                    ex=InstallFakeExecutor(credentials,ownership="nvl",existing_running=True,
                        existing_verified=True,existing_stopped=stopped,**kw)
                    captured.append(ex)
                    return ex
                report=installer.run_install(session,certificate=VALID_CERT,executor_factory=factory)
                self.assertTrue(report.success,report.error)
                self.assertTrue(report.managed_retry)
                self.assertFalse(captured[0].writes)
                self.assertFalse(any(" compose " in c and ("pull" in c or " up " in c) for c in captured[0].commands))
                self.assertEqual("docker start marzban-node" in captured[0].commands,stopped)

    def test_resumed_node_runs_shared_connection_verification(self):
        session=install_ready_session()
        seen=[]
        def factory(credentials,**kw):
            return InstallFakeExecutor(credentials,ownership="nvl",existing_running=True,
                existing_verified=True,existing_stopped=True,**kw)
        def verify():
            self.assertIsNone(session.password)
            seen.append(True)
            return installer.NodeConnectionReport("connected","26.6.1","CONNECTED",1)
        report=installer.run_install(session,certificate=VALID_CERT,executor_factory=factory,
            verify_connection=verify)
        self.assertTrue(report.success,report.error)
        self.assertTrue(report.connection.connected)
        self.assertTrue(report.listeners_rechecked)
        self.assertTrue(report.service_port_listening)
        self.assertEqual(seen,[True])

    def test_explicit_image_pin_is_validated(self):
        digest="gozargah/marzban-node@sha256:"+"a"*64
        with patch.dict("os.environ",{installer.IMAGE_ENV:digest}):
            self.assertEqual(installer.target_image(),digest)
            self.assertIn(digest,installer._compose_text(62050,62051,xray_version="26.6.1",image=installer.target_image()))
        with patch.dict("os.environ",{installer.IMAGE_ENV:"other/image:latest"}):
            with self.assertRaises(ValueError):
                installer.target_image()

class XrayBootstrapScriptTests(unittest.TestCase):
    @unittest.skipUnless(all(shutil.which(x) for x in ("unzip","sha256sum","awk","grep","sh")), "shell tools unavailable")
    def test_real_script_verifies_digest_assets_and_idempotent_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=pathlib.Path(tmp)
            archive=root/"fixture.zip"
            digest=root/"fixture.dgst"
            core=root/"core"
            bin_dir=root/"bin"
            bin_dir.mkdir()
            with zipfile.ZipFile(archive,"w") as z:
                z.writestr("xray","#!/bin/sh\nprintf 'Xray 26.6.1 (fixture)\\n'\n")
                z.writestr("geoip.dat",b"fixture-ip")
                z.writestr("geosite.dat",b"fixture-site")
            def update_digest():
                digest.write_text("SHA2-256= "+hashlib.sha256(archive.read_bytes()).hexdigest()+"\n")
            update_digest()
            curl=bin_dir/"curl"
            curl.write_text("""#!/bin/sh
set -eu
while [ "$1" != "--output" ]; do shift; done
case "$3" in *.dgst) cp "$FIXTURE_DIGEST" "$2";; *) cp "$FIXTURE_ARCHIVE" "$2";; esac
""")
            curl.chmod(0o755)
            script=root/"install.sh"
            script.write_text(installer.INSTALL_SCRIPT.replace("/var/lib/marzban-node/xray-core",str(core)))
            env=dict(os.environ,PATH=str(bin_dir)+os.pathsep+os.environ["PATH"],
                FIXTURE_ARCHIVE=str(archive),FIXTURE_DIGEST=str(digest))
            def run():
                return subprocess.run(["sh",str(script),"26.6.1","Xray-linux-64.zip"],
                    env=env,capture_output=True,text=True,timeout=10)
            result=run()
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual((core/"assets-v26.6.1"/"geoip.dat").read_bytes(),b"fixture-ip")
            self.assertEqual((core/"assets-v26.6.1"/"geosite.dat").read_bytes(),b"fixture-site")
            self.assertEqual(run().returncode,0)
            digest.write_text("SHA256= "+"0"*64+"\n")
            self.assertIn("XRAY_DIGEST_MISMATCH",run().stderr)
            update_digest()
            (core/"assets-v26.6.1"/"geoip.dat").write_bytes(b"changed")
            self.assertIn("XRAY_EXISTING_ASSETS_MISMATCH",run().stderr)
            self.assertFalse(list(core.glob(".stage.*")))


class NodeConnectionTests(unittest.IsolatedAsyncioTestCase):
    def node(self, status, **changes):
        return dict(address="172.86.117.246",port=62050,api_port=62051,
                    status=status, xray_version="26.6.1" if status=="connected" else "", **changes)

    async def test_waits_for_connected_after_one_reconnect(self):
        service=SimpleNamespace(get_node=AsyncMock(side_effect=[
            (True,self.node("connecting")),(True,self.node("connecting")),(True,self.node("connected"))]),
            reconnect_node=AsyncMock(return_value=(True,{})))
        report=await installer.verify_node_connection(service,1,timeout=1,interval=.01,
                    expected=("172.86.117.246",62050,62051))
        self.assertTrue(report.connected)
        self.assertEqual(report.reconnect_attempts,1)
        service.reconnect_node.assert_awaited_once_with(1)

    async def test_disabled_changed_and_already_connected_do_not_reconnect(self):
        for node, reason in [(self.node("disabled"),"DISABLED"),
            (dict(self.node("connecting"),port=62052),"DESTINATION_CHANGED"),
            (self.node("connected"),"CONNECTED")]:
            service=SimpleNamespace(get_node=AsyncMock(return_value=(True,node)),
                reconnect_node=AsyncMock())
            report=await installer.verify_node_connection(service,1,timeout=.1,
                expected=("172.86.117.246",62050,62051))
            self.assertEqual(report.reason,reason)
            service.reconnect_node.assert_not_awaited()

    async def test_explicit_manual_reconnect_still_runs_for_connected_node(self):
        service=SimpleNamespace(get_node=AsyncMock(return_value=(True,self.node("connected"))),
            reconnect_node=AsyncMock(return_value=(True,{})))
        report=await installer.verify_node_connection(service,1,timeout=.1,interval=.01,force_reconnect=True)
        self.assertTrue(report.connected)
        service.reconnect_node.assert_awaited_once_with(1)

    async def test_rejected_reconnect_not_reported_as_firewall(self):
        service=SimpleNamespace(get_node=AsyncMock(return_value=(True,self.node("connecting"))),
            reconnect_node=AsyncMock(return_value=(False,"secret backend response")))
        report=await installer.verify_node_connection(service,1,timeout=.04,interval=.01)
        self.assertEqual(report.reason,"RECONNECT_FAILED")
        self.assertNotIn("secret",repr(report))

    async def test_panel_error_classified_without_raw_message(self):
        service=SimpleNamespace(get_node=AsyncMock(return_value=(True,self.node("error",message="TLS handshake secret"))),
            reconnect_node=AsyncMock(return_value=(True,{})))
        report=await installer.verify_node_connection(service,1,timeout=.04,interval=.01)
        self.assertEqual(report.reason,"TLS_ERROR")
        self.assertNotIn("secret",repr(report))

    async def test_specific_xray_asset_and_bind_errors(self):
        for message, reason in (("failed to load geosite.dat","XRAY_ASSETS_ERROR"),
                                ("failed to start xray: address already in use","PORT_CONFLICT")):
            service=SimpleNamespace(get_node=AsyncMock(return_value=(True,self.node("error",message=message))),
                reconnect_node=AsyncMock(return_value=(True,{})))
            report=await installer.verify_node_connection(service,1,timeout=.03,interval=.01)
            self.assertEqual(report.reason,reason)

    async def test_panel_unavailable_does_not_reconnect(self):
        service=SimpleNamespace(get_node=AsyncMock(return_value=(False,None)),reconnect_node=AsyncMock())
        report=await installer.verify_node_connection(service,1,timeout=.03,interval=.01)
        self.assertEqual(report.reason,"PANEL_UNAVAILABLE")
        service.reconnect_node.assert_not_awaited()


class NodeInstallHistoryTests(unittest.TestCase):
    def setUp(self):
        import sqlite3
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        installer.install_history_schema(self.db)

    def start(self,node_id=1,operation="install"):
        return installer.start_history(self.db,node_id=node_id,host="192.0.2.1",
            ssh_port=22,service_port=62050,api_port=62051,operation=operation)

    def test_history_preserves_failure_evidence_and_never_raw_secrets(self):
        first=self.start()
        report=installer.NodeInstallReport(1,"192.0.2.1",22,62050,62051,
            False,"xray-core-install",xray_core_version="26.6.1",exit_code=22,
            error="curl: (22) The requested URL returned error: 404; token=private-value",
            error_signals=("XRAY_ARCHIVE_DOWNLOAD_FAILED","PRIVATE_CUSTOM_SECRET"))
        installer.finish_history(self.db,first,report)
        other=self.start(node_id=2)
        second=self.start()
        rows=installer.recent_history(self.db,1)
        self.assertEqual([r["id"] for r in rows],[second,first])
        self.assertEqual(rows[0]["state"],"RUNNING")
        self.assertEqual(rows[1]["state"],"FAILED")
        self.assertEqual(rows[1]["stage"],"xray-core-install")
        self.assertEqual(rows[1]["evidence"]["exit_code"],22)
        self.assertEqual(rows[1]["evidence"]["xray"],"26.6.1")
        self.assertIn("HTTP_404",rows[1]["evidence"]["codes"])
        self.assertIn("CURL_EXIT_22",rows[1]["evidence"]["codes"])
        self.assertIn("XRAY_ARCHIVE_DOWNLOAD_FAILED",rows[1]["evidence"]["codes"])
        self.assertNotIn("private-value",str(rows))
        self.assertNotIn("PRIVATE_CUSTOM_SECRET",str(rows))
        with self.assertRaises(RuntimeError):
            installer.finish_history(self.db,first,report)

    def test_panel_failure_remains_incomplete_even_after_remote_install(self):
        attempt=self.start()
        report=installer.NodeInstallReport(1,"192.0.2.1",22,62050,62051,
            True,"remote-install-complete",container_running=True,service_port_listening=True,
            connection=installer.NodeConnectionReport("error","26.6.1","XRAY_ASSETS_ERROR",2),
            diagnostic_codes=("GEOSITE_ERROR","XRAY_API_PENDING"),listeners_rechecked=True)
        installer.finish_history(self.db,attempt,report)
        row=installer.recent_history(self.db,1)[0]
        self.assertEqual(row["state"],"INCOMPLETE")
        self.assertEqual(row["evidence"]["panel_reason"],"XRAY_ASSETS_ERROR")
        self.assertEqual(row["evidence"]["reconnect_attempts"],2)
        self.assertIn("GEOSITE_ERROR",row["evidence"]["codes"])

    def test_preflight_history_does_not_store_remote_messages(self):
        attempt=self.start(operation="preflight")
        report=bootstrap.NodePreflightReport(1,"192.0.2.1",22,"ssh-ed25519","secret-fingerprint",
            checks=(bootstrap.NodePreflightCheck("SSH_AUTH","FAIL","secret-message",True),),
            ready=False,error="Authentication failed: secret-password")
        installer.finish_history(self.db,attempt,report)
        row=installer.recent_history(self.db,1)[0]
        self.assertEqual(row["state"],"FAILED")
        self.assertIn("SSH_AUTH_FAILED",row["evidence"]["codes"])
        self.assertNotIn("secret-",str(row))

class PostInstallDiagnosticsTests(unittest.TestCase):
    def test_post_connection_rechecks_ports_without_retaining_password(self):
        session=install_ready_session()
        instances=[]
        def factory(credentials, **kwargs):
            remote=InstallFakeExecutor(credentials, **kwargs)
            instances.append(remote)
            return remote
        report=installer.run_install(session, certificate=VALID_CERT,executor_factory=factory,
            verify_connection=lambda:installer.NodeConnectionReport("connected","26.6.1","CONNECTED",1))
        self.assertTrue(report.success)
        self.assertTrue(report.connection.connected)
        self.assertTrue(report.listeners_rechecked)
        self.assertTrue(report.api_port_listening)
        self.assertIsNone(session.password)
        self.assertTrue(instances[0].closed)
        self.assertGreaterEqual(instances[0].commands.count("ss -H -ltn"),3)
        self.assertIn(bootstrap.MANAGED_LISTENERS,instances[0].commands)

if __name__ == "__main__":
    unittest.main()
