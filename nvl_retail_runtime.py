"""Retail Core runtime for all paid customers, enabled explicitly by operator.

The public shop never receives Core credentials. Order ownership and durable
claims are enforced by the existing workers. No account allowlist.
"""
import asyncio
import hashlib
import io
import json
import logging
from pathlib import Path
import sqlite3
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, CopyTextButton
from html import escape
from ssh_credential_ui import SSHDelivery, ssh_connection_action_rows, napsternet_qr_png, subscription_qr_png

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
import nvl_retail_marzban_verification as validity
import nvl_shared_account_fence as fence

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
    if customer_id is not None:
        core._integer(customer_id,"telegram_user_id")
    if state not in ("WAITING","RUNNING","READY"):
        raise ValueError("invalid runtime state")
    return [r[0] for r in conn.execute(
        """SELECT o.id FROM orders o JOIN customers c ON c.id=o.customer_id WHERE """
        +orders._ELIGIBLE+orders._type_filter(service_types)
        +(" AND c.telegram_user_id=?" if customer_id is not None else "")
        +" AND o.fulfillment_state=? ORDER BY o.created_at,o.id LIMIT 5",
        (*service_types,*(() if customer_id is None else (customer_id,)),state))]


_VALIDITY_UNAVAILABLE="اعتبار فعلی: موقتاً قابل تأیید نیست."


def v2ray_validity_text(expiry_epoch, now_epoch):
    days=validity.remaining_days(expiry_epoch,now_epoch)
    if days is None:
        return "اعتبار زمانی: بدون محدودیت"
    expires=datetime.fromtimestamp(expiry_epoch,ZoneInfo("Asia/Tehran"))
    label=(f"زمان باقی‌مانده: {days} روز (گرد شده به بالا)" if days
           else "اعتبار زمانی: منقضی شده")
    return label+"\nانقضا (میلادی، تهران): "+expires.strftime("%Y-%m-%d %H:%M")


async def verified_v2ray_validity(worker,port,db,order,link,*,clock=time.time):
    """Read-only expiry; None means the delivery binding is no longer safe."""
    try:
        req=orders._request(order)
        ref=order["service_ref"]
        identity=orders._stored_v2ray_identity(db,req)
        if (worker.ready() is not True or identity is None or identity[1]!=ref
                or port.backend_id!=worker.reader.backend_id
                or worker._verified_link(db,req,ref)!=link):
            return None
        meta=worker.reader.owned_service(db,req.customer_id,ref)
        if meta is None:
            return None
        try:
            obs=await asyncio.wait_for(port.read(identity[0]),timeout=5)
        except Exception:
            obs=None
        if (worker.ready() is not True or port.backend_id!=worker.reader.backend_id
                or worker._verified_link(db,req,ref)!=link
                or worker.reader.owned_service(db,req.customer_id,ref)!=meta):
            return None
        if obs is None or obs.kind!="PRESENT" or obs.payload.get("username")!=identity[0]:
            return _VALIDITY_UNAVAILABLE
        p=obs.payload
        expiry=0 if "expire" in p and p["expire"] is None else p.get("expire")
        if type(expiry) is not int or expiry!=meta["expiry_epoch"]:
            return _VALIDITY_UNAVAILABLE
        try:
            return v2ray_validity_text(expiry,int(clock()))
        except (ValueError,OverflowError,OSError):
            return _VALIDITY_UNAVAILABLE
    except Exception:
        return None


