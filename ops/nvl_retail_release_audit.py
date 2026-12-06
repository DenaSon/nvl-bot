"""Read-only NVL Retail release audit. No credentials, account names or IDs
are printed. Run against stopped staging databases or coordinated backups.

This is evidence gathering, not approval for production. It cannot verify
external Linux/Marzban state, every Legacy mutation path, or deployment.
"""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3

import nvl_retail_store as store
from nvl_superadmin_access import REVOKED_LEGACY_ADMIN_ID

_MASTER={"ssh_accounts","settings","host_pool","failover_operations",
         "bot_access","retail_core_operations","retail_master_ownership",
         "retail_marzban_execution","retail_ssh_ownership","nvl_shared_account_fence"}
_RETAIL={"customers","products","orders","payments","receipt_settings",
         "bank_receipts","receipt_admin_notices","retail_redelivery","retail_change_options"}


@contextmanager
def _read(path):
    resolved=Path(path).resolve(strict=True)
    conn=sqlite3.connect(resolved.as_uri()+"?mode=ro",uri=True,timeout=3)
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


def _tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _count(conn,sql,params=()):
    return conn.execute(sql,params).fetchone()[0]


def audit(retail_path,master_path):
    rp,mp=Path(retail_path),Path(master_path)
    if not rp.is_absolute() or not mp.is_absolute() or rp.samefile(mp):
        raise ValueError("two distinct absolute database files required")
    result={"checks":{},"counts":{},"blockers":[],
            "production_ready":False,"local_data_clear":False,
            "external_gates":["legacy_account_mutation_coverage",
                "real_backend_and_relay_validation","release_manifest_and_runtime_isolation",
                "controlled_purchase_and_delivery_test","owner_approval"],
            "scope":"read-only local data; run with writers stopped or on coordinated backups"}
    checks,counts,blockers=result["checks"],result["counts"],result["blockers"]
    with _read(rp) as r,_read(mp) as m:
        checks["retail_identity"]=(_count(r,"PRAGMA application_id")==store.APP_ID
            and _count(r,"PRAGMA user_version")==store.SCHEMA_VERSION)
        checks["retail_tables"]=_RETAIL<=_tables(r)
        checks["master_tables"]=_MASTER<=_tables(m)
        checks["master_not_retail"]=_count(m,"PRAGMA application_id")!=store.APP_ID
        checks["retail_integrity"]=_count(r,"PRAGMA quick_check(1)")=="ok"
        checks["master_integrity"]=_count(m,"PRAGMA quick_check(1)")=="ok"
        if not all(checks.values()):
            blockers.extend(k for k,v in checks.items() if not v)
            return result
        checks["retail_foreign_keys"]=r.execute("PRAGMA foreign_key_check").fetchone() is None
        checks["master_foreign_keys"]=m.execute("PRAGMA foreign_key_check").fetchone() is None
        counts["active_superadmins"]=_count(m,"""SELECT COUNT(DISTINCT telegram_id) FROM bot_access
            WHERE role='super_admin' AND active=1 AND telegram_id>0
            AND telegram_id<>?""",(REVOKED_LEGACY_ADMIN_ID,))
        counts["active_failovers"]=_count(m,"SELECT COUNT(*) FROM failover_operations WHERE upper(status)='RUNNING'")
        counts["preview_paid"]=_count(r,"SELECT COUNT(*) FROM orders WHERE checkout_mode='PREVIEW' AND payment_state='PAID'")
        counts["paid_receipt_without_approval"]=_count(r,"""SELECT COUNT(*) FROM orders o
            WHERE o.payment_method='RECEIPT' AND o.payment_state='PAID'
            AND NOT EXISTS(SELECT 1 FROM bank_receipts b WHERE b.order_id=o.id
                            AND b.state='APPROVED' AND b.reviewer_id>0)""")
        counts["approved_without_paid"]=_count(r,"""SELECT COUNT(*) FROM bank_receipts b
            JOIN orders o ON o.id=b.order_id WHERE b.state='APPROVED'
            AND (o.payment_state<>'PAID' OR o.checkout_mode<>'LIVE'
                 OR o.payment_method<>'RECEIPT' OR o.price_toman IS NULL
                 OR o.price_toman<=0 OR b.reviewer_id IS NULL OR b.reviewer_id<=0)""")
        # Unfinished paid changes must be reconciled before release.
        counts["paid_change_orders"]=_count(r,"""SELECT COUNT(*) FROM orders
            WHERE action IN ('renew','add_volume') AND payment_state='PAID'
            AND fulfillment_state<>'DELIVERED'""")
        counts["invalid_change_binding"]=_count(r,"""SELECT COUNT(*) FROM orders o
            LEFT JOIN orders s ON s.id=o.source_order_id
            LEFT JOIN retail_change_options c ON c.id=o.change_option_id
            WHERE (o.action='create' AND (o.source_order_id IS NOT NULL OR o.change_option_id IS NOT NULL))
            OR (o.action<>'create' AND (s.id IS NULL OR c.id IS NULL
                OR s.action<>'create' OR s.customer_id<>o.customer_id
                OR s.service_type<>o.service_type OR c.service_type<>o.service_type
                OR c.action<>o.action OR o.price_toman IS NULL OR c.price_toman<>o.price_toman
                OR o.service_ref IS NOT NULL))""")
        counts["held_orders"]=_count(r,"SELECT COUNT(*) FROM orders WHERE fulfillment_state='HOLD'")
        counts["running_orders"]=_count(r,"SELECT COUNT(*) FROM orders WHERE fulfillment_state='RUNNING'")
        counts["held_core_operations"]=_count(m,"SELECT COUNT(*) FROM retail_core_operations WHERE state='HOLD_RECONCILE'")
        counts["running_core_operations"]=_count(m,"SELECT COUNT(*) FROM retail_core_operations WHERE state='RUNNING'")
        counts["shared_fences"]=_count(m,"SELECT COUNT(*) FROM nvl_shared_account_fence")
        counts["missing_owner_accounts"]=_count(m,"""SELECT COUNT(*) FROM (
            SELECT username FROM retail_master_ownership UNION ALL
            SELECT username FROM retail_ssh_ownership) owners
            LEFT JOIN ssh_accounts a ON a.username=owners.username
            WHERE a.username IS NULL""")
        counts["owner_name_collisions"]=_count(m,"""SELECT COUNT(*) FROM (
            SELECT k FROM (
                SELECT lower(username) AS k FROM retail_master_ownership UNION ALL
                SELECT lower(username) AS k FROM retail_ssh_ownership
            ) GROUP BY k HAVING COUNT(*)>1)""")
        counts["ready_without_verified_core"]=0
        # Cross-database comparison without ATTACH/write-capable connection.
        for oid,op,cid,stype,ref in r.execute("""SELECT id,operation_id,customer_id,service_type,service_ref
            FROM orders WHERE action='create' AND fulfillment_state IN ('READY','DELIVERED')"""):
            row=m.execute("""SELECT order_id,customer_id,state,service_ref
                FROM retail_core_operations WHERE operation_id=?""",(op,)).fetchone()
            if not ref or row is None or tuple(row)!=(oid,cid,"SUCCEEDED",ref):
                counts["ready_without_verified_core"]+=1
                continue
            if stype=="ssh":
                owner=m.execute("""SELECT s.state,a.service_type,a.agent_id
                    FROM retail_ssh_ownership s JOIN ssh_accounts a ON a.username=s.username
                    WHERE s.service_ref=? AND s.operation_id=? AND s.customer_id=?""",
                    (ref,op,cid)).fetchone()
            else:
                owner=m.execute("""SELECT s.state,a.service_type,a.agent_id
                    FROM retail_master_ownership s JOIN ssh_accounts a ON a.username=s.username
                    JOIN retail_marzban_execution e ON e.operation_id=s.first_operation_id
                    WHERE s.service_ref=? AND s.first_operation_id=? AND s.customer_id=?
                    AND e.state='FINALIZED' AND e.service_ref=s.service_ref
                    AND e.customer_id=s.customer_id AND e.username=s.username
                    AND e.backend_id=s.backend_id""",(ref,op,cid)).fetchone()
            if owner is None or tuple(owner)!=("ACTIVE",stype,0):
                counts["ready_without_verified_core"]+=1 
        # Historical changes reference the original service, not a new account.
        counts["change_without_verified_core"]=0
        for oid,op,cid,stype,ref in r.execute("""SELECT o.id,o.operation_id,o.customer_id,o.service_type,s.service_ref
            FROM orders o JOIN orders s ON s.id=o.source_order_id
            WHERE o.action<>'create' AND o.fulfillment_state IN ('READY','DELIVERED')"""):
            row=m.execute("""SELECT order_id,customer_id,state,service_ref,target_ref
                FROM retail_core_operations WHERE operation_id=?""",(op,)).fetchone()
            if not ref or row is None or tuple(row)!=(oid,cid,"SUCCEEDED",ref,ref):
                counts["change_without_verified_core"]+=1
                continue
            if stype in ("v2ray","v2ray_vol"):
                final=m.execute("""SELECT 1 FROM retail_marzban_execution e
                    JOIN retail_master_ownership s ON s.service_ref=e.service_ref
                    WHERE e.operation_id=? AND e.customer_id=? AND e.service_ref=?
                    AND e.state='FINALIZED' AND s.customer_id=e.customer_id
                    AND s.username=e.username AND s.backend_id=e.backend_id
                    AND s.service_type=? AND s.state='ACTIVE'""",(op,cid,ref,stype)).fetchone()
                if not final:
                    counts["change_without_verified_core"]+=1
            elif stype=="ssh":
                final=m.execute("""SELECT 1 FROM retail_ssh_ownership s
                    JOIN ssh_accounts a ON a.username=s.username
                    WHERE s.service_ref=? AND s.customer_id=? AND s.state='ACTIVE'
                    AND a.agent_id=0 AND a.service_type='ssh' AND a.conn_mode='direct'""",
                    (ref,cid)).fetchone()
                if not final:
                    counts["change_without_verified_core"]+=1
            else:
                counts["change_without_verified_core"]+=1
    blockers.extend(k for k,v in checks.items() if not v)
    blockers.extend(k for k,v in counts.items() if k!="active_superadmins" and v)
    if not counts["active_superadmins"]:
        blockers.append("no_active_superadmin")
    result["local_data_clear"]=not blockers
    # Deliberately never promote a passing local snapshot to a release permit.
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--retail-db",required=True)
    parser.add_argument("--master-db",required=True)
    args=parser.parse_args()
    try:
        report=audit(args.retail_db,args.master_db)
    except (OSError,ValueError,sqlite3.Error,RuntimeError) as exc:
        # Error strings may include private database paths or SQL details.
        report={"production_ready":False,"local_data_clear":False,
                "blockers":["audit_unavailable"],"error_type":type(exc).__name__}
    print(json.dumps(report,indent=2,ensure_ascii=False))
    return 0 if report.get("local_data_clear") is True else 2


if __name__=="__main__":
    raise SystemExit(main())
