"""Core-only SSH renewal. Existing Linux account only; never recreate or unlock.

Requires an isolated staging Core until all shared mutation paths participate
in the fence. Linux reads return only expiry, UID and password status.
"""
import asyncio
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import logging
import os
import pwd

import nvl_retail_core_contract as core
import nvl_retail_fulfillment as creation
import nvl_retail_fenced_adapter as names
import nvl_retail_change_execution as change
import nvl_shared_account_fence as fence

log=logging.getLogger(__name__)
_ACTIVE="🟢 فعال"
_INACTIVE="🔴 غیرفعال"
_EPOCH=date(1970,1,1)


def _date(value):
    parsed=date.fromisoformat(value)
    if parsed.isoformat()!=value:
        raise ValueError("invalid expiry date")
    return parsed


def _epoch(value):
    return (value-_EPOCH).days*86400


@dataclass(frozen=True)
class LinuxAccount:
    uid: int
    expiry: str
    password_status: str


async def _read_output(*args):
    """Fixed read-only commands; do not log output, stderr or exceptions."""
    process=await asyncio.create_subprocess_exec(*args,stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,env=dict(os.environ,LC_ALL="C",LANG="C"))
    try:
        out,_=await asyncio.wait_for(process.communicate(),timeout=10)
        if process.returncode!=0 or len(out)>8192:
            raise RuntimeError("Linux read failed")
        return out.decode("utf-8",errors="strict")
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def read_linux_account(username):
    if (type(username) is not str or fence._key(username)!=username
            or not (username.startswith("rt_") or names.readable_username(username))):
        raise ValueError("invalid Retail identity")
    account=pwd.getpwnam(username)
    if account.pw_uid<1000 or account.pw_shell!="/bin/false":
        raise RuntimeError("unexpected Linux account")
    aging=await _read_output("sudo","-n","chage","-l","-i",username)
    expiry=[line.split(":",1)[1].strip() for line in aging.splitlines()
            if line.split(":",1)[0].strip()=="Account expires" and ":" in line]
    if len(expiry)!=1:
        raise RuntimeError("Linux expiry unavailable")
    _date(expiry[0])
    fields=(await _read_output("sudo","-n","passwd","-S",username)).split()
    if len(fields)<2 or fields[0]!=username or fields[1] not in ("P","L","NP"):
        raise RuntimeError("Linux password status unavailable")
    after=pwd.getpwnam(username)
    if after.pw_uid!=account.pw_uid or after.pw_shell!=account.pw_shell:
        raise RuntimeError("Linux identity changed")
    return LinuxAccount(account.pw_uid,expiry[0],fields[1])


@dataclass(frozen=True)
class Account:
    username: str
    ref: str
    expiry: str
    created: str
    hold: int
    deadline: str | None
    duration: int | None
    status: str
    host: str
    users: int


@dataclass(frozen=True)
class Plan:
    request: core.OperationRequest
    account: Account
    expected_linux: str
    target_linux: str
    target_visible: str
    target_duration: int | None


