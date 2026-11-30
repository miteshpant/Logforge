"""
Response actions API (enterprise plan Phase 4, docs/response.md), under /v1/response.

  GET  /v1/response/providers             operations per provider, reversible or not, what each does
  GET  /v1/response/actions               the audit: every request, approval, outcome and undo
  GET  /v1/response/actions/{id}
  POST /v1/response/actions               {integration, operation, target, reason, params, dry_run}
                                          a dry run runs now (read-only); anything else waits for approval
  POST /v1/response/actions/{id}/approve  by someone else than the requester, with an approver role
  POST /v1/response/actions/{id}/reject
  POST /v1/response/actions/{id}/undo     a done, reversible action
  GET  /v1/response/settings              kill switch, protected targets, rate limits
  PUT  /v1/response/settings              settings:write

Requesting, approving and undoing need security:write; changing the settings
needs settings:write (authn_authz_middleware).
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from tenant_dependencies import MiddlewareTenant

from integrations import response

router = APIRouter(prefix="/v1/response", tags=["response"])
APPROVERS = ("tenant_admin", "security_admin", "admin", "owner", "security_analyst")


class ActionBody(BaseModel):
    integration: str = Field(..., description="The integration's id or name")
    operation: str
    target: str = Field(..., min_length=1, max_length=512)
    reason: str = Field("", max_length=2000)
    params: Dict[str, Any] = Field(default_factory=dict)
    dry_run: bool = False


class SettingsBody(BaseModel):
    enabled: Optional[bool] = None
    protected: Optional[Dict[str, List[str]]] = None
    rate_limits: Optional[Dict[str, int]] = None


def _client():
    from dependencies import get_clickhouse_client

    return get_clickhouse_client()


def _store() -> response.ResponseStore:
    return response.ResponseStore(_client())


def _user(request: Request) -> str:
    user = getattr(request.state, "user", None)
    return str(getattr(user, "email", None) or getattr(user, "id", "") or "")


def _integration(tenant_id: str, ref: str) -> Dict[str, Any]:
    from playbooks.service import integrations_by_name

    by_name = integrations_by_name(_client(), tenant_id)
    found = by_name.get(ref) or next((i for i in by_name.values() if i.get("id") == ref), None)
    if found is None:
        raise HTTPException(status_code=404, detail=f"No enabled integration {ref!r}")
    if found["kind"] not in response.PROVIDERS:
        raise HTTPException(status_code=422, detail=f"{ref} ({found['kind']}) is not a response integration")
    return found


@router.get("/providers")
async def providers() -> Dict[str, Any]:
    return {"providers": response.describe()}


@router.get("/actions")
async def list_actions(limit: int = Query(100, ge=1, le=1000), customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    return {"actions": await asyncio.to_thread(_store().list, customer_id, limit)}


@router.get("/actions/{action_id}")
async def get_action(action_id: str, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    found = await asyncio.to_thread(_store().get, customer_id, action_id)
    if found is None:
        raise HTTPException(status_code=404, detail="No such action")
    return {"action": found}


@router.post("/actions", status_code=201)
async def request_action(body: ActionBody, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    integration = await asyncio.to_thread(_integration, customer_id, body.integration)
    store = _store()
    try:
        if body.dry_run:
            async with httpx.AsyncClient(follow_redirects=False) as http:
                entry = await response.execute(store, customer_id, integration, body.operation, body.target,
                                               reason=body.reason, params=body.params, dry_run=True,
                                               requested_by=_user(request), http=http)
        else:
            entry = await asyncio.to_thread(response.request, store, customer_id, integration, body.operation,
                                            body.target, body.reason, body.params, _user(request))
    except response.ResponseError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"action": entry}


async def _decide(action_id: str, request: Request, tenant_id: str, approve: bool) -> Dict[str, Any]:
    from routers.playbooks_api import _roles

    if approve and not set(APPROVERS) & set(await _roles(request, tenant_id)):
        raise HTTPException(status_code=403, detail=f"Approving needs one of: {', '.join(APPROVERS)}")
    store = _store()
    pending = await asyncio.to_thread(store.get, tenant_id, action_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="No such action")
    integration = await asyncio.to_thread(_integration, tenant_id, pending["integration"])
    try:
        async with httpx.AsyncClient(follow_redirects=False) as http:
            entry = await response.decide(store, tenant_id, action_id, integration, _user(request), approve, http=http)
    except response.ResponseError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"action": entry}


@router.post("/actions/{action_id}/approve")
async def approve(action_id: str, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    return await _decide(action_id, request, customer_id, True)


@router.post("/actions/{action_id}/reject")
async def reject(action_id: str, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    return await _decide(action_id, request, customer_id, False)


@router.post("/actions/{action_id}/undo")
async def undo(action_id: str, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    store = _store()
    original = await asyncio.to_thread(store.get, customer_id, action_id)
    if original is None:
        raise HTTPException(status_code=404, detail="No such action")
    integration = await asyncio.to_thread(_integration, customer_id, original["integration"])
    try:
        async with httpx.AsyncClient(follow_redirects=False) as http:
            entry = await response.undo(store, customer_id, action_id, integration, _user(request), http=http)
    except response.ResponseError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"action": entry}


@router.get("/settings")
async def get_settings(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    return {"settings": (await asyncio.to_thread(_store().settings, customer_id)).to_dict()}


@router.put("/settings")
async def put_settings(body: SettingsBody, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    store = _store()
    settings = await asyncio.to_thread(store.settings, customer_id)
    if body.enabled is not None:
        settings.enabled = body.enabled
    if body.protected is not None:
        settings.protected = {k: [str(p) for p in v] for k, v in body.protected.items()}
    if body.rate_limits is not None:
        settings.rate_limits = dict(body.rate_limits)
    try:
        await asyncio.to_thread(store.save_settings, customer_id, settings, _user(request))
    except response.ResponseError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"settings": settings.to_dict()}
