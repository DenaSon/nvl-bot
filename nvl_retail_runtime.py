"""Bounded Retail Core runtime for an explicitly selected staging customer.

The public shop never receives Core credentials. This module is not a
migration, and cannot authorize public checkout. Production readiness still
requires Legacy ownership protection, a real backend audit and approval.
"""
import asyncio
import json
import logging
from pathlib import Path
import sqlite3

from telegram import Bot

import nvl_retail_bot as retail
import nvl_retail_store as store
import nvl_retail_fulfillment as orders
import nvl_retail_ssh_fulfillment as ssh
import nvl_retail_marzban_port as marzban
import nvl_retail_core_contract as core
import nvl_retail_redelivery as redelivery
import nvl_retail_v2ray_changes as v2changes
import nvl_retail_ssh_changes as sshchanges
import nvl_retail_change_execution as change

log=logging.getLogger(__name__)
_MASTER_TABLES={"ssh_accounts","settings","host_pool","failover_operations",
    "retail_core_operations","retail_master_ownership","retail_marzban_execution",
    "retail_ssh_ownership","nvl_shared_account_fence"}


def preflight(retail_path,master_path):
    """Read-only checks; never create databases or install a schema."""
    rp,mp=Path(retail_path),Path(master_path)
    if not rp.is_absolute() or not mp.is_absolute() or rp.resolve()==mp.resolve():
        raise ValueError("separate absolute database paths required")
    if rp.exists() and mp.exists() and rp.samefile(mp):
        raise ValueError("database files must be distinct")
    conn=sqlite3.connect(rp.resolve().as_uri()+"?mode=ro",uri=True,timeout=3)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        store._check(conn)
        if conn.execute("PRAGMA quick_check(1)").fetchone()[0]!="ok":
            raise RuntimeError("retail database integrity check failed")
    finally:
        conn.close()
    db=sqlite3.connect(mp.resolve().as_uri()+"?mode=ro",uri=True,timeout=3)
    try:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        missing=_MASTER_TABLES-tables
        if missing:
            raise RuntimeError("Core migration required: "+",".join(sorted(missing)))
        columns={r[1] for r in db.execute("PRAGMA table_info(ssh_accounts)")}
        if not ssh._REQUIRED.issubset(columns):
            raise RuntimeError("Core account schema incompatible")
    finally:
        db.close()


def selected(conn,customer_id,state,service_types):
    store._check(conn)
    core._integer(customer_id,"telegram_user_id")
    if state not in ("WAITING","RUNNING","READY"):
        raise ValueError("invalid runtime state")
    return [r[0] for r in conn.execute(
        """SELECT o.id FROM orders o JOIN customers c ON c.id=o.customer_id WHERE """
        +orders._ELIGIBLE+orders._type_filter(service_types)
        +" AND c.telegram_user_id=? AND o.fulfillment_state=? ORDER BY o.created_at,o.id LIMIT 5",
        (*service_types,customer_id,state))]


