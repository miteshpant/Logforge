"""
Data residency (enterprise plan Phase 6, residency.py, docs/enterprise.md#data-residency).

  GET /v1/residency                         the tenant's region and this deployment's (any member)
  GET /v1/admin/residency/{tenant}           a tenant's pin                    (platform admin)
  PUT /v1/admin/residency/{tenant}           pin it: {"region": "eu-west"}     (platform admin)
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from tenant_dependencies import MiddlewareTenant

import residency

router = APIRouter(prefix="/v1/residency", tags=["residency"])
admin_router = APIRouter(prefix="/v1/admin/residency", tags=["residency"])


class PinBody(BaseModel):
    region: str
    force: bool = False  # re-pin although this deployment holds the tenant's data (after migrating it)


def _store() -> residency.RegionStore:
    from dependencies import get_clickhouse_client

    return residency.RegionStore(get_clickhouse_client())


@router.get("")
async def tenant_region(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    region = await asyncio.to_thread(_store().get, customer_id)
    return {"region": region, "served_here": residency.here() or None, "regions": sorted(residency.regions())}


@admin_router.get("/{tenant_id}")
async def get_pin(tenant_id: str) -> Dict[str, Any]:
    return {"tenant_id": tenant_id, "region": await asyncio.to_thread(_store().get, tenant_id),
            "regions": residency.regions(), "served_here": residency.here() or None}


@admin_router.put("/{tenant_id}")
async def pin(tenant_id: str, body: PinBody, request: Request) -> Dict[str, Any]:
    try:
        region = residency.validate_region(body.region)
    except residency.ResidencyError as e:
        raise HTTPException(422, str(e))
    store = _store()
    current = await asyncio.to_thread(store.get, tenant_id)
    if current == region:
        return {"tenant_id": tenant_id, "region": region}
    if residency.here() and region != residency.here() and not body.force \
            and await asyncio.to_thread(store.has_data, tenant_id):
        raise HTTPException(409, f"this deployment ({residency.here()}) holds {tenant_id}'s data: migrate it to "
                                 f"{region} first, then re-pin with force")
    user = str(getattr(getattr(request.state, "user", None), "id", "") or "")
    await asyncio.to_thread(store.set, tenant_id, region, user)
    return {"tenant_id": tenant_id, "region": region, "previous": current}
