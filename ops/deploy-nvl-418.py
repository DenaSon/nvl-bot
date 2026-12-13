"""One-off NVL Core deployment of PRs 417 and 418. Run as root with --apply."""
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
    managed = os.path.lexists(pub.ACCEPTED)
    if not managed:
        require(not pub.CONFIG.exists() and not (pub.STATE/"release-state.json").exists(),
                "CHECK_EXISTING_CD_CONFIGURATION")
    state = pub.STATE if managed else ROOT/"nvl-backups"/"manual-418"
    if not managed:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        host.backups = state
    with pub.exclusive(p.trusted(state, directory=True)):
        config = pub.accepted_config() if managed else None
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
        print("BASE=" + base, "MANAGED_CD=" + str(managed), flush=True)
        if managed:
            require(previous.get("deployed", config["baseline"]) == base, "CD_BASELINE_MISMATCH")
        host.healthy()
        if base == PIN:
            with pub.read_db(host.db) as db:
                db.execute("SELECT minimum,waived_by,funded_at FROM agent_applications LIMIT 0")
            print("ALREADY_DEPLOYED=" + PIN)
            return
        old, new = trees[base], trees[PIN]
        inventory = set(FILES)
        if managed:
            inventory.update(p.inventory_paths(config["inventory"]))
        def validate():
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
        if managed:
            require(pub.accepted_config() == config, "CONFIG_CHANGED")
            shutil.copyfile(pub.CONFIG, work / "config.before.json")
        migrate(host.db, install_schema, (pub.schema, before, after))
        if managed:
            # Only enroll the reviewed bot files. Never alter the accepted baseline.
            if set(config["inventory"]) != inventory:
                require(pub.accepted_config() == config, "CONFIG_CHANGED")
                config = dict(config, inventory=sorted(inventory))
                pub.durable_json(pub.CONFIG, config)
            require(pub.accepted_config() == config, "INVENTORY_MISMATCH")
            result = pub.release(state, config, PIN)
        else:
            result = pub.publish(host, state, repo, base, PIN, plan["updates"], old, new, validate)
        print("PHASE=", result["phase"], "BACKUP=", result.get("backup"),
              "REASON=", result.get("reason"), flush=True)
        require(result["phase"] == "COMMITTED" and result["deployed"] == PIN, "REVIEW_RELEASE")
        require(all(host.live(k) == new[k][2] for k in FILES), "FINAL_HASH_MISMATCH")
        host.healthy()
        print("NVL_DEPLOY_OK=" + PIN)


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
