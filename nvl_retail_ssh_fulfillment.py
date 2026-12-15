"""Core-side fulfillment for paid SSH orders using existing NVL primitives.

No direct shell access in the public shop. The caller injects the existing
Core command runner, routing guard, hidden-hold schedule and PAM limit sync.
No automatic retries, deletion or credential logging after uncertain effects.
"""
from datetime import datetime
import secrets

import nvl_retail_core_contract as core
import nvl_retail_fulfillment as orders
import nvl_retail_fenced_adapter as names
import nvl_shared_account_fence as fence

_RESERVED="⏳ درحال ساخت"
_ACTIVE="🟢 فعال"
_REQUIRED={"username","password","expire_date","creation_date","users_limit",
           "status","agent_id","conn_mode","service_type","hold_active",
           "hold_deadline","hold_duration_days","host"}


def held_validity_display(deadline, duration, *, now=None):
    """The visible expiry is provisional until first connection or deadline."""
    try:
        until=datetime.fromisoformat(deadline)
        current=now if now is not None else datetime.now()
        if type(duration) is not int or duration<=0 or until.tzinfo is not None:
            raise ValueError("invalid hold")
        if until<=current:
            return ("در انتظار ثبت فعال‌سازی", "در انتظار تأیید اعتبار")
        return ("پس از فعال‌سازی مشخص می‌شود", f"{duration} روز رزرو شده")
    except (ValueError,TypeError):
        return ("نامشخص", "در انتظار تأیید اعتبار")