class AdminUsageReader:
    def __init__(self, *, path, master_connection, worker, port, ready):
        self.path,self.master_connection=path,master_connection
        self.worker,self.port,self.ready=worker,port,ready

    def source(self, order_id):
        with retail.connect(self.path) as r:
            row=orders._load(r,order_id,orders._V2RAY)
            if not row or row["fulfillment_state"] not in ("READY","DELIVERED"):
                return None
            return row

    async def read(self,order_id,authorize):
        core._uuid(order_id,"order_id")
        if not self.ready() or not await authorize():
            return None
        source=self.source(order_id)
        if source is None:
            return None
        with self.master_connection() as m:
            owned=self.worker._owner(m,source)
        if owned is None or self.port.backend_id!=self.worker.reader.backend_id:
            return None
        username,ref,meta=owned
        try:
            obs=await asyncio.wait_for(self.port.read(username),timeout=5)
        except Exception:
            return None
        if obs.kind!="PRESENT" or obs.payload.get("username")!=username:
            return None
        p=obs.payload
        expiry=0 if "expire" in p and p["expire"] is None else p.get("expire")
        quota=0 if "data_limit" in p and p["data_limit"] is None else p.get("data_limit")
        used=p.get("used_traffic")
        if (any(type(x) is not int or not 0<=x<=core.MAX_INT for x in (expiry,quota,used))
                or expiry!=meta["expiry_epoch"] or quota!=meta["quota_bytes"]):
            return None
        if not self.ready() or not await authorize() or self.source(order_id)!=source:
            return None
        with self.master_connection() as m:
            if self.worker._owner(m,source)!=owned:
                return None
        return {"used":used,"quota":quota,"expiry":expiry}


