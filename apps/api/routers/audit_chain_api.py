"""
Immutable audit log (enterprise plan Phase 6, audit_chain.py, docs/enterprise.md#immutable-audit-log).

  GET  /v1/audit/immutable          the tenant's sealed segments            (audit:read)
  POST /v1/audit/immutable/verify   walk the chain and compare the database  (audit:read)
  POST /v1/audit/immutable/seal     seal what is ready now                   (settings:write)

A job seals every tenant's new audit rows every LOGFORGE_AUDIT_SEAL_INTERVAL seconds (300), unless
LOGFORGE_AUDIT_SEAL_JOB=off.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Dict

from fastapi import APIRouter, HTTPException
from tenant_dependencies import MiddlewareTenant

import audit_chain as ac

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1/audit/immutable", tags=["audit"])
INTERVAL = int(os.getenv("LOGFORGE_AUDIT_SEAL_INTERVAL", "300"))
_status: Dict[str, Any] = {}


def _chain() -> ac.AuditChain:
    from dependencies import get_clickhouse_client

    bucket = ac.LockedBucket()
    bucket.ensure()
    return ac.AuditChain(get_clickhouse_client(), bucket)


async def _call(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except Exception as e:  # noqa: BLE001 - the bucket or the table isn't there: say so
        logger.error("immutable audit: %s", e)
        raise HTTPException(503, f"the immutable audit store isn't available: {type(e).__name__}")


@router.get("")
async def list_segments(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    chain = await _call(_chain)
    segments = await _call(chain.segments, customer_id)
    return {"segments": [s.public() for s in segments], "bucket": chain.bucket.bucket,
            "retention_days": ac.RETENTION_DAYS, "job": _status}


@router.post("/verify")
async def verify(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    chain = await _call(_chain)
    return await _call(chain.verify, customer_id)


@router.post("/seal")
async def seal(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    chain = await _call(_chain)
    sealed = []
    while (seg := await _call(chain.seal, customer_id)) is not None:
        sealed.append(seg.public())
        if seg.rows < ac.MAX_ROWS:
            break
    return {"sealed": sealed}


async def job_loop() -> None:
    from datetime import datetime, timezone

    while True:
        await asyncio.sleep(INTERVAL)
        try:
            chain = await asyncio.to_thread(_chain)
            sealed = await asyncio.to_thread(chain.seal_all)
            _status.update(last_run=datetime.now(timezone.utc).isoformat(), sealed_rows=sealed, error=None)
        except Exception as e:  # noqa: BLE001
            _status.update(last_run=datetime.now(timezone.utc).isoformat(), error=f"{type(e).__name__}: {e}"[:300])
            logger.error("Sealing the audit log failed: %s", e)


def start() -> bool:
    if os.getenv("LOGFORGE_AUDIT_SEAL_JOB", "on").lower() in ("off", "false", "0"):
        return False
    asyncio.create_task(job_loop())
    return True
