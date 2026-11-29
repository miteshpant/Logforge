"""
MSSP operations (enterprise plan Phase 7, msp/hierarchy.py, docs/msp.md).

For a provider's (or a customer's) staff, signed in to their own tenant (X-Customer-ID):
  GET  /v1/msp/tree                the tenants below, and which roles you may use in each
  GET  /v1/msp/cases               one queue of cases across them (status, severity, limit)
  POST /v1/msp/hunt                a LogforgeQL query run in each of them: {query, since | start_time/end_time,
                                   tenants?: [...]}; results tagged with their tenant
For a customer's admin:
  PUT  /v1/msp/consent             which roles its parent's staff may use here: {"delegated_roles": [...]}
For a platform admin:
  PUT  /v1/admin/msp/tenants/{id}  place a tenant: {level, parent_id, name, delegated_roles}
  DELETE /v1/admin/msp/tenants/{id}
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from tenant_dependencies import MiddlewareTenant

from msp import hierarchy as h

router = APIRouter(prefix="/v1/msp", tags=["msp"])
admin_router = APIRouter(prefix="/v1/admin/msp", tags=["msp"])
MAX_HUNT_TENANTS = 200
HUNT_CONCURRENCY = 8


class NodeBody(BaseModel):
    level: str
    parent_id: str = ""
    name: str = Field("", max_length=200)
    delegated_roles: List[str] = Field(default_factory=list)


class ConsentBody(BaseModel):
    delegated_roles: List[str]


class HuntBody(BaseModel):
    query: str = Field(..., min_length=1, max_length=20000)
    since: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    tenants: Optional[List[str]] = None
    limit_per_tenant: int = Field(100, ge=1, le=1000)


def _store() -> h.HierarchyStore:
    from dependencies import get_clickhouse_client

    return h.HierarchyStore(get_clickhouse_client())


async def _nodes() -> Dict[str, h.Node]:
    store = _store()
    return await asyncio.to_thread(h.tree, store.all)


def _user(request: Request) -> str:
    return str(getattr(getattr(request.state, "user", None), "id", "") or "")


def _operable(nodes, request: Request, home: str, permission: str) -> Dict[str, List[str]]:
    """Tenants below home where the caller's delegated roles grant permission."""
    from authn_authz_middleware import check_permission

    if getattr(request.state, "delegated_from", None):
        raise HTTPException(403, "cross-tenant views run from your own tenant, not a delegated one")
    roles = list(getattr(request.state, "roles", None) or [])
    out = {}
    for tenant, names in h.operable(nodes, home, roles).items():
        if check_permission([{"tenant_id": tenant, "role": r} for r in names], permission, tenant):
            out[tenant] = names
    return out


