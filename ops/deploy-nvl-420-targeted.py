"""Targeted #420 Core release, using the existing CD publisher.
Only additive SQLite migration; never rewind a live database.
"""
import contextlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

BASE = "2b53f9c65e34c00c29fe2023931155009d8f70fb"
PIN = "0ce42abdccfccb95c0315d2d8524bb654e23d8a7"
FILES = ("bot_final_v49-2.py", "nvl_daily_business.py", "ssh_paid_ledger.py")
ROOT = Path("/root")
REMOTE = "https://github.com/DenaSon/nvl-bot.git"


def require(ok, reason):
    if not ok:
        raise SystemExit("STOP: " + reason)


def deploy(stage, apply):
    sys.path.insert(0, str(stage))
    from ops import nvl_cd_publisher as pub
    import nvl_daily_business as business
    p = pub.p

    class Host(pub.Host):
        def idle(self):
            if not super().idle():
                return False
            # The prior renderer cannot consume the new event kind. If the
            # candidate has already processed a transfer, require review
            # rather than automatically restoring incompatible old code.
            with pub.read_db(self.db) as db:
                return not db.execute("SELECT 1 FROM nvl_business_events WHERE kind='PARTNER_TRANSFER' LIMIT 1").fetchone()

    host = Host()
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

    def check_cd():
        pub.accepted_config()
        journal = p.load_json(pub.STATE / "release-state.json")
        require(journal["phase"] == "COMMITTED" and journal["deployed"] == journal["candidate"],
                "CD_STATE_CHANGED")
        for unit in ("nvl-deploy-apply.timer", "nvl-deploy-apply.service"):
            status = subprocess.check_output(
                ["/usr/bin/systemctl", "show", unit, "-p", "ActiveState", "--value"],
                text=True, timeout=10).strip()
            require(status == "inactive", "CD_ACTIVE")
        return journal

    def schema_ready(db):
        for table, names in (
            ("receipts", {"reviewer_role", "reviewer_id"}),
            ("nvl_business_events", {"service_type", "operation", "source_agent_id"}),
        ):
            require(names <= {r[1] for r in db.execute(f"PRAGMA table_info({table})")},
                    "MISSING_COLUMNS_" + table)
        require(db.execute("SELECT 1 FROM nvl_business_metadata WHERE key='team_detail_started_at_utc'").fetchone(),
                "MISSING_DETAIL_METADATA")

    with pub.exclusive(p.trusted(pub.STATE, directory=True)):
        saved = check_cd()
        prior = p.load_json(pub.STATE / "targeted-419" / "release-state.json")
        require(prior["deployed"] == BASE and prior["phase"] == "COMMITTED", "CHECK_419")
        state = pub.STATE / "targeted-420"
        state.mkdir(mode=0o700, exist_ok=True)
        p.trusted(state, directory=True)
        print("TARGETED_STATE=" + str(state), flush=True)
        checkpoint = state / "release-state.json"
        previous = p.load_json(checkpoint) if checkpoint.exists() else {}
        require(not previous or previous["phase"] in pub.FINAL, "REVIEW_EXISTING_HOLD")
        require(not (previous.get("phase") == "ROLLED_BACK" and previous.get("candidate") == PIN),
                "REVIEW_PREVIOUS_ROLLBACK")
        old, new = p.tree(repo, BASE), p.tree(repo, PIN)
        live = {k: host.live(k) for k in FILES}
        if all(live[k] == new[k][2] for k in FILES):
            require(previous.get("phase") == "COMMITTED" and previous.get("deployed") == PIN,
                    "REVIEW_UNJOURNALED_CANDIDATE")
            with pub.read_db(host.db) as db:
                schema_ready(db)
            host.healthy()
            print("ALREADY_DEPLOYED=" + PIN)
            return
        for name in FILES:
            require(live[name] == old[name][2], "RUNTIME_DRIFT_" + name)
        require(not previous or previous.get("deployed") == BASE, "LOCAL_JOURNAL_MISMATCH")
        def validate():
            require(check_cd() == saved, "CD_CHANGED")
            for name in ("nvl_agent_applications.py", "nvl_agent_signup.py",
                         "nvl_superadmin_access.py", "nvl_cd_bot_lifecycle.py",
                         "ssh_delete_settlement.py", "ssh_refund_policy.py"):
                require(host.live(name) == new[name][2], "DEPENDENCY_DRIFT_" + name)
            require(p.remote_head() == PIN, "MASTER_MOVED")
            p.check_gate(PIN)
            plan = p.build_plan(old, new, set(FILES), host.live, p.control_plane_blob)
            require(plan["status"] == "PLAN_READY" and set(plan["updates"]) == set(FILES),
                    "PLAN_NOT_READY_OR_RUNTIME_DRIFT")
            require(host.idle(), "OPERATION_BUSY")
            return plan
        host.healthy()
        plan = validate()
        with pub.read_db(host.db) as db:
            require(db.execute("SELECT 1 FROM bot_access WHERE role='super_admin' AND active=1 "
                               "AND telegram_id>0 LIMIT 1").fetchone(), "NO_ACTIVE_SUPERADMIN")
            for table, cols in (
                ("receipts", "agent_id,amount,status,card_owner_agent_id"),
                ("agents", "parent_id,card_permission,lifetime_accounts_sold,balance"),
                ("nvl_business_events", "event_key,kind,agent_id,amount_toman,occurred_at_utc"),
                ("nvl_business_metadata", "key,value"),
                ("nvl_business_report_deliveries", "report_day"),
                ("agent_applications", "minimum,waived_by,funded_at"),
            ):
                db.execute(f"SELECT {cols} FROM {table} LIMIT 0")
        print("PRECHECK=PASS", flush=True)
        if not apply:
            print("CHECK_ONLY")
            return
        # The publisher deliberately refuses schema-changing starts. Apply
        # only backwards-compatible columns/indexes before its code cutover,
        # after a separate verified pre-migration SQLite backup.
        backup_dir = Path(tempfile.mkdtemp(prefix="pre420-schema-", dir=host.backups))
        sha, prior_schema = host.snapshot_db(backup_dir / "database.sqlite3")
        print("PRE_SCHEMA_BACKUP=" + str(backup_dir / "database.sqlite3"), flush=True)
        print("PRE_SCHEMA_BACKUP_SHA256=" + sha, flush=True)
        require(host.schema() == prior_schema, "SCHEMA_CHANGED_DURING_BACKUP")
        validate()
        with contextlib.closing(sqlite3.connect(host.db, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            require(pub.schema(db) == prior_schema and not pub.busy(db), "SCHEMA_OR_OPERATION_CHANGED")
            business.install_schema(db)
            cols = {r[1] for r in db.execute("PRAGMA table_info(receipts)")}
            for name, spec in (("reviewer_role", "TEXT"), ("reviewer_id", "INTEGER")):
                if name not in cols:
                    db.execute(f"ALTER TABLE receipts ADD COLUMN {name} {spec}")
            schema_ready(db)
        print("ADDITIVE_SCHEMA=PASS", flush=True)
        plan = validate()
        result = pub.publish(host, state, repo, BASE, PIN, plan["updates"], old, new, validate)
        print("PHASE=", result["phase"], "BACKUP=", result.get("backup"),
              "REASON=", result.get("reason"), flush=True)
        require(result["phase"] == "COMMITTED" and result["deployed"] == PIN, "REVIEW_RELEASE")
        require(all(host.live(k) == new[k][2] for k in FILES), "FINAL_HASH_MISMATCH")
        with pub.read_db(host.db) as db:
            schema_ready(db)
        host.healthy()
        print("NVL_TARGETED_DEPLOY_OK=" + PIN)


def main():
    require(sys.argv[1:] in (["--check"], ["--apply"]), "USE --check OR --apply")
    require(os.geteuid() == 0 and sys.version_info >= (3, 11), "ROOT_AND_PYTHON_3.11_REQUIRED")
    os.umask(0o077)
    os.chdir(ROOT)
    work = Path(tempfile.mkdtemp(prefix="nvl-420-", dir=ROOT))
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
                 ["-m", "unittest", "discover", "-s", "tests", "-p", "test_agent_*.py"],
                 ["-m", "unittest", "discover", "-s", "tests", "-p", "test_direct_team_reports.py"],
                 ["-m", "unittest", "discover", "-s", "tests", "-p", "test_nvl_daily_business*.py"],
                 ["-m", "unittest", "discover", "-s", "tests", "-p", "test_ssh_paid_ledger.py"]):
        subprocess.run([python, "-B", *args], cwd=stage, env=env, check=True, timeout=360)
    deploy(stage, sys.argv[1] == "--apply")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        reason = str(exc) if type(exc).__name__ == "Hold" else type(exc).__name__
        raise SystemExit("STOP: " + reason + " — inspect the release state before retrying.")
