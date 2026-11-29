"""
Purge on request (GDPR article 17; enterprise plan Phase 6, privacy/purge.py, docs/enterprise.md).

  POST /v1/privacy/purges                 plan: {identifiers: [...], reason}; counts only, nothing deleted
  GET  /v1/privacy/purges                 the tenant's purges
  GET  /v1/privacy/purges/{id}            one; a running purge is re-verified
  POST /v1/privacy/purges/{id}/approve    a second person approves, and it runs
  POST /v1/privacy/purges/{id}/cancel     drop a plan

settings:write for all of it (settings:read to look).
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from tenant_dependencies import MiddlewareTenant

from privacy import purge as pg

router = APIRouter(prefix="/v1/privacy/purges", tags=["privacy"])


class PlanBody(BaseModel):
    identifiers: List[str] = Field(..., min_length=1, max_length=pg.MAX_TERMS)
    reason: str = Field(..., max_length=1000)


def _service() -> pg.Purges:
    from dependencies import get_clickhouse_client

    client = get_clickhouse_client()
    objects = None
    try:
        import storage_tiers as st
        from tier_manager import S3Objects

        objects = S3Objects(st.load_config().archive_bucket)
    except Exception:  # noqa: BLE001 - no archive bucket configured: temporary objects can't be deleted
        objects = None
    return pg.Purges(pg.PurgeStore(client), pg.Purger(client, objects))


def _user(request: Request) -> str:
    return str(getattr(getattr(request.state, "user", None), "id", "") or "")


async def _do(fn, *args) -> Dict[str, Any]:
    try:
        return {"purge": (await asyncio.to_thread(fn, *args)).public()}
    except pg.PurgeError as e:
        raise HTTPException(e.status, str(e))


@router.post("", status_code=201)
async def plan_purge(body: PlanBody, request: Request, customer_id: str = MiddlewareTenant):
    return await _do(_service().plan, customer_id, _user(request), body.identifiers, body.reason)


@router.get("")
async def list_purges(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    found = await asyncio.to_thread(_service().store.list, customer_id)
    return {"purges": [p.public() for p in found]}


@router.get("/{purge_id}")
async def get_purge(purge_id: str, customer_id: str = MiddlewareTenant):
    return await _do(_service().check, customer_id, purge_id)


@router.post("/{purge_id}/approve")
async def approve_purge(purge_id: str, request: Request, customer_id: str = MiddlewareTenant):
    return await _do(_service().approve, customer_id, purge_id, _user(request))


@router.post("/{purge_id}/cancel")
async def cancel_purge(purge_id: str, request: Request, customer_id: str = MiddlewareTenant):
    return await _do(_service().cancel, customer_id, purge_id, _user(request))