class AdminStatusManager:
    """Explicit, fenced status change. Uncertain writes retain their lease."""
    _STATES={"active":"🟢 فعال","disabled":"🔴 غیرفعال"}

    def __init__(self, *, path, master_connection, worker, port, ready, guard, lock,
                 ssh_worker=None, clock=time.time):
        self.path,self.master_connection=path,master_connection
        self.worker,self.port,self.ready,self.guard=worker,port,ready,guard
        self.lock,self.clock=lock,clock
        self.ssh_worker=ssh_worker

    def source(self,oid):
        with retail.connect(self.path) as r:
            row=orders._load(r,oid,orders._V2RAY) or orders._load(r,oid,orders._SSH)
            if not row or row["fulfillment_state"]!="DELIVERED":
                return None
            if r.execute("""SELECT 1 FROM orders WHERE source_order_id=?
                AND state='PENDING_PAYMENT' AND fulfillment_state IN ('WAITING','RUNNING','READY','HOLD')
                LIMIT 1""",(oid,)).fetchone():
                return None
            return row

    def reserve(self,oid,target,actor):
        token=uuid.uuid4().hex
        with retail.connect(self.path) as r, store._write(r):
            if not store.status_supported(r):
                return None
            if r.execute("""SELECT 1 FROM orders WHERE source_order_id=?
                AND state='PENDING_PAYMENT' AND fulfillment_state<>'DELIVERED'
                LIMIT 1""",(oid,)).fetchone():
                return None
            old=r.execute("SELECT state FROM retail_service_status WHERE order_id=?",(oid,)).fetchone()
            if old and (old[0]=="PENDING" or target=="disabled"):
                return None
            previous=int(bool(old))
            r.execute("""INSERT INTO retail_service_status
                (order_id,state,token,actor,target,previous_disabled)
                VALUES(?,'PENDING',?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET
                state='PENDING',token=excluded.token,actor=excluded.actor,target=excluded.target,
                previous_disabled=excluded.previous_disabled,updated_at=CURRENT_TIMESTAMP""",
                (oid,token,actor,target,previous))
        return token

    def finish_reservation(self,oid,token,success):
        with retail.connect(self.path) as r, store._write(r):
            row=r.execute("""SELECT target,previous_disabled FROM retail_service_status
                WHERE order_id=? AND token=? AND state='PENDING'""",(oid,token)).fetchone()
            if not row:
                raise RuntimeError("status reservation changed")
            disabled=row[0]=="disabled" if success else bool(row[1])
            if disabled:
                r.execute("""UPDATE retail_service_status SET state='DISABLED',updated_at=CURRENT_TIMESTAMP
                    WHERE order_id=? AND token=?""",(oid,token))
            else:
                r.execute("DELETE FROM retail_service_status WHERE order_id=? AND token=?",(oid,token))

    def owner(self,db,source):
        if source["service_type"]=="ssh":
            return self.ssh_worker._owner(db,source) if self.ssh_worker is not None else None
        return self.worker._owner(db,source)

    def bound(self,db,oid,source,owned,lease=None):
        self.guard(db)
        route_ok=(self.ssh_worker.route(db)==owned.host if source["service_type"]=="ssh"
                  else self.port.backend_id==self.worker.reader.backend_id)
        return (self.ready() is True and route_ok
                and self.source(oid)==source and self.owner(db,source)==owned
                and (lease is None or fence.assert_held(db,lease)))

    @staticmethod
    def release(db,lease):
        with db:
            db.execute("BEGIN IMMEDIATE")
            fence.release_after_finalization(db,lease)

    def matches(self,obs,username,meta,status):
        if obs.kind!="PRESENT" or obs.payload.get("username")!=username:
            return False
        p=obs.payload
        expiry=0 if "expire" in p and p["expire"] is None else p.get("expire")
        quota=0 if "data_limit" in p and p["data_limit"] is None else p.get("data_limit")
        if (type(expiry) is not int or type(quota) is not int or expiry!=meta["expiry_epoch"]
                or quota!=meta["quota_bytes"] or p.get("status")!=status):
            return False
        return status!="active" or self.can_activate(p,meta)

    def can_activate(self,p,meta):
        expiry,quota=meta["expiry_epoch"],meta["quota_bytes"]
        used=p.get("used_traffic")
        return (not expiry or expiry>int(self.clock())) and (
            not quota or (type(used) is int and 0<=used<quota))

    async def set_status(self,oid,target,actor,authorize):
        core._uuid(oid,"order_id")
        core._integer(actor,"actor")
        if target not in self._STATES:
            raise ValueError("invalid status")
        if self.lock.locked():
            return "BUSY"
        async with self.lock:
            if self.ready() is not True or not await authorize():
                return "UNAVAILABLE"
            source=self.source(oid)
            if source is None:
                return "UNAVAILABLE"
            token=self.reserve(oid,target,actor)
            if token is None:
                return "UNAVAILABLE"
            result=await self.apply_status(oid,target,actor,authorize,source)
            if result!="HOLD":
                try:
                    self.finish_reservation(oid,token,result in ("DONE","SESSIONS_UNKNOWN"))
                except Exception:
                    return "HOLD"
            return result

    async def apply_status(self,oid,target,actor,authorize,source):
        lease=None
        dispatched=False
        is_ssh=source["service_type"]=="ssh"
        expected="disabled" if target=="active" else "active"
        with self.master_connection() as db:
            try:
                db.execute("BEGIN IMMEDIATE")
                owned=self.owner(db,source)
                if owned is None or not self.bound(db,oid,source,owned):
                    raise core.OperationConflict("owner unavailable")
                if is_ssh:
                    username=owned.username
                    if owned.hold or owned.status!=self._STATES[expected]:
                        db.rollback()
                        return "STALE"
                    if target=="active" and sshchanges._date(owned.expiry)<=datetime.now().date():
                        db.rollback()
                        return "STALE"
                else:
                    username,ref,meta=owned
                    if meta["status"]!=self._STATES[expected]:
                        db.rollback()
                        return "STALE"
                lease=fence.acquire_in_transaction(db,username,actor="retail",
                    operation_id=f"status:{actor}:{target}:{uuid.uuid4().hex}")
                db.commit()
            except Exception:
                db.rollback()
                return "UNAVAILABLE"
            try:
                if is_ssh:
                    before=await asyncio.wait_for(self.ssh_worker.read_account(username),timeout=15)
                    valid=(type(before) is sshchanges.LinuxAccount and before.uid>=1000
                        and before.expiry==owned.expiry
                        and before.password_status==("P" if expected=="active" else "L"))
                else:
                    before=await asyncio.wait_for(self.port.read(username),timeout=5)
                    valid=(self.matches(before,username,meta,expected)
                        and (target!="active" or self.can_activate(before.payload,meta)))
                if not valid or not await authorize() or not self.bound(db,oid,source,owned,lease):
                    self.release(db,lease)
                    return "STALE"
                log.info("RETAIL_STATUS_DISPATCH actor=%s order=%s target=%s operation=%s",
                         actor,oid,target,lease.operation_id)
                dispatched=True
                if is_ssh:
                    ok,_,_=await self.ssh_worker.run_cmd("sudo","-n","usermod",
                        "-U" if target=="active" else "-L",username)
                    after=await asyncio.wait_for(self.ssh_worker.read_account(username),timeout=15)
                    verified=after==sshchanges.LinuxAccount(before.uid,before.expiry,
                        "P" if target=="active" else "L")
                else:
                    await asyncio.wait_for(self.port.set_status(username,target),timeout=15)
                    after=await asyncio.wait_for(self.port.read(username),timeout=5)
                    verified=self.matches(after,username,meta,target)
                if not verified or not await authorize():
                    raise RuntimeError("unverified status change")
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if not self.bound(db,oid,source,owned,lease):
                        raise core.OperationConflict("status binding changed")
                    changed=db.execute("""UPDATE ssh_accounts SET status=? WHERE username=?
                        AND agent_id=0 AND conn_mode=? AND service_type=? AND status=?""",
                        (self._STATES[target],username,"direct" if is_ssh else "v2ray",
                         source["service_type"],self._STATES[expected])).rowcount
                    if changed!=1:
                        raise core.OperationConflict("status compare and swap failed")
                    fence.release_after_finalization(db,lease)
                log.info("RETAIL_STATUS_COMMITTED actor=%s order=%s target=%s operation=%s",
                         actor,oid,target,lease.operation_id)
                if is_ssh and target=="disabled":
                    try:
                        ok,_,_=await self.ssh_worker.run_cmd("sudo","-n","pkill","-u",str(before.uid))
                        if ok is not True:
                            return "SESSIONS_UNKNOWN"
                    except Exception:
                        return "SESSIONS_UNKNOWN"
                return "DONE"
            except Exception:
                if not dispatched:
                    try:
                        self.release(db,lease)
                        return "UNAVAILABLE"
                    except Exception:
                        pass
                log.warning("RETAIL_STATUS_REQUIRES_REVIEW actor=%s order=%s operation=%s",
                            actor,oid,lease.operation_id)
                return "HOLD"


