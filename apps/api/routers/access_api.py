"""
Session policies and just-in-time elevated access (enterprise plan Phase 6, docs/enterprise.md).

  GET, PUT /v1/access/policy                         (settings:read / settings:write)
  GET  /v1/access/elevations                         your requests; every request for a tenant_admin
  POST /v1/access/elevations                         ask for a role for some minutes, with a reason
  POST /v1/access/elevations/{id}/approve | deny     another tenant_admin decides
  POST /v1/access/elevations/{id}/revoke             its holder or a tenant_admin ends it early
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from tenant_dependencies import MiddlewareTenant

from access import elevation as jit
from access import policy as access_policy

router = APIRouter(prefix="/v1/access", tags=["access"])


class ElevationBody(BaseModel):
    role: str
    minutes: int = Field(..., ge=1, le=access_policy.MAX_ELEVATION_MINUTES)
    reason: str = Field(..., max_length=1000)


class DecisionBody(BaseModel):
    note: str = Field("", max_length=500)


# dependency hooks (replaced in tests)
def _client():
    from dependencies import get_clickhouse_client

    return get_clickhouse_client()


def _policy_store():
    return access_policy.PolicyStore(_client())


def _elevation_store():
    return jit.ElevationStore(_client())


def _roles():
    from routers.role_api import get_role_service

    return get_role_service()


async def _invalidate(user_id: str, tenant_id: str) -> None:
    from auth_cache import get_auth_cache

    await get_auth_cache().invalidate_user_roles(user_id, tenant_id)


def _who(request: Request) -> tuple:
    user = getattr(request.state, "user", None)
    return str(getattr(user, "id", "") or ""), str(getattr(user, "email", "") or ""), \
        list(getattr(request.state, "roles", None) or [])


async def _service(tenant_id: str) -> jit.Elevations:
    policy = await asyncio.to_thread(_policy_store().get, tenant_id)
    return jit.Elevations(_elevation_store(), _roles(), policy, invalidate=_invalidate)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _run(coro):
    try:
        return (await coro).to_dict(_now())
    except jit.ElevationError as e:
        raise HTTPException(e.status, str(e))


@router.get("/policy")
async def get_policy(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    return {"policy": await asyncio.to_thread(_policy_store().get, customer_id),
            "defaults": access_policy.DEFAULT_POLICY}


@router.put("/policy")
async def put_policy(body: Dict[str, Any], request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    user_id, _, _ = _who(request)
    candidate = body.get("policy", body)
    try:
        checked = access_policy.validate(candidate)
    except access_policy.PolicyError as e:
        raise HTTPException(422, str(e))
    # Don't let an admin lock themselves out with a network list that excludes where they are now.
    address = request.client.host if request.client else None
    if not access_policy.network_allowed(checked, address):
        raise HTTPException(422, f"your own address ({address}) isn't in allowed_networks: you would be locked out")
    return {"policy": await asyncio.to_thread(_policy_store().save, customer_id, checked, user_id)}


@router.get("/elevations")
async def list_elevations(request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    user_id, _, roles = _who(request)
    admin = jit.APPROVER_ROLE in jit._role_names(roles)
    found = await asyncio.to_thread(_elevation_store().list, customer_id, None if admin else user_id)
    policy = await asyncio.to_thread(_policy_store().get, customer_id)
    return {"elevations": [e.to_dict(_now()) for e in found], "can_approve": admin, "policy": policy["elevation"]}


@router.post("/elevations", status_code=201)
async def request_elevation(body: ElevationBody, request: Request, customer_id: str = MiddlewareTenant):
    user_id, email, roles = _who(request)
    service = await _service(customer_id)
    return {"elevation": await _run(service.request(customer_id, user_id, email, roles, body.role, body.minutes,
                                                    body.reason))}


@router.post("/elevations/{elevation_id}/{action}")
async def decide_elevation(elevation_id: str, action: str, request: Request, body: Optional[DecisionBody] = None,
                           customer_id: str = MiddlewareTenant):
    if action not in ("approve", "deny", "revoke"):
        raise HTTPException(404, "Not found")
    user_id, _, roles = _who(request)
    service = await _service(customer_id)
    note = body.note if body else ""
    return {"elevation": await _run(getattr(service, action)(customer_id, elevation_id, user_id, roles, note))}
