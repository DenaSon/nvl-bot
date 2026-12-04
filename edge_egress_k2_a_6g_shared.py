"""The ONE existing Phase-6G SQL lease/journal, shared by legacy bot and K2 root.

No parallel operation table, alternate lock or implicit stale protected retry.
The legacy bot keeps its historical stale-lock policy; the K2 root adapter
refuses *every* existing RUNNING lock, including unprotected stale rows.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from typing import Callable

from legacy_failover_lock import (
    acquire_original_6g, update_original_6g, is_egress_recovery_hold,
)


@dataclass(frozen=True)
class Original6GRootCallbacks:
    """Reviewed production callback adapter, never a second 6G engine."""
    db_conn: Callable

    def acquire(self, source_host: str, target_host: str):
        # For K2, all pre-existing RUNNING operations are busy. No stale
        # recovery and no stop/start of legacy executor from this service.
        return acquire_original_6g(
            self.db_conn,source_host,target_host,
            stale_seconds=0,parse_datetime=datetime.fromisoformat,
            allow_legacy_stale_recovery=False,
        )

    def journal(self, op: int, *, status: str, detail: dict,
                finished: bool, require_running: bool):
        if (type(op) is not int or op<=0 or not isinstance(detail,dict)
            or status not in ("RUNNING","SUCCEEDED")
            or require_running is not True
            or finished != (status=="SUCCEEDED")):
            raise ValueError("6G_ROOT_JOURNAL_SCOPE_NOT_VERIFIED")
        return update_original_6g(
            self.db_conn,op,status=status,detail=detail,
            finished=finished,require_running=True,
        )