class Runtime:
    def __init__(self, *, retail_path, master_connection, customer_id=None,
                 ssh_worker, v2ray_worker, port, send_ssh, send_v2ray,
                 redelivery_enabled=False, change_worker=None, send_change=None,
                 ssh_change_worker=None, connection_sender=None, validity_reader=None):
        if customer_id is not None:
            core._integer(customer_id,"telegram_user_id")
        self.path=retail_path
        self.master_connection=master_connection
        self.customer_id=customer_id
        self.ssh=ssh_worker
        self.v2ray=v2ray_worker
        self.port=port
        self.send_ssh=send_ssh
        self.send_v2ray=send_v2ray
        self.connection_sender=connection_sender
        self.validity_reader=validity_reader
        self.redelivery_enabled=redelivery_enabled
        if (change_worker is not None or ssh_change_worker is not None) and not callable(send_change):
            raise TypeError("explicit change notification sender required")
        self.change_worker=change_worker
        self.ssh_change_worker=ssh_change_worker
        self.send_change=send_change
        self.lock=asyncio.Lock()

    def _sender(self, sender, order_id, service_type, kind="DETAILS", *, expected_uid,
                master_db=None, order=None):
        show_validity=(kind=="DETAILS" and service_type in orders._V2RAY
                       and self.validity_reader is not None and order is not None)
        if self.connection_sender is None and not show_validity:
            return sender
        async def send(uid, payload):
            if type(uid) is not int or uid != expected_uid:
                log.warning("RETAIL_CONNECTION_RECIPIENT_MISMATCH")
                return False
            extra={}
            if show_validity:
                extra["validity_text"]=await self.validity_reader(master_db,order,payload)
                if extra["validity_text"] is None:
                    return False
            if self.connection_sender is None:
                return await sender(uid,payload,**extra)
            return await self.connection_sender(uid, payload, order_id=order_id,
                service_type=service_type, kind=kind,**extra)
        return send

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
                                if (not row or (self.customer_id is not None and row["telegram_user_id"]!=self.customer_id)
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
                                    await worker.deliver(r,m,oid,self._sender(sender,oid,row["service_type"],expected_uid=row["telegram_user_id"],master_db=m,order=row))
                        except Exception:
                            # Never log backend credentials, links or invoice text.
                            log.warning("RETAIL_ORDER_FAILED order=%s phase=%s",oid,phase)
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
                        binding=change.load(r,oid,types)
                        if not binding or binding[0]["fulfillment_state"]!=phase:
                            continue
                        uid=binding[0]["telegram_user_id"]
                        if self.customer_id is not None and uid!=self.customer_id:
                            continue
                        if phase=="RUNNING":
                            worker.recover_completed(r,m,oid,uid)
                        elif phase=="WAITING":
                            if types==change._SSH:
                                await worker.process(r,m,oid,uid)
                            else:
                                await worker.process(r,m,oid,uid,self.port)
                        else:
                            await worker.deliver(r,m,oid,uid,self.send_change)
                except Exception:
                    log.warning("RETAIL_CHANGE_FAILED order=%s phase=%s",oid,phase)

    async def redelivery_tick(self):
        with retail.connect(self.path) as r:
            requests=redelivery.pending(r,telegram_user_id=self.customer_id)
        for item in requests:
            oid=item["order_id"]
            try:
                with retail.connect(self.path) as r:
                    kind=item["request_kind"]
                    if kind!="DETAILS" and self.connection_sender is None:
                        continue
                    token=redelivery.claim(r,telegram_user_id=item["telegram_user_id"],order_id=oid,kind=kind)
                    if token is None:
                        continue
                    sent=False
                    try:
                        with self.master_connection() as m:
                            worker,sender=(self.ssh,self.send_ssh) if item["service_type"]=="ssh" else (self.v2ray,self.send_v2ray)
                            row=orders._load(r,oid,orders._SSH if item["service_type"]=="ssh" else orders._V2RAY)
                            sent=await worker.redeliver(r,m,oid,self._sender(sender,oid,item["service_type"],kind,
                                expected_uid=item["telegram_user_id"],master_db=m,order=row))
                    except Exception:
                        log.warning("RETAIL_REDELIVERY_FAILED")
                    redelivery.finish(r,order_id=oid,token=token,sent=sent)
            except Exception:
                log.warning("RETAIL_REDELIVERY_QUEUE_FAILED")


class ConnectionSender:
    """Core-only sender: payloads are passed in memory, never callback data."""

    def __init__(self, bot):
        self.bot=bot

    @staticmethod
    def _fits_text(link):
        # Reserve space for the heading and safety notice within Telegram's
        # 4096-character text limit, counting UTF-16 units conservatively.
        return len(link.encode("utf-16-le")) // 2 <= 3500

    async def _send_link_file(self, uid, link, caption, *, protected, rows=None):
        with io.BytesIO(link.encode("utf-8")) as document:
            await self.bot.send_document(chat_id=uid,document=document,
                filename="nvl-connection.txt",caption=caption,
                protect_content=protected,reply_markup=InlineKeyboardMarkup(rows) if rows else None)
        return True

    async def send(self, uid, payload, *, order_id, service_type, kind="DETAILS", validity_text=None):
        core._integer(uid,"telegram_user_id")
        core._uuid(order_id,"order_id")
        if kind not in ("DETAILS","QR","LINK"):
            raise ValueError("invalid connection action")
        is_ssh=service_type=="ssh"
        if is_ssh:
            if not isinstance(payload,SSHDelivery):
                raise TypeError("structured SSH delivery required")
            connection=payload.connection
            link=connection.npv_uri()
            rows=ssh_connection_action_rows(connection.username,connection.password,
                connection.host,connection.port,qr_callback=f"retail:qr:{order_id}",
                text_callback=f"retail:link:{order_id}")
            rows=[[InlineKeyboardButton("📱 نمایش QR اتصال",style="primary",callback_data=f"retail:qr:{order_id}")],
                  [InlineKeyboardButton("🔗 دریافت لینک اتصال",style="primary",callback_data=f"retail:link:{order_id}")]]+rows[1:]
            text=payload.invoice
            encoder=napsternet_qr_png
        else:
            if service_type not in orders._V2RAY or not isinstance(payload,str) or not payload:
                raise ValueError("invalid subscription delivery")
            link=payload
            rows=[[InlineKeyboardButton("📱 نمایش QR اشتراک",style="primary",callback_data=f"retail:qr:{order_id}")]]
            copy=InlineKeyboardButton("📋 کپی لینک اشتراک",copy_text=CopyTextButton(text=link)) if 1<=len(link)<=256 else InlineKeyboardButton("🔗 دریافت لینک اشتراک",callback_data=f"retail:link:{order_id}")
            rows.append([copy])
            text="🌐 <b>اشتراک شما آماده است.</b>\n\n<code>"+escape(link)+"</code>"
            if validity_text is not None:
                text+="\n\n"+escape(validity_text)
            encoder=subscription_qr_png
        rows.append([InlineKeyboardButton("📚 راهنمای اتصال",callback_data="retail:connecthelp:"+("ssh" if is_ssh else "v2ray"))])
        if kind=="DETAILS":
            if not is_ssh and not self._fits_text(link):
                return await self._send_link_file(uid,link,
                    "اشتراک شما آماده است. برای دریافت نسخه قابل کپی، دکمه دریافت لینک را بزنید."
                    +("\n"+validity_text if validity_text else ""),
                    protected=True,rows=rows)
            await self.bot.send_message(chat_id=uid,text=text,parse_mode="HTML",
                protect_content=True,disable_web_page_preview=True,
                reply_markup=InlineKeyboardMarkup(rows))
            return True
        if kind=="QR":
            try:
                image=await asyncio.to_thread(encoder,link)
                with image:
                    await self.bot.send_photo(chat_id=uid,photo=image,
                        caption=("📱 QR اتصال SSH" if is_ssh else "📱 QR اشتراک V2Ray")
                            +"\nبا برنامه سازگار اسکن کنید؛ لینک را فقط نزد خود نگه دارید.",
                        protect_content=True,reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("🔗 دریافت لینک",callback_data=f"retail:link:{order_id}")]]))
                return True
            except Exception:
                log.warning("RETAIL_CONNECTION_QR_FAILED")
        # Explicit owner-requested LINK export is copyable in Telegram.
        # QR fallback stays protected; offer an explicit export action instead.
        protected=kind!="LINK"
        heading=("نمایش QR ممکن نشد. برای دریافت نسخه قابل کپی، از دکمه زیر استفاده کنید."
                 if protected else "🔗 لینک اتصال\nاین لینک محرمانه است؛ آن را برای دیگران ارسال نکنید.")
        fallback_rows=([[InlineKeyboardButton("🔗 دریافت لینک قابل کپی",
                         callback_data=f"retail:link:{order_id}")]] if protected else None)
        if not self._fits_text(link):
            return await self._send_link_file(uid,link,heading,protected=protected,rows=fallback_rows)
        await self.bot.send_message(chat_id=uid,text=heading+"\n\n<code>"+escape(link)+"</code>",
            parse_mode="HTML",protect_content=protected,disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(fallback_rows) if fallback_rows else None)
        return True


