"""Targeted Core and storefront code release for #419. No database migration."""
import asyncio
import time
import os
from pathlib import Path
import subprocess
import sys
import tempfile

BASE = "c9bba7b6529b2bd01ae51660934bcf7f30adc425"
PIN = "2b53f9c65e34c00c29fe2023931155009d8f70fb"
FILES = ("bot_final_v49-2.py", "nvl_agent_signup.py", "nvl_retail_signup.py",
         "nvl_retail_runtime.py", "nvl_retail_bot.py")
ROOT = Path("/root")
REMOTE = "https://github.com/DenaSon/nvl-bot.git"


def require(ok, reason):
    if not ok:
        raise SystemExit("STOP: " + reason)


RETAIL = "nvl-retail.service"


def environment(pid):
    proc = Path("/proc") / pid
    if proc.stat().st_uid or (proc / "cwd").resolve() != ROOT:
        raise RuntimeError("PROCESS_LOCATION")
    return dict(x.split("=", 1) for x in os.fsdecode((proc/"environ").read_bytes()).split("\0") if "=" in x)


def paired_host(pub):
    from nvl_retail_signup import request
    from nvl_retail_runtime import preflight
    hold = pub.p.Hold

    class Pair(pub.Host):
        restarting = False

        def retail_pid(self):
            raw = self.command("/usr/bin/systemctl", "show", RETAIL, "-p", "MainPID",
                               "-p", "ActiveState", "-p", "SubState")
            s = dict(line.split("=", 1) for line in raw.splitlines())
            if s.get("ActiveState") != "active" or s.get("SubState") != "running" or int(s["MainPID"]) <= 1:
                raise hold("RETAIL_NOT_RUNNING")
            return s["MainPID"]

        def pair(self):
            pid = self.retail_pid()
            cmd = (Path("/proc") / pid / "cmdline").read_bytes().split(b"\0")
            if not any(os.path.basename(x) in (b"nvl_retail_bot.py", b"nvl_retail_bot") for x in cmd):
                raise hold("WRONG_RETAIL_ENTRYPOINT")
            a, b = environment(self.status()["MainPID"]), environment(pid)
            for key in ("NVL_RETAIL_ENABLED", "NVL_RETAIL_TOKEN", "NVL_RETAIL_DB"):
                if not a.get(key) or a[key] != b.get(key):
                    raise hold("CHECK_" + key)
            if a["NVL_RETAIL_ENABLED"] != "1":
                raise hold("RETAIL_DISABLED")
            preflight(a["NVL_RETAIL_DB"], self.db)
            return pid

        def start(self):
            self.restarting = True
            super().start()

        def healthy(self):
            super().healthy()
            if self.live("nvl_retail_signup.py") != "ABSENT":
                try:
                    response = asyncio.run(request({"op": "status", "uid": 0}))
                    if not response.get("text"):
                        raise ValueError()
                except Exception:
                    raise hold("RETAIL_SIGNUP_SOCKET_FAILED") from None
            if self.restarting:
                self.command("/usr/bin/systemctl", "restart", RETAIL)
                pid = self.retail_pid()
                time.sleep(15)
                if self.pair() != pid or not self.active():
                    raise hold("UNSTABLE_SERVICES")
                self.restarting = False
            else:
                self.pair()

    return Pair()


def check_cd(pub):
    pub.accepted_config()
    journal = pub.p.load_json(pub.STATE / "release-state.json")
    require(journal["phase"] == "COMMITTED" and
            journal["deployed"] == journal["candidate"] ==
            "ac7779de8327f8db15b1e30fc251a3e92bae16f8", "CD_STATE_CHANGED")
    for unit in ("nvl-deploy-apply.timer", "nvl-deploy-apply.service"):
        status = subprocess.check_output(
            ["/usr/bin/systemctl", "show", unit, "-p", "ActiveState", "--value"],
            text=True, timeout=10).strip()
        require(status == "inactive", "CD_ACTIVE")
    return journal