class Runtime:
    def __init__(self, *, retail_path, master_connection, customer_id,
                 ssh_worker, v2ray_worker, port, send_ssh, send_v2ray,
                 redelivery_enabled=False, change_worker=None, send_change=None,
                 ssh_change_worker=None):
        core._integer(customer_id,"telegram_user_id")
        self.path=retail_path
        self.master_connection=master_connection
        self.customer_id=customer_id
        self.ssh=ssh_worker
        self.v2ray=v2ray_worker
        self.port=port
        self.send_ssh=send_ssh
        self.send_v2ray=send_v2ray
        self.redelivery_enabled=redelivery_enabled
        if (change_worker is not None or ssh_change_worker is not None) and not callable(send_change):
            raise TypeError("explicit change notification sender required")
        self.change_worker=change_worker
        self.ssh_change_worker=ssh_change_worker
        self.send_change=send_change
        self.lock=asyncio.Lock()

    async def tick(self):
        if self.lock.locked():
            return
        async with self.lock:
            for types,worker,sender in ((orders._SSH,self.ssh,self.send_ssh),
                                        (orders._V2RAY,self.v2ray,self.send_v2ray)):
                for phase in ("RUNNING","WAITING","READY"):
                    with retail.connect(self.path) as r:
                        ids=selected(r,self.customer_id,phase,types)
                    for oid in ids:
                        try:
                            with retail.connect(self.path) as r,self.master_connection() as m:
                                # Recheck the immutable owner and state before any work.
                                row=orders._load(r,oid,types)
                                if (not row or row["telegram_user_id"]!=self.customer_id
                                        or row["fulfillment_state"]!=phase):
                                    continue
                                if phase=="RUNNING":
                                    worker.recover_completed(r,m,oid)
                                elif phase=="WAITING":
                                    if types==orders._SSH:
                                        await worker.process(r,m,oid)
                                    else:
                                        await worker.process(r,m,oid,self.port)
                                else:
                                    await worker.deliver(r,m,oid,sender)
                        except Exception:
                            # Never log backend credentials, links or invoice text.
                            log.warning("RETAIL_STAGE_ORDER_FAILED order=%s phase=%s",oid,phase)
            if self.change_worker is not None:
                await self.change_tick()
            if self.ssh_change_worker is not None:
                await self.change_tick(change._SSH)
            if self.redelivery_enabled:
                await self.redelivery_tick()

    async def change_tick(self,types=change._V2RAY):
        worker=self.ssh_change_worker if types==change._SSH else self.change_worker
        if worker is None:
            return
        for phase in ("RUNNING","WAITING","READY"):
            with retail.connect(self.path) as r:
                ids=change.selected(r,self.customer_id,phase,types)
            for oid in ids:
                try:
                    with retail.connect(self.path) as r,self.master_connection() as m:
                        if phase=="RUNNING":
                            worker.recover_completed(r,m,oid,self.customer_id)
                        elif phase=="WAITING":
                            if types==change._SSH:
                                await worker.process(r,m,oid,self.customer_id)
                            else:
                                await worker.process(r,m,oid,self.customer_id,self.port)
                        else:
                            await worker.deliver(r,m,oid,self.customer_id,self.send_change)
                except Exception:
                    log.warning("RETAIL_STAGE_CHANGE_FAILED phase=%s",phase)

    async def redelivery_tick(self):
        with retail.connect(self.path) as r:
            requests=redelivery.pending(r,telegram_user_id=self.customer_id)
        for item in requests:
            oid=item["order_id"]
            try:
                with retail.connect(self.path) as r:
                    token=redelivery.claim(r,telegram_user_id=self.customer_id,order_id=oid)
                    if token is None:
                        continue
                    sent=False
                    try:
                        with self.master_connection() as m:
                            worker,sender=(self.ssh,self.send_ssh) if item["service_type"]=="ssh" else (self.v2ray,self.send_v2ray)
                            sent=await worker.redeliver(r,m,oid,sender)
                    except Exception:
                        log.warning("RETAIL_REDELIVERY_FAILED")
                    redelivery.finish(r,order_id=oid,token=token,sent=sent)
            except Exception:
                log.warning("RETAIL_REDELIVERY_QUEUE_FAILED")


async def loop(runtime):
    while True:
        try:
            await runtime.tick()
        except Exception:
            log.warning("RETAIL_STAGE_TICK_FAILED")
        await asyncio.sleep(15)


def config(env,legacy_token):
    """All values are explicit operator configuration; no fallback to main bot."""
    if env.get("NVL_RETAIL_STAGE_ENABLED")!="1":
        return None
    token=env.get("NVL_RETAIL_TOKEN","")
    if not token or token==legacy_token:
        raise ValueError("independent Retail bot token required")
    uid=int(env["NVL_RETAIL_STAGE_CUSTOMER_ID"])
    core._integer(uid,"telegram_user_id")
    tags=json.loads(env["NVL_RETAIL_INBOUND_TAGS"])
    if (type(tags) is not list or not tags or any(type(t) is not str or not t.strip() for t in tags)
            or len(set(tags))!=len(tags)):
        raise ValueError("explicit inbound tags required")
    return dict(token=token,customer_id=uid,tags=tags,
        backend_id=env["NVL_RETAIL_BACKEND_ID"],base=env["NVL_RETAIL_SUBSCRIPTION_BASE"],
        retail_path=env["NVL_RETAIL_DB"])