def install_schema(conn):
    if not conn.in_transaction:
        raise RuntimeError("explicit migration transaction required")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0]!=1:
        raise RuntimeError("foreign keys required")
    if not _REQUIRED.issubset({r[1] for r in conn.execute("PRAGMA table_info(ssh_accounts)")}):
        raise RuntimeError("incompatible master schema")
    core.install_schema(conn)
    fence.install_schema(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS retail_ssh_ownership (
        service_ref TEXT PRIMARY KEY NOT NULL, username TEXT UNIQUE NOT NULL,
        operation_id TEXT UNIQUE NOT NULL REFERENCES retail_core_operations(operation_id),
        customer_id INTEGER NOT NULL CHECK(customer_id>0),
        state TEXT NOT NULL CHECK(state IN ('RESERVED','ACTIVE'))
    )""")


class SSHFulfillment:
    def __init__(self, *, ready, assert_write_allowed, route, schedule,
                 run_cmd, sync_limit, build_invoice, build_delivery=None):
        for callback in (ready,assert_write_allowed,route,schedule,run_cmd,sync_limit,build_invoice):
            if not callable(callback):
                raise TypeError("explicit Core callback required")
        self.ready=ready
        self.assert_write_allowed=assert_write_allowed
        self.route=route
        self.schedule=schedule
        self.run_cmd=run_cmd
        self.sync_limit=sync_limit
        self.build_invoice=build_invoice
        self.build_delivery=build_delivery
        if build_delivery is not None and not callable(build_delivery):
            raise TypeError("explicit delivery callback required")

    def _paid(self, db, req):
        row=orders._load(db,req.order_id,orders._SSH)
        return bool(row and orders._request(row)==req and row["fulfillment_state"]=="RUNNING")

    def _reserve(self, db, retail_db, req, ref):
        if db.in_transaction:
            raise RuntimeError("idle Master connection required")
        db.execute("BEGIN IMMEDIATE")
        try:
            self.assert_write_allowed(db)
            host=self.route(db)
            if not host or not self._paid(retail_db,req):
                raise RuntimeError("SSH admission denied")
            if db.execute("SELECT 1 FROM retail_core_operations WHERE operation_id=? OR order_id=?",
                          (req.operation_id,req.order_id)).fetchone():
                raise core.OperationConflict("existing order requires journal lookup")
            username=names._next_retail_username(db,req)
            if db.execute("SELECT 1 FROM ssh_accounts WHERE lower(username)=?",(username,)).fetchone():
                raise core.OperationConflict("account already exists")
            if core.register(db,req).state!="PENDING":
                raise core.OperationConflict("operation already exists")
            lease=fence.acquire_in_transaction(db,username,actor="retail",operation_id=req.operation_id)
            db.execute("""INSERT INTO ssh_accounts
                (username,password,expire_date,creation_date,users_limit,status,agent_id,
                 conn_mode,service_type,hold_active)
                VALUES(?,'','','',0,?,0,'direct','ssh',0)""",(username,_RESERVED))
            db.execute("""INSERT INTO retail_ssh_ownership
                (service_ref,username,operation_id,customer_id,state)
                VALUES(?,?,?,?,'RESERVED')""",(ref,username,req.operation_id,req.customer_id))
            if not core.claim(db,req.operation_id,req.customer_id):
                raise core.OperationConflict("claim conflict")
            db.commit()
            return username,lease,host
        except BaseException:
            db.rollback()
            raise

    def _bound(self,db,retail_db,req,username,ref,lease,host):
        self.assert_write_allowed(db)
        row=db.execute("""SELECT username,operation_id,customer_id,state
            FROM retail_ssh_ownership WHERE service_ref=?""",(ref,)).fetchone()
        acct=db.execute("""SELECT agent_id,service_type,status,conn_mode
            FROM ssh_accounts WHERE username=?""",(username,)).fetchone()
        return (self._paid(retail_db,req) and self.ready() is True
                and self.route(db)==host and fence.assert_held(db,lease)
                and row is not None and tuple(row)==(username,req.operation_id,req.customer_id,"RESERVED")
                and acct is not None and tuple(acct)==(0,"ssh",_RESERVED,"direct"))

    async def process(self,retail_db,db,order_id):
        core._uuid(order_id,"order_id")
        if self.ready() is not True:
            return "UNAVAILABLE"
        req=orders._claim(retail_db,order_id,orders._SSH)
        if req is None:
            return "NOT_CLAIMED"
        _,ref=orders._identity(req)
        # Password is random, never taken from Telegram or logged. The existing
        # Master account stores it for the existing invoice and maintenance paths.
        password=secrets.token_urlsafe(15)
        created=datetime.now()
        try:
            sched=self.schedule(req.duration_days,created)
            username,lease,host=self._reserve(db,retail_db,req,ref)
            if not self._bound(db,retail_db,req,username,ref,lease,host):
                raise RuntimeError("SSH dispatch denied")
            ok,_,_=await self.run_cmd("sudo","useradd","-s","/bin/false","-e",
                                     sched.linux_expire_date,username)
            if ok is not True:
                raise RuntimeError("SSH creation uncertain")
            ok,_,_=await self.run_cmd("sudo","chpasswd",
                                     input_data=f"{username}:{password}\n".encode())
            if ok is not True or await self.sync_limit(username,req.users_limit) is not True:
                raise RuntimeError("SSH setup uncertain")
            ok,_,_=await self.run_cmd("id","-u",username)
            if ok is not True:
                raise RuntimeError("SSH verification failed")
            db.execute("BEGIN IMMEDIATE")
            try:
                if not self._bound(db,retail_db,req,username,ref,lease,host):
                    raise RuntimeError("SSH finalization denied")
                n=db.execute("""UPDATE ssh_accounts SET password=?,expire_date=?,creation_date=?,
                    users_limit=?,status=?,host=?,hold_active=1,hold_deadline=?,hold_duration_days=?
                    WHERE username=? AND agent_id=0 AND service_type='ssh' AND status=?""",
                    (password,sched.visible_expire_date,created.strftime("%Y-%m-%d"),
                     req.users_limit,_ACTIVE,host,sched.hold_deadline,req.duration_days,
                     username,_RESERVED)).rowcount
                if n!=1:
                    raise core.OperationConflict("SSH reservation changed")
                if db.execute("""UPDATE retail_ssh_ownership SET state='ACTIVE'
                    WHERE service_ref=? AND state='RESERVED'""",(ref,)).rowcount!=1:
                    raise core.OperationConflict("SSH owner changed")
                core.mark_succeeded(db,req.operation_id,req.customer_id,ref)
                fence.release_after_finalization(db,lease)
                db.commit()
            except BaseException:
                db.rollback()
                raise
        except Exception:
            # Never delete a possibly created Linux account or release its
            # reservation on ambiguous failure. Human reconciliation required.
            record=core.get_operation(db,req.operation_id,req.customer_id)
            if record and record.state=="RUNNING":
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    core.mark_uncertain(db,req.operation_id,req.customer_id,"BACKEND_UNCERTAIN")
            orders._finish(retail_db,req,"HOLD")
            return "HOLD"
        orders._finish(retail_db,req,"READY",ref)
        return "READY"

    def _verified(self,db,req,ref):
        identity=orders._stored_ssh_identity(db,req)
        if identity is None or ref!=identity[1]:
            return False
        username=identity[0]
        row=db.execute("""SELECT o.request_json,o.fingerprint,o.state,o.service_ref,
            s.username,s.customer_id,s.state,a.agent_id,a.service_type,a.status,a.password
            FROM retail_core_operations o JOIN retail_ssh_ownership s ON s.operation_id=o.operation_id
            JOIN ssh_accounts a ON a.username=s.username
            WHERE o.operation_id=? AND o.customer_id=? AND s.service_ref=?""",
            (req.operation_id,req.customer_id,ref)).fetchone()
        return bool(row and tuple(row[:10])==(req.canonical_json(),req.fingerprint(),
            "SUCCEEDED",ref,username,req.customer_id,"ACTIVE",0,"ssh",_ACTIVE) and row[10])

    def recover_completed(self,retail_db,db,order_id):
        order=orders._load(retail_db,order_id,orders._SSH)
        if not order or order["fulfillment_state"]!="RUNNING":
            return False
        req=orders._request(order)
        _,ref=orders._identity(req)
        if not self._verified(db,req,ref):
            return False
        orders._finish(retail_db,req,"READY",ref)
        return True

    async def _delivery(self, db, req, ref, username):
        from ssh_credential_ui import SSHDelivery
        if orders._stored_ssh_identity(db,req)!=(username,ref) or self.ready() is not True:
            return None
        invoice=await (self.build_delivery or self.build_invoice)(username)
        if (orders._stored_ssh_identity(db,req)!=(username,ref)
                or not self._verified(db,req,ref) or self.ready() is not True):
            return None
        if isinstance(invoice,SSHDelivery):
            row=db.execute("SELECT password FROM ssh_accounts WHERE username=?",(username,)).fetchone()
            if (not row or invoice.connection.username!=username
                    or invoice.connection.password!=row[0] or not invoice.invoice.strip()):
                return None
            return invoice
        return invoice if isinstance(invoice,str) and invoice.strip() else None

    async def deliver(self,retail_db,db,order_id,send_private):
        order=orders._load(retail_db,order_id,orders._SSH)
        if not order or order["fulfillment_state"]!="READY":
            return False
        req=orders._request(order)
        if not self._verified(db,req,order["service_ref"]):
            return False
        identity=orders._stored_ssh_identity(db,req)
        if identity is None:
            return False
        username,_=identity
        try:
            invoice=await self._delivery(db,req,order["service_ref"],username)
            if invoice is None:
                return False
            if await send_private(order["telegram_user_id"],invoice) is not True:
                return False
        except Exception:
            return False
        with orders.store._write(retail_db):
            return retail_db.execute("""UPDATE orders SET fulfillment_state='DELIVERED'
                WHERE id=? AND fulfillment_state='READY' AND service_ref=?""",
                (order_id,order["service_ref"])).rowcount==1

    async def redeliver(self,retail_db,db,order_id,send_private):
        """Send a fresh invoice only for the existing verified owner."""
        order=orders._load(retail_db,order_id,orders._SSH)
        if not order or order["fulfillment_state"]!="DELIVERED" or self.ready() is not True:
            return False
        req=orders._request(order)
        if not self._verified(db,req,order["service_ref"]):
            return False
        identity=orders._stored_ssh_identity(db,req)
        if identity is None:
            return False
        username,_=identity
        try:
            invoice=await self._delivery(db,req,order["service_ref"],username)
            if invoice is None:
                return False
            return await send_private(order["telegram_user_id"],invoice) is True
        except Exception:
            return False