def deploy(stage, apply):
    sys.path.insert(0, str(stage))
    from ops import nvl_cd_publisher as pub
    p = pub.p
    host = paired_host(pub)
    repo = stage / ".git"
    require(p.REMOTE == REMOTE and host.runtime == ROOT, "WRONG_RUNTIME")
    require(host.active(), "BOT_INACTIVE")
    proc = Path("/proc") / host.status()["MainPID"]
    require((proc / "cwd").resolve() == ROOT and proc.stat().st_uid == 0, "CHECK_SERVICE")
    require(any(os.path.basename(x) == FILES[0].encode()
                for x in (proc/"cmdline").read_bytes().split(b"\0")), "WRONG_ENTRYPOINT")
    env = dict(x.split(b"=", 1) for x in (proc/"environ").read_bytes().split(b"\0") if b"=" in x)
    require(Path(os.fsdecode(env.get(b"BOT_DB_PATH", bytes(host.db)))).resolve() == host.db,
            "NONSTANDARD_DB_PATH")
    # Serialize with the installed CD tooling but never claim a full Core release.
    with pub.exclusive(p.trusted(pub.STATE, directory=True)):
        saved = check_cd(pub)
        prior = p.load_json(pub.STATE / "targeted-418" / "release-state.json")
        require(prior["deployed"] == BASE and prior["phase"] == "COMMITTED", "CHECK_418")
        state = pub.STATE / "targeted-419"
        state.mkdir(mode=0o700, exist_ok=True)
        p.trusted(state, directory=True)
        print("TARGETED_STATE=" + str(state), flush=True)
        checkpoint = state / "release-state.json"
        previous = p.load_json(checkpoint) if checkpoint.exists() else {}
        require(not previous or previous["phase"] in pub.FINAL, "REVIEW_EXISTING_HOLD")
        require(not (previous.get("phase") == "ROLLED_BACK" and previous.get("candidate") == PIN),
                "REVIEW_PREVIOUS_ROLLBACK")
        trees = {rev: p.tree(repo, rev) for rev in (BASE, PIN)}
        live = {k: host.live(k) for k in FILES}
        matches = [rev for rev, tree in trees.items()
                   if all(live[k] == (tree[k][2] if k in tree else "ABSENT") for k in FILES)]
        for name in FILES:
            if live[name] not in {t[name][2] if name in t else "ABSENT" for t in trees.values()}:
                print("CHECK_LIVE_FILE=" + name, flush=True)
        require(len(matches) == 1, "LOCAL_CHANGES_OR_DIFFERENT_BASE")
        base = matches[0]
        print("FIVE_FILE_BASE=" + base, flush=True)
        if previous:
            require(previous["deployed"] == base, "LOCAL_JOURNAL_MISMATCH")
        host.healthy()
        if base == PIN:
            with pub.read_db(host.db) as db:
                db.execute("SELECT minimum,waived_by,funded_at FROM agent_applications LIMIT 0")
            print("ALREADY_DEPLOYED=" + PIN)
            return
        old, new = trees[base], trees[PIN]
        inventory = set(FILES)
        def validate():
            require(check_cd(pub) == saved, "CD_CHANGED")
            for name in ("nvl_agent_applications.py", "nvl_retail_store.py", "nvl_retail_notifications.py", "nvl_daily_business.py", "nvl_superadmin_access.py", "nvl_cd_bot_lifecycle.py"):
                require(host.live(name) == new[name][2], "DEPENDENCY_DRIFT_" + name)
            require(host.live(FILES[0]) == old[FILES[0]][2], "ENTRYPOINT_DRIFT")
            require(p.remote_head() == PIN, "MASTER_MOVED")
            p.check_gate(PIN)
            plan = p.build_plan(old, new, inventory, host.live, p.control_plane_blob)
            require(plan["status"] == "PLAN_READY" and set(plan["updates"]) == set(FILES),
                    "PLAN_NOT_READY_OR_RUNTIME_DRIFT")
            host.pair()
            require(host.idle(), "OPERATION_BUSY")
            return plan
        plan = validate()
        with pub.read_db(host.db) as db:
            require(db.execute("SELECT 1 FROM bot_access WHERE role='super_admin' AND active=1 "
                               "AND telegram_id>0 AND telegram_id!=1947045855 LIMIT 1").fetchone(),
                    "NO_ACTIVE_SUPERADMIN")
            db.execute("SELECT minimum,waived_by,funded_at FROM agent_applications LIMIT 0")
        print("PRECHECK=PASS", flush=True)
        if not apply:
            print("CHECK_ONLY")
            return
        result = pub.publish(host, state, repo, base, PIN, plan["updates"], old, new, validate)
        print("PHASE=", result["phase"], "BACKUP=", result.get("backup"),
              "REASON=", result.get("reason"), flush=True)
        require(result["phase"] == "COMMITTED" and result["deployed"] == PIN, "REVIEW_RELEASE")
        require(all(host.live(k) == new[k][2] for k in FILES), "FINAL_HASH_MISMATCH")
        host.healthy()
        print("NVL_TARGETED_DEPLOY_OK=" + PIN)


def main():
    require(sys.argv[1:] in (["--check"], ["--apply"]), "USE --check OR --apply")
    require(os.geteuid() == 0 and sys.version_info >= (3, 11), "ROOT_AND_PYTHON_3.11_REQUIRED")
    os.umask(0o077)
    os.chdir(ROOT)
    work = Path(tempfile.mkdtemp(prefix="nvl-419-", dir=ROOT))
    print("WORK=" + str(work), flush=True)
    stage = work / "source"
    env = dict(HOME="/root", PATH="/usr/bin:/bin", LANG="C.UTF-8",
               GIT_TERMINAL_PROMPT="0", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    subprocess.run(["git", "clone", "--quiet", "--no-tags", "--depth=3", "--branch=master",
                    REMOTE, str(stage)], env=env, check=True, timeout=180)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=stage, env=env, text=True)
    require(head.strip() == PIN, "MASTER_MOVED")
    python = "/root/venv/bin/python3"
    for args in (["-m", "py_compile", *FILES], ["bot_import_preflight.py", FILES[0]],
                 ["-m", "unittest", "discover", "-s", "tests", "-p", "test_nvl_agent*.py"],
                 ["-m", "unittest", "discover", "-s", "tests", "-p", "test_nvl_retail*.py"]):
        subprocess.run([python, "-B", *args], cwd=stage, env=env, check=True, timeout=360)
    deploy(stage, sys.argv[1] == "--apply")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        reason = str(exc) if type(exc).__name__ == "Hold" else type(exc).__name__
        raise SystemExit("STOP: " + reason + " — inspect the release state before retrying.")