async def start_stage(app, *, env, legacy_token, master_path, master_connection,
                      setting, guard, route, schedule, run_cmd, sync_limit, invoice):
    """Connect existing Core helpers and a dedicated Retail sending client.

    Only called by the existing Core lifecycle on an isolated staging
    installation. No public checkout is enabled by this flag.
    """
    cfg=config(env,legacy_token)
    if cfg is None:
        return
    preflight(cfg["retail_path"],master_path)
    if app.bot_data.get("retail_stage_task"):
        return
    with master_connection() as conn:
        guard(conn)
        if not route(conn):
            raise RuntimeError("Core route unavailable")
    credentials=tuple(setting(k,"") for k in ("marzban_url","marzban_username","marzban_password"))
    transport=marzban.HttpxMarzbanTransport(*credentials)
    port=marzban.MarzbanRetailPort(cfg["backend_id"],transport)

    def ready():
        # Stop further claims if the staging flag or Marzban binding changes.
        return (env.get("NVL_RETAIL_STAGE_ENABLED")=="1"
                and tuple(setting(k,"") for k in ("marzban_url","marzban_username","marzban_password"))==credentials)

    def authorize(conn,*args):
        # The existing failover guard and live staging switch are both required.
        guard(conn)
        return ready()

    sw=ssh.SSHFulfillment(ready=ready,assert_write_allowed=guard,route=route,
        schedule=schedule,run_cmd=run_cmd,sync_limit=sync_limit,build_invoice=invoice)
    vw=orders.MarzbanFulfillment(adapter_options=dict(backend_id=cfg["backend_id"],
        calendar_zone="Asia/Tehran",subscription_base=cfg["base"],
        approved_subscription_origins=[cfg["base"]],authorize=authorize),
        inbound_tags=cfg["tags"],ready=ready)
    bot=Bot(cfg["token"])
    try:
        await bot.initialize()
        if bot.id==app.bot.id:
            raise ValueError("Retail identity must differ from the main bot")

        async def send_ssh(uid,text):
            if uid!=cfg["customer_id"]:
                return False
            await bot.send_message(chat_id=uid,text=text,parse_mode="HTML",protect_content=True)
            return True

        async def send_v2ray(uid,text):
            if uid!=cfg["customer_id"]:
                return False
            await bot.send_message(chat_id=uid,text="اشتراک شما آماده است.\n"+text,
                                   parse_mode=None,protect_content=True)
            return True

        async def send_change(uid,text):
            if uid!=cfg["customer_id"]:
                return False
            await bot.send_message(chat_id=uid,text=text,parse_mode=None)
            return True

        change_worker=None
        if env.get("NVL_RETAIL_STAGE_V2RAY_CHANGES")=="1":
            change_worker=v2changes.Worker(adapter_options=vw.options,
                ready=lambda: ready() and env.get("NVL_RETAIL_STAGE_V2RAY_CHANGES")=="1")

        ssh_change_worker=None
        if env.get("NVL_RETAIL_STAGE_SSH_RENEW")=="1":
            ssh_change_worker=sshchanges.Worker(
                ready=lambda: ready() and env.get("NVL_RETAIL_STAGE_SSH_RENEW")=="1",
                guard=guard,route=route,schedule=schedule,run_cmd=run_cmd)

        runtime=Runtime(retail_path=cfg["retail_path"],master_connection=master_connection,
            customer_id=cfg["customer_id"],ssh_worker=sw,v2ray_worker=vw,port=port,
            send_ssh=send_ssh,send_v2ray=send_v2ray,
            redelivery_enabled=env.get("NVL_RETAIL_STAGE_REDELIVERY")=="1",
            change_worker=change_worker,send_change=send_change,
            ssh_change_worker=ssh_change_worker)
        async def run():
            try:
                await loop(runtime)
            finally:
                await bot.shutdown()
        app.bot_data["retail_stage_task"]=asyncio.create_task(run())
    except BaseException:
        await bot.shutdown()
        raise


async def stop_stage(app):
    task=app.bot_data.pop("retail_stage_task",None)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
