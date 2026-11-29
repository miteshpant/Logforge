"""
Cloud and exposure context (enterprise plan Phase 9, exposure/, docs/exposure.md).

  POST /v1/exposure/assets/import?source=aws_config|azure_resource_graph|gcp_asset|kubernetes|endpoint[&cluster=]
  POST /v1/exposure/findings/import?source=prowler|trivy|steampipe|tenable|qualys|wiz|prisma
  POST /v1/exposure/iam/import?account=&provider=aws|azure|gcp   a cloud's IAM export (docs/exposure.md#attack-paths)
  GET  /v1/exposure/assets?q=              assets (by id, host name, address or name)
  GET  /v1/exposure/findings?handle=       open findings
  GET  /v1/exposure/entity?type=&value=     what an entity is exposed to, with the risk points it adds
  GET  /v1/exposure/attack-paths?principal=  what an identity can reach (ARN, user or role name, access key)

Imports need security:write; reads security:read. The body is the tool's own export, as it writes it.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from tenant_dependencies import MiddlewareTenant

from exposure import attack_paths as ap
from exposure import findings as fnd
from exposure import inventory as inv
from exposure.store import IDENTITY_TYPES, ExposureStore, exposures, load_iam, points

router = APIRouter(prefix="/v1/exposure", tags=["exposure"])
MAX_BODY = 64 * 1024 * 1024


def _store() -> ExposureStore:
    from dependencies import get_clickhouse_client

    return ExposureStore(get_clickhouse_client())


async def _body(request: Request) -> bytes:
    body = await request.body()
    if not body:
        raise HTTPException(400, "send the export as the request body")
    if len(body) > MAX_BODY:
        raise HTTPException(413, "at most 64 MB per import: split the export")
    return body


@router.post("/assets/import")
async def import_assets(request: Request, source: str = Query(...), cluster: str = Query(""),
                        customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    body = await _body(request)
    try:
        assets = await asyncio.to_thread(inv.parse, source, body, cluster=cluster)
    except (ValueError, KeyError, TypeError) as e:
        raise HTTPException(422, f"couldn't read the {source} export: {e}")
    n = await asyncio.to_thread(_store().save_assets, customer_id, assets, source)
    return {"imported": n, "internet_exposed": sum(1 for a in assets if a.internet_exposed),
            "kinds": {k: sum(1 for a in assets if a.kind == k) for k in sorted({a.kind for a in assets})}}


@router.post("/findings/import")
async def import_findings(request: Request, source: str = Query(...), customer_id: str = MiddlewareTenant):
    body = await _body(request)
    try:
        found = await asyncio.to_thread(fnd.parse, source, body)
    except (ValueError, KeyError, TypeError) as e:
        raise HTTPException(422, f"couldn't read the {source} export: {e}")
    n = await asyncio.to_thread(_store().save_findings, customer_id, found)
    return {"imported": n, "by_severity": {s: sum(1 for f in found if f.severity == s) for s in fnd.SEVERITIES}}


@router.post("/iam/import")
async def import_iam(request: Request, account: str = Query(..., min_length=1, max_length=128),
                     provider: str = Query("aws", pattern="^(aws|azure|gcp)$"),
                     customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    body = await _body(request)
    try:
        details = json.loads(body)
        principals = load_iam(provider, details)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        expected = {"aws": "get-account-authorization-details", "azure": "role definitions and assignments",
                    "gcp": "search-all-iam-policies"}[provider]
        raise HTTPException(422, f"not the {expected} export: {e}")
    await asyncio.to_thread(_store().save_iam, customer_id, account, details, provider)
    kinds: Dict[str, int] = {}
    for p in principals.values():
        kinds[p.kind] = kinds.get(p.kind, 0) + 1
    out = {"account": account, "provider": provider, "principals": len(principals), "kinds": kinds}
    if provider == "aws":
        out.update(users=kinds.get("user", 0), roles=kinds.get("role", 0))
    return out


@router.get("/assets")
async def list_assets(q: Optional[str] = None, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    handles = sorted({q.strip(), q.strip().lower()}) if q else None  # ids keep their case, host names are lower
    return {"assets": await asyncio.to_thread(_store().assets, customer_id, handles)}


@router.get("/findings")
async def list_findings(handle: Optional[str] = None, status: str = Query("open", pattern="^(open|resolved)$"),
                        customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    return {"findings": await asyncio.to_thread(_store().findings, customer_id, [handle] if handle else None, status)}


@router.get("/entity")
async def entity_exposure(type: str = Query(...), value: str = Query(..., min_length=1),
                          customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    store = _store()
    handle = value.lower() if type in ("host", "hostname") else value

    def gather():
        assets = store.assets(customer_id, [handle])
        ids = [a["id"] for a in assets]
        found = store.findings(customer_id, [handle] + ids)
        principals = store.iam(customer_id) if type in IDENTITY_TYPES else {}
        return assets, found, exposures(type, value, assets, found, principals)

    assets, found, items = await asyncio.to_thread(gather)
    total, kept = points(items)
    return {"entity": {"type": type, "value": value}, "assets": assets, "findings": found, "exposures": items,
            "risk_points": round(total, 1), "counted": kept}


@router.get("/attack-paths")
async def attack_paths(principal: str = Query(..., min_length=1), customer_id: str = MiddlewareTenant):
    principals = await asyncio.to_thread(_store().iam, customer_id)
    arn = ap.principal_for(principals, principal)
    if not arn:
        raise HTTPException(404, "no such identity in the imported IAM snapshots")
    return {"principal": arn, "paths": [p.to_dict() for p in ap.paths_from(principals, arn)],
            "note": "an upper bound: conditions aren't evaluated (paths that rest on one are marked conditional), "
                    "and resource policies aren't read"}