@router.get("/tree")
async def tree(request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    nodes = await _nodes()
    me = nodes.get(customer_id)
    below = h.descendants(nodes, customer_id)
    operable = h.operable(nodes, customer_id, list(getattr(request.state, "roles", None) or []))
    return {"tenant": me.__dict__ if me else None, "ancestors": h.ancestors(nodes, customer_id),
            "tenants": [{**nodes[t].__dict__, "your_roles": operable.get(t, [])} for t in below]}


@router.put("/consent")
async def consent(body: ConsentBody, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    if getattr(request.state, "delegated_from", None):
        raise HTTPException(403, "only this tenant's own admins decide what its provider may do")
    nodes = await _nodes()
    node = nodes.get(customer_id)
    if node is None or not node.parent_id:
        raise HTTPException(404, "this tenant has no parent to delegate to")
    node = h.Node(node.tenant_id, node.level, node.parent_id, list(dict.fromkeys(body.delegated_roles)), node.name)
    try:
        h.validate_link(nodes, node)
    except h.HierarchyError as e:
        raise HTTPException(422, str(e))
    await asyncio.to_thread(_store().save, node, _user(request))
    return {"tenant": node.__dict__}


@router.get("/cases")
async def cases(request: Request, customer_id: str = MiddlewareTenant,
                status: List[str] = Query(default=["new", "investigating"]), severity: Optional[str] = None,
                limit: int = Query(50, ge=1, le=500)) -> Dict[str, Any]:
    from services.case_service import CaseService

    nodes = await _nodes()
    tenants = [customer_id] + list(_operable(nodes, request, customer_id, "security:read:tenant"))
    service = CaseService()
    sem = asyncio.Semaphore(HUNT_CONCURRENCY)

    async def one(t: str):
        async with sem:
            found, total = await service.list(t, status=status, severity=severity, limit=limit)
            return t, found, total

    out, totals = [], {}
    for t, found, total in await asyncio.gather(*(one(t) for t in tenants)):
        totals[t] = total
        for c in found:
            item = json.loads(json.dumps(asdict(c), default=str))
            out.append({**item, "tenant_id": t, "tenant_name": nodes[t].name if t in nodes else t})
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    out.sort(key=lambda c: (order.get(str(c.get("severity")), 4), str(c.get("created_at") or "")))
    return {"cases": out[:limit], "totals": totals, "tenants": len(tenants)}


@router.post("/hunt")
async def hunt(body: HuntBody, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    from routers.query import logql_query

    nodes = await _nodes()
    allowed = _operable(nodes, request, customer_id, "logs:read:tenant")
    targets = body.tenants if body.tenants is not None else sorted(allowed)
    refused = [t for t in targets if t not in allowed]
    if refused:
        raise HTTPException(403, f"you can't hunt in {', '.join(refused[:5])}")
    if len(targets) > MAX_HUNT_TENANTS:
        raise HTTPException(422, f"at most {MAX_HUNT_TENANTS} tenants per hunt")
    sem = asyncio.Semaphore(HUNT_CONCURRENCY)
    query = body.query if "| limit" in body.query or "| head" in body.query else \
        f"{body.query} | limit {body.limit_per_tenant}"
    window = {k: v for k, v in (("since", body.since), ("start_time", body.start_time), ("end_time", body.end_time))
              if v}

    async def one(t: str):
        async with sem:  # each tenant's query takes one of that tenant's own query slots
            try:
                result = await logql_query({"query": query, **window}, customer_id=t)
                rows = result.get("results") or result.get("rows") or result.get("logs") or []
                return t, {"rows": rows[:body.limit_per_tenant], "count": len(rows)}
            except HTTPException as e:
                return t, {"error": str(e.detail)[:300], "status": e.status_code}

    results = dict(await asyncio.gather(*(one(t) for t in targets)))
    return {"query": query, "tenants": len(targets),
            "matched": sum(1 for r in results.values() if r.get("count")), "results": results}


@admin_router.put("/tenants/{tenant_id}")
async def place(tenant_id: str, body: NodeBody, request: Request) -> Dict[str, Any]:
    nodes = await _nodes()
    node = h.Node(tenant_id, body.level, body.parent_id, list(dict.fromkeys(body.delegated_roles)), body.name)
    try:
        h.validate_link(nodes, node)
    except h.HierarchyError as e:
        raise HTTPException(422, str(e))
    await asyncio.to_thread(_store().save, node, _user(request))
    return {"tenant": node.__dict__}


@admin_router.delete("/tenants/{tenant_id}")
async def remove(tenant_id: str, request: Request) -> Dict[str, Any]:
    nodes = await _nodes()
    if tenant_id not in nodes:
        raise HTTPException(404, "not in the hierarchy")
    if h.descendants(nodes, tenant_id):
        raise HTTPException(409, "move or remove its children first")
    await asyncio.to_thread(_store().save, nodes[tenant_id], _user(request), True)
    return {"removed": tenant_id}


# -- shared content (msp/content.py) ------------------------------------------------------------

class PublishBody(BaseModel):
    pack_id: str = Field(..., pattern=r"^[a-z0-9][a-z0-9-]{1,39}$")
    files: Dict[str, str]


class RolloutBody(BaseModel):
    pack_id: str
    version: str
    stages: List[Dict[str, Any]] = Field(default_factory=lambda: [{"all": True}])
    force: bool = False


class PinBody(BaseModel):
    pack_id: str
    version: str = ""  # empty: unpin


def _content():
    from dependencies import get_clickhouse_client
    from msp.content import ContentStore

    return ContentStore(get_clickhouse_client())


def _content_error(e):
    raise HTTPException(e.status, str(e))


@router.post("/content", status_code=201)
async def publish(body: PublishBody, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    from msp import content as c

    try:
        pack = await asyncio.to_thread(c.load, body.pack_id, body.files)
        return await asyncio.to_thread(_content().publish, customer_id, pack, body.files, _user(request))
    except c.ContentError as e:
        _content_error(e)


@router.get("/content")
async def content_versions(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    return {"versions": await asyncio.to_thread(_content().versions, customer_id)}


async def _advance(rollout, request: Request, customer_id: str):
    from msp import content as c

    store = _content()
    files = await asyncio.to_thread(store.version, customer_id, rollout.pack_id, rollout.version)
    if files is None:
        raise HTTPException(404, f"{rollout.pack_id} {rollout.version} isn't published")
    pack = await asyncio.to_thread(c.load, rollout.pack_id, files)
    nodes = await _nodes()
    targets = sorted(_operable(nodes, request, customer_id, "security:write:tenant"))
    pins: Dict[str, Dict[str, str]] = {}
    for t in targets:
        pins[t] = await asyncio.to_thread(store.pins, t)
    rollout = await c.run_stage(rollout, pack, targets, lambda t: pins.get(t, {}))
    await asyncio.to_thread(store.save_rollout, rollout)
    return rollout


@router.post("/rollouts", status_code=201)
async def start_rollout(body: RolloutBody, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    from msp import content as c

    nodes = await _nodes()
    targets = sorted(_operable(nodes, request, customer_id, "security:write:tenant"))
    if not targets:
        raise HTTPException(409, "no tenant below lets you deploy content (they must delegate a role with security:write)")
    try:
        c.validate_stages(body.stages, targets)
        rollout = c.new_rollout(customer_id, body.pack_id, body.version, body.stages, body.force, _user(request))
        return {"rollout": (await _advance(rollout, request, customer_id)).public()}
    except c.ContentError as e:
        _content_error(e)


@router.get("/rollouts")
async def list_rollouts(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    return {"rollouts": [r.public() for r in await asyncio.to_thread(_content().rollouts, customer_id)]}


@router.post("/rollouts/{rollout_id}/{action}")
async def rollout_action(rollout_id: str, action: str, request: Request,
                         customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    from msp import content as c

    store = _content()
    rollout = await asyncio.to_thread(store.rollout, customer_id, rollout_id)
    if rollout is None:
        raise HTTPException(404, "No such rollout")
    try:
        if action == "advance":
            rollout = await _advance(rollout, request, customer_id)
        elif action in ("pause", "resume"):
            if rollout.status == "done":
                raise c.ContentError("this rollout is done", 409)
            rollout.status = "paused" if action == "pause" else "running"
            await asyncio.to_thread(store.save_rollout, rollout)
        else:
            raise HTTPException(404, "Not found")
    except c.ContentError as e:
        _content_error(e)
    return {"rollout": rollout.public()}


@router.put("/pins")
async def pin(body: PinBody, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    """Pin one of the provider's packs to a version in this tenant (empty version: follow rollouts)."""
    store = _content()
    await asyncio.to_thread(store.pin, customer_id, body.pack_id, body.version, _user(request))
    return {"pins": await asyncio.to_thread(store.pins, customer_id)}
