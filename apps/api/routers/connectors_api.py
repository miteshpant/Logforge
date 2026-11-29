"""
Pull connectors API (enterprise plan 2.1, docs/connectors.md): sources
Logforge polls. Settings permissions, like integrations: connectors hold
the tenant's tokens for outside systems. Secrets are write-only.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from error_handling import internal_error
from tenant_dependencies import MiddlewareTenant

router = APIRouter(prefix="/v1/connectors", tags=["connectors"])


class ConnectorBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    kind: str
    config: Dict[str, Any] = Field(default_factory=dict)
    secrets: Optional[Dict[str, str]] = Field(None, description="Write-only. A name given replaces, \"\" removes.")
    interval_seconds: int = Field(300, ge=60, le=86400)
    enabled: bool = True


def _store():
    from connectors.store import ConnectorStore
    from dependencies import get_clickhouse_client

    return ConnectorStore(get_clickhouse_client())


def _user(request: Request) -> str:
    return str(getattr(getattr(request.state, "user", None), "id", "") or "")


def _check(store, tenant_id: str, body: ConnectorBody, connector_id: Optional[str] = None) -> None:
    from connectors.sources import get

    connector = get(body.kind)
    if connector is None:
        raise HTTPException(status_code=422, detail=f"Unknown connector kind {body.kind!r}")
    existing = store.get(tenant_id, connector_id, with_secrets=True) if connector_id else None
    secrets = dict((existing or {}).get("secrets") or {})
    for name, value in (body.secrets or {}).items():
        if value:
            secrets[name] = value
        else:
            secrets.pop(name, None)
    try:
        connector.validate(body.config, secrets)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/kinds")
async def kinds() -> Dict[str, Any]:
    """The connectors that ship, with the fields each needs."""
    from connectors.sources import CONNECTORS

    return {"kinds": [c.describe() for c in CONNECTORS.values()]}


@router.get("")
async def list_connectors(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    """Your connectors with their health: last run, last success, last error,
    failures in a row, events in the last run and in total, next run."""
    try:
        return {"connectors": await asyncio.to_thread(_store().list, customer_id)}
    except Exception as e:
        raise internal_error(e, "Failed to list connectors", customer_id=customer_id)


@router.post("", status_code=201)
async def create(body: ConnectorBody, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    store = _store()
    await asyncio.to_thread(_check, store, customer_id, body)
    row = body.model_dump(exclude={"secrets"})
    saved = await asyncio.to_thread(store.save, customer_id, row, body.secrets, _user(request))
    return {"connector": await asyncio.to_thread(store.get, customer_id, saved["id"])}


@router.get("/{connector_id}")
async def get_one(connector_id: str, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    found = await asyncio.to_thread(_store().get, customer_id, connector_id)
    if not found:
        raise HTTPException(status_code=404, detail="No such connector")
    return {"connector": found}


@router.put("/{connector_id}")
async def update(connector_id: str, body: ConnectorBody, request: Request,
                 customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    store = _store()
    if not await asyncio.to_thread(store.get, customer_id, connector_id):
        raise HTTPException(status_code=404, detail="No such connector")
    await asyncio.to_thread(_check, store, customer_id, body, connector_id)
    row = {**body.model_dump(exclude={"secrets"}), "id": connector_id}
    await asyncio.to_thread(store.save, customer_id, row, body.secrets, _user(request))
    return {"connector": await asyncio.to_thread(store.get, customer_id, connector_id)}


@router.delete("/{connector_id}")
async def delete(connector_id: str, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    store = _store()
    found = await asyncio.to_thread(store.get, customer_id, connector_id)
    if not found:
        raise HTTPException(status_code=404, detail="No such connector")
    await asyncio.to_thread(store.save, customer_id, {"id": connector_id}, None, _user(request), True)
    return {"deleted": connector_id}


@router.post("/{connector_id}/run")
async def run_now(connector_id: str, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    """Run it now (up to 20 pages), whatever its schedule; returns what it did."""
    from connectors.runner import ConnectorRunner

    store = _store()
    rows = [r for r in await asyncio.to_thread(store.all_enabled)
            if r["tenant_id"] == customer_id and r["id"] == connector_id]
    if not rows:
        raise HTTPException(status_code=404, detail="No such enabled connector")
    state = (await asyncio.to_thread(store.states, customer_id)).get(connector_id)
    try:
        return await ConnectorRunner(store).run(rows[0], state, datetime.now(timezone.utc))
    except Exception as e:
        raise internal_error(e, "Connector run failed", customer_id=customer_id)