class Worker:
    def __init__(self, *, ready, guard, route, schedule, run_cmd,
                 read_account=read_linux_account, clock=datetime.now):
        for callback in (ready,guard,route,schedule,run_cmd,read_account,clock):
            if not callable(callback):
                raise TypeError("explicit Core callback required")
        self.ready,self.guard,self.route,self.schedule=ready,guard,route,schedule
        self.run_cmd,self.read_account,self.clock=run_cmd,read_account,clock

    def _owner(self,db,source):
        original=creation._request(source)
        identity=creation._stored_ssh_identity(db,original)
        if identity is None or source["service_ref"]!=identity[1]:
            return None
        username,ref=identity
        row=db.execute("""SELECT o.request_json,o.fingerprint,o.state,o.service_ref,
            s.username,s.customer_id,s.state,a.expire_date,a.creation_date,
            a.hold_active,a.hold_deadline,a.hold_duration_days,a.status,a.host,a.users_limit
            FROM retail_core_operations o JOIN retail_ssh_ownership s ON s.operation_id=o.operation_id
            JOIN ssh_accounts a ON a.username=s.username
            WHERE o.operation_id=? AND o.customer_id=? AND s.service_ref=?
            AND a.agent_id=0 AND a.service_type='ssh' AND a.conn_mode='direct'
            AND a.password IS NOT NULL AND a.password<>''""",
            (original.operation_id,original.customer_id,ref)).fetchone()
        if row is None or tuple(row[:7])!=(original.canonical_json(),original.fingerprint(),
                "SUCCEEDED",ref,username,original.customer_id,"ACTIVE"):
            return None
        account=Account(username,ref,*row[7:])
        if (account.status not in (_ACTIVE,_INACTIVE) or not account.host
                or account.hold not in (0,1) or account.users!=source["users_limit"]):
            return None
        return account

    def _plan(self,row,account):
        now=self.clock()
        current=_date(account.expiry)
        days=row["duration_days"]
        if account.hold:
            # Preserve the original deadline and unused days; do not activate.
            if account.status!=_ACTIVE or not account.deadline or not account.duration:
                raise ValueError("invalid hold state")
            deadline=datetime.fromisoformat(account.deadline)
            if deadline.tzinfo is not None or deadline<=now:
                raise ValueError("hold activation pending")
            created=datetime.combine(_date(account.created),datetime.min.time())
            old=self.schedule(account.duration,created)
            target=self.schedule(account.duration+days,created)
            if (old.visible_expire_date!=account.expiry
                    or datetime.fromisoformat(old.hold_deadline).date()!=deadline.date()
                    or target.hold_deadline!=old.hold_deadline):
                raise ValueError("hold schedule mismatch")
            expected,target_value=account.duration,account.duration+days
            expected_linux,target_linux=old.linux_expire_date,target.linux_expire_date
            visible,duration=target.visible_expire_date,target_value
            kind="hold_days"
        else:
            # A future-dated inactive account may be administratively disabled.
            # Even an expired one must pass the unlocked Linux password check.
            if account.status==_INACTIVE and current>=now.date():
                raise ValueError("inactive account requires review")
            new=max(current,now.date())+timedelta(days=days)
            expected,target_value=_epoch(current),_epoch(new)
            expected_linux,target_linux=account.expiry,new.isoformat()
            visible,duration=new.isoformat(),None
            kind="expiry_epoch"
        _date(expected_linux)
        _date(target_linux)
        req=core.OperationRequest(operation_id=row["operation_id"],order_id=row["id"],
            customer_id=row["customer_id"],product_version_id=row["change_option_id"],
            service_type="ssh",action="renew",service_ref=account.ref,value_kind=kind,
            expected_value=expected,target_value=target_value)
        return Plan(req,account,expected_linux,target_linux,visible,duration)

    def _bound(self,r,m,row,source,plan,uid,lease=None):
        self.guard(m)
        current=change.load(r,row["id"],change._SSH)
        if (self.ready() is not True or current is None or current[1]!=source
                or current[0]["telegram_user_id"]!=uid
                or current[0]["fulfillment_state"]!="RUNNING"
                or any(current[0][key]!=row[key] for key in ("operation_id","customer_id","action",
                    "change_option_id","duration_days","price_toman","source_order_id"))
                or self._owner(m,source)!=plan.account
                or self.route(m)!=plan.account.host):
            return False
        if plan.account.hold and datetime.fromisoformat(plan.account.deadline)<=self.clock():
            return False
        return lease is None or fence.assert_held(m,lease)

    def _prepare(self,r,m,row,source,uid):
        if m.in_transaction:
            raise RuntimeError("idle Master connection required")
        m.execute("BEGIN IMMEDIATE")
        try:
            account=self._owner(m,source)
            if account is None:
                raise core.OperationConflict("source ownership mismatch")
            plan=self._plan(row,account)
            if not self._bound(r,m,row,source,plan,uid):
                raise core.OperationConflict("renewal admission denied")
            req=plan.request
            if m.execute("SELECT 1 FROM retail_core_operations WHERE operation_id=? OR order_id=?",
                         (req.operation_id,req.order_id)).fetchone():
                raise core.OperationConflict("existing operation requires reconciliation")
            lease=fence.acquire_in_transaction(m,account.username,actor="retail",operation_id=req.operation_id)
            if core.register(m,req).state!="PENDING" or not core.claim(m,req.operation_id,req.customer_id):
                raise core.OperationConflict("renewal claim conflict")
            m.commit()
            return plan,lease
        except BaseException:
            m.rollback()
            raise

    def _finalize(self,r,m,row,source,plan,uid,lease):
        m.execute("BEGIN IMMEDIATE")
        try:
            if not self._bound(r,m,row,source,plan,uid,lease):
                raise core.OperationConflict("renewal binding changed")
            a=plan.account
            if a.hold:
                count=m.execute("""UPDATE ssh_accounts SET expire_date=?,hold_duration_days=?
                    WHERE username=? AND agent_id=0 AND service_type='ssh' AND hold_active=1""",
                    (plan.target_visible,plan.target_duration,a.username)).rowcount
            else:
                count=m.execute("""UPDATE ssh_accounts SET expire_date=?,status=?
                    WHERE username=? AND agent_id=0 AND service_type='ssh' AND hold_active=0""",
                    (plan.target_visible,_ACTIVE,a.username)).rowcount
            if count!=1:
                raise core.OperationConflict("renewal account update failed")
            check=self._owner(m,source)
            if (check is None or check.expiry!=plan.target_visible or check.host!=a.host
                    or check.users!=a.users or check.hold!=a.hold or check.deadline!=a.deadline
                    or check.duration!=(plan.target_duration if a.hold else a.duration)
                    or check.status!=_ACTIVE):
                raise core.OperationConflict("renewal final metadata mismatch")
            req=plan.request
            core.mark_succeeded(m,req.operation_id,req.customer_id,a.ref)
            fence.release_after_finalization(m,lease)
            m.commit()
        except BaseException:
            m.rollback()
            raise

    def _completed(self,m,row,source):
        account=self._owner(m,source)
        if account is None:
            return False
        saved=m.execute("""SELECT request_json,fingerprint,state,service_ref,target_ref
            FROM retail_core_operations WHERE operation_id=? AND customer_id=?""",
            (row["operation_id"],row["customer_id"])).fetchone()
        if saved is None or tuple(saved[2:])!=("SUCCEEDED",account.ref,account.ref):
            return False
        try:
            req=core.OperationRequest(**json.loads(saved[0]))
        except (ValueError,TypeError):
            return False
        if req.canonical_json()!=saved[0] or req.fingerprint()!=saved[1]:
            return False
        if (req.operation_id,req.order_id,req.customer_id,req.product_version_id,req.service_type,req.action,req.service_ref)!=(
                row["operation_id"],row["id"],row["customer_id"],row["change_option_id"],"ssh","renew",account.ref):
            return False
        # The original hold may legitimately activate after Core commit.
        # The immutable journal proves finalization; do not rewrite Linux.
        if req.value_kind=="hold_days":
            return req.target_value-req.expected_value==row["duration_days"]
        return (req.value_kind=="expiry_epoch" and req.expected_value%86400==0
                and req.target_value%86400==0
                and req.target_value-req.expected_value>=row["duration_days"]*86400)

    async def process(self,r,m,order_id,uid):
        if self.ready() is not True:
            return "UNAVAILABLE"
        binding=change.claim(r,order_id,uid,change._SSH)
        if binding is None:
            return "NOT_CLAIMED"
        row,source=binding
        plan=None
        success=False
        try:
            plan,lease=self._prepare(r,m,row,source,uid)
            a=plan.account
            before=await self.read_account(a.username)
            if (type(before) is not LinuxAccount or before.uid<1000
                    or before.password_status!="P" or before.expiry!=plan.expected_linux
                    or not self._bound(r,m,row,source,plan,uid,lease)):
                raise RuntimeError("Linux precondition failed")
            if before.expiry!=plan.target_linux:
                ok,_,_=await self.run_cmd("sudo","-n","usermod","-e",plan.target_linux,a.username)
                if ok is not True:
                    raise RuntimeError("Linux renewal uncertain")
            after=await self.read_account(a.username)
            if after!=LinuxAccount(before.uid,plan.target_linux,"P"):
                raise RuntimeError("Linux verification failed")
            self._finalize(r,m,row,source,plan,uid,lease)
            success=True
        except Exception:
            log.warning("RETAIL_SSH_RENEWAL_REQUIRES_REVIEW")
            if plan is not None:
                req=plan.request
                record=core.get_operation(m,req.operation_id,req.customer_id)
                if record and record.state=="RUNNING":
                    with m:
                        m.execute("BEGIN IMMEDIATE")
                        core.mark_uncertain(m,req.operation_id,req.customer_id,"BACKEND_UNCERTAIN")
        # No rollback of an uncertain Linux write; retain fence. If Core
        # committed, a Retail commit failure leaves RUNNING for recovery.
        if success or self._completed(m,row,source):
            change.transition(r,order_id,uid,"RUNNING","READY",change._SSH)
            return "READY"
        change.transition(r,order_id,uid,"RUNNING","HOLD",change._SSH)
        return "HOLD"

    def recover_completed(self,r,m,order_id,uid):
        binding=change.load(r,order_id,change._SSH)
        if (not binding or binding[0]["telegram_user_id"]!=uid
                or binding[0]["fulfillment_state"]!="RUNNING" or not self._completed(m,*binding)):
            return False
        return change.transition(r,order_id,uid,"RUNNING","READY",change._SSH)

    async def deliver(self,r,m,order_id,uid,send_private):
        binding=change.load(r,order_id,change._SSH)
        if (self.ready() is not True or not binding or binding[0]["telegram_user_id"]!=uid
                or binding[0]["fulfillment_state"]!="READY" or not self._completed(m,*binding)):
            return False
        try:
            if await send_private(uid,"اشتراک شما تمدید شد.") is not True:
                return False
        except Exception:
            return False
        return change.transition(r,order_id,uid,"READY","DELIVERED",change._SSH)