async def loop(runtime):
    while True:
        try:
            await runtime.tick()
        except Exception:
            log.warning("RETAIL_TICK_FAILED")
        await asyncio.sleep(15)


_INBOUND_KEY = "retail_v2ray_inbounds_v1"

def _tag_list(value):
    if (type(value) not in (list, tuple) or not value
            or any(type(t) is not str or not t or t.strip()!=t or len(t)>256
                   or any(ord(c)<32 or ord(c)==127 for c in t) for t in value)
            or len(set(value))!=len(value)):
        raise ValueError("explicit inbound tags required")
    return tuple(value)


class InboundManager:
    """Backend-bound policy, stored using the existing Core settings table."""
    def __init__(self, *, port, fallback, master_connection, ready, guard):
        self.port=port
        self.fallback=_tag_list(fallback)
        self.master_connection=master_connection
        self.ready=ready
        self.guard=guard

    def selected(self, conn):
        row=conn.execute("SELECT value FROM settings WHERE key=?", (_INBOUND_KEY,)).fetchone()
        if row is None:
            return self.fallback
        value=json.loads(row[0])
        if type(value) is not dict or value.get("backend_id")!=self.port.backend_id:
            raise ValueError("inbound policy backend mismatch")
        return _tag_list(value.get("tags"))

    @staticmethod
    def token(tag, protocol):
        return hashlib.sha256(json.dumps([tag,protocol],ensure_ascii=True).encode()).hexdigest()[:24]

    async def snapshot(self):
        if self.ready() is not True:
            raise RuntimeError("retail backend unavailable")
        catalog=await self.port.list_inbounds()
        if self.ready() is not True:
            raise RuntimeError("retail backend changed")
        with self.master_connection() as conn:
            selected=self.selected(conn)
        return catalog, selected

    async def set_tag(self, token, enabled, authorize):
        if type(enabled) is not bool or self.ready() is not True:
            raise ValueError("invalid inbound action")
        catalog=await self.port.list_inbounds()
        if await authorize() is not True or self.ready() is not True:
            raise RuntimeError("retail administration unavailable")
        with self.master_connection() as conn:
            if conn.in_transaction:
                raise RuntimeError("inbound settings require idle connection")
            conn.execute("BEGIN IMMEDIATE")
            try:
                self.guard(conn)
                selected=list(self.selected(conn))
                candidates=dict(catalog)
                for tag in selected:
                    candidates.setdefault(tag, "missing")
                matches=[tag for tag,protocol in candidates.items() if self.token(tag,protocol)==token]
                if len(matches)!=1:
                    raise ValueError("stale inbound selection")
                tag=matches[0]
                if enabled:
                    if tag not in catalog:
                        raise ValueError("inbound unavailable")
                    if tag not in selected:
                        selected.append(tag)
                elif tag in selected:
                    selected.remove(tag)
                selected=_tag_list(selected)
                if self.ready() is not True:
                    raise RuntimeError("retail backend changed")
                conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)",
                    (_INBOUND_KEY,json.dumps(dict(backend_id=self.port.backend_id,tags=list(selected)))))
                conn.commit()
            except BaseException:
                conn.rollback()
                raise


