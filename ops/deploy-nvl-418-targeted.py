"""Targeted Core deployment with isolated release journal of PRs 417 and 418. Run as root with --apply."""
import contextlib
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

PIN = "c9bba7b6529b2bd01ae51660934bcf7f30adc425"
BASES = ("19cd1c5cb8798d0178ccffea711e830381090a88",
         "050ad64435d71ecee22189a7a94400095ca4d889", PIN)
FILES = ("bot_final_v49-2.py", "nvl_agent_applications.py", "nvl_agent_signup.py")
ROOT = Path("/root")
REMOTE = "https://github.com/DenaSon/nvl-bot.git"


def require(ok, reason):
    if not ok:
        raise SystemExit("STOP: " + reason)


def migrate(path, install, expected=None):
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True,
                                           timeout=15)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if expected is not None:
            fingerprint, before, after = expected
            require(fingerprint(db) == before, "DB_SCHEMA_DRIFT")
        install(db)
        fields = {r[1] for r in db.execute("PRAGMA table_info(agent_applications)")}
        require({"minimum", "waived_by", "funded_at", "activated_at", "agent_id",
                 "telegram_id", "parent_id", "status"} <= fields, "SCHEMA_INVALID")
        if expected is not None:
            require(fingerprint(db) == after, "SCHEMA_MISMATCH")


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


def deploy(stage, work, apply):
    sys.path.insert(0, str(stage))
    from ops import nvl_cd_publisher as pub
    from nvl_agent_applications import install_schema
    p = pub.p
    host = pub.Host()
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
        state = pub.STATE / "targeted-418"
        state.mkdir(mode=0o700, exist_ok=True)
        p.trusted(state, directory=True)
        print("TARGETED_STATE=" + str(state), flush=True)
        checkpoint = state / "release-state.json"
        previous = p.load_json(checkpoint) if checkpoint.exists() else {}
        require(not previous or previous["phase"] in pub.FINAL, "REVIEW_EXISTING_HOLD")
        require(not (previous.get("phase") == "ROLLED_BACK" and previous.get("candidate") == PIN),
                "REVIEW_PREVIOUS_ROLLBACK")
        trees = {rev: p.tree(repo, rev) for rev in BASES}
        live = {k: host.live(k) for k in FILES}
        matches = [rev for rev, tree in trees.items()
                   if all(live[k] == (tree[k][2] if k in tree else "ABSENT") for k in FILES)]
        require(len(matches) == 1, "LOCAL_CHANGES_OR_DIFFERENT_BASE")
        base = matches[0]
        print("THREE_FILE_BASE=" + base, flush=True)
        require(base in (BASES[0], PIN), "UNEXPECTED_FILE_SET")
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
            for name in ("nvl_daily_business.py", "nvl_superadmin_access.py", "nvl_cd_bot_lifecycle.py"):
                require(host.live(name) == new[name][2], "DEPENDENCY_DRIFT_" + name)
            require(host.live(FILES[0]) == old[FILES[0]][2], "ENTRYPOINT_DRIFT")
            require(p.remote_head() == PIN, "MASTER_MOVED")
            p.check_gate(PIN)
            plan = p.build_plan(old, new, inventory, host.live, p.control_plane_blob)
            require(plan["status"] == "PLAN_READY" and set(plan["updates"]) == set(FILES),
                    "PLAN_NOT_READY_OR_RUNTIME_DRIFT")
            require(host.idle(), "OPERATION_BUSY")
            return plan
        plan = validate()
        with pub.read_db(host.db) as db:
            require(db.execute("SELECT 1 FROM bot_access WHERE role='super_admin' AND active=1 "
                               "AND telegram_id>0 AND telegram_id!=1947045855 LIMIT 1").fetchone(),
                    "NO_ACTIVE_SUPERADMIN")
        require(shutil.disk_usage(work).free > host.db.stat().st_size*3 + 1024**3, "LOW_SPACE")
        before_db = work / "pre-schema.sqlite3"
        _, before = host.snapshot_db(before_db)
        trial = work / "trial.sqlite3"
        shutil.copyfile(before_db, trial)
        migrate(trial, install_schema)
        with pub.read_db(trial) as db:
            after = pub.schema(db)
            require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "TRIAL_FAILED")
        trial.unlink()
        print("PRECHECK=PASS", "DB_BACKUP=" + str(before_db), flush=True)
        if not apply:
            print("CHECK_ONLY")
            return
        require(host.active() and host.idle(), "BOT_BUSY")
        require(check_cd(pub) == saved, "CD_CHANGED")
        p.trusted(host.backups, directory=True)
        require(shutil.disk_usage(host.backups).free > host.db.stat().st_size*2 + 1024**3,
                "BACKUP_SPACE_LOW")
        pub.runtime_write_preflight(ROOT)
        migrate(host.db, install_schema, (pub.schema, before, after))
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
    work = Path(tempfile.mkdtemp(prefix="nvl-418-", dir=ROOT))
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
                 ["-m", "unittest", "discover", "-s", "tests", "-p", "test_*agent*.py"]):
        subprocess.run([python, "-B", *args], cwd=stage, env=env, check=True, timeout=360)
    deploy(stage, work, sys.argv[1] == "--apply")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        reason = str(exc) if type(exc).__name__ == "Hold" else type(exc).__name__
        raise SystemExit("STOP: " + reason + " — inspect the release state before retrying.")