def config(env,legacy_token):
    """All values are explicit operator configuration; no fallback to main bot."""
    if env.get("NVL_RETAIL_ENABLED")!="1":
        return None
    token=env.get("NVL_RETAIL_TOKEN","")
    if not token or token==legacy_token:
        raise ValueError("independent Retail bot token required")
    tags=list(_tag_list(json.loads(env["NVL_RETAIL_INBOUND_TAGS"])))
    return dict(token=token,tags=tags,
        backend_id=env["NVL_RETAIL_BACKEND_ID"],base=env["NVL_RETAIL_SUBSCRIPTION_BASE"],
        retail_path=env["NVL_RETAIL_DB"])


async def start_stage(app, *, env, legacy_token, master_path, master_connection,
                      setting, guard, route, schedule, run_cmd, sync_limit, invoice,
                      build_delivery=None):
    """Connect existing Core helpers and a dedicated Retail sending client.

    Called by the existing Core lifecycle when Retail is enabled.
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
        # Stop further claims if the Retail flag or Marzban binding changes.
        return (env.get("NVL_RETAIL_ENABLED")=="1"
                and tuple(setting(k,"") for k in ("marzban_url","marzban_username","marzban_password"))==credentials)

    def authorize(conn,*args):
        # The existing failover guard and Retail switch are both required.
        guard(conn)
        return ready()

    with retail.connect(cfg["retail_path"]) as r:
        rich_delivery=store.connection_actions_supported(r) and build_delivery is not None
    sw=ssh.SSHFulfillment(ready=ready,assert_write_allowed=guard,route=route,
        schedule=schedule,run_cmd=run_cmd,sync_limit=sync_limit,build_invoice=invoice,
        build_delivery=build_delivery if rich_delivery else None)
    inbound_manager=InboundManager(port=port,fallback=cfg["tags"],
        master_connection=master_connection,ready=ready,guard=guard)
    vw=orders.MarzbanFulfillment(adapter_options=dict(backend_id=cfg["backend_id"],
        calendar_zone="Asia/Tehran",subscription_base=cfg["base"],
        approved_subscription_origins=[cfg["base"]],authorize=authorize),
        inbound_tags=cfg["tags"],ready=ready,tag_provider=inbound_manager.selected)
    bot=Bot(cfg["token"])
    try:
        await bot.initialize()
        if bot.id==app.bot.id:
            raise ValueError("Retail identity must differ from the main bot")

        async def send_ssh(uid,text):
            core._integer(uid,"telegram_user_id")
            await bot.send_message(chat_id=uid,text=text,parse_mode="HTML",protect_content=True)
            return True

        async def send_v2ray(uid,text,*,validity_text=None):
            core._integer(uid,"telegram_user_id")
            await bot.send_message(chat_id=uid,text="اشتراک شما آماده است.\n"+text+("\n\n"+validity_text if validity_text else ""),
                                   parse_mode=None,protect_content=True,disable_web_page_preview=True)
            return True

        async def send_change(uid,text):
            core._integer(uid,"telegram_user_id")
            await bot.send_message(chat_id=uid,text=text,parse_mode=None)
            return True

        change_worker=v2changes.Worker(adapter_options=vw.options,ready=ready)
        ssh_change_worker=sshchanges.Worker(
            ready=ready,guard=guard,route=route,schedule=schedule,run_cmd=run_cmd)
        runtime=Runtime(retail_path=cfg["retail_path"],master_connection=master_connection,
            ssh_worker=sw,v2ray_worker=vw,port=port,
            send_ssh=send_ssh,send_v2ray=send_v2ray,redelivery_enabled=True,
            change_worker=change_worker,send_change=send_change,
            ssh_change_worker=ssh_change_worker,
            connection_sender=ConnectionSender(bot).send if rich_delivery else None,
            validity_reader=lambda db,row,link:verified_v2ray_validity(vw,port,db,row,link))
        from nvl_retail_notifications import LifecycleReminders
        reminders=LifecycleReminders(path=cfg["retail_path"],master_connection=master_connection,
            ssh_worker=ssh_change_worker,v2ray_worker=change_worker,port=port,bot=bot,ready=ready)
        async def run():
            task=asyncio.create_task(reminders.run())
            try:
                await loop(runtime)
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                await bot.shutdown()
        app.bot_data["retail_admin_status"] = AdminStatusManager(path=cfg["retail_path"],
            master_connection=master_connection,worker=change_worker,port=port,ready=ready,
            guard=guard,lock=runtime.lock,ssh_worker=ssh_change_worker)
        app.bot_data["retail_admin_usage"] = AdminUsageReader(path=cfg["retail_path"],
            master_connection=master_connection,worker=change_worker,port=port,ready=ready)
        app.bot_data["retail_inbound_manager"] = inbound_manager
        app.bot_data["retail_sender"] = bot
        app.bot_data["retail_stage_task"]=asyncio.create_task(run())
    except BaseException:
        await bot.shutdown()
        raise


async def stop_stage(app):
    app.bot_data.pop("retail_admin_status", None)
    app.bot_data.pop("retail_admin_usage", None)
    app.bot_data.pop("retail_inbound_manager", None)
    app.bot_data.pop("retail_sender", None)
    task=app.bot_data.pop("retail_stage_task",None)
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
