"""
Customer-managed keys (enterprise plan Phase 6, cmk.py, docs/enterprise.md#customer-managed-keys).

  GET    /v1/keys          the tenant's key (provider, settings; never credentials)
  PUT    /v1/keys          use (or re-point) a KMS key: {provider, config, credentials}
  POST   /v1/keys/reseal   re-seal the tenant's stored secrets under its key
  DELETE /v1/keys          stop sealing new values with it (old ones still need it)

settings:read / settings:write.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from tenant_dependencies import MiddlewareTenant

import cmk

router = APIRouter(prefix="/v1/keys", tags=["keys"])


class KeyBody(BaseModel):
    provider: str = Field(..., pattern="^(aws_kms|azure_key_vault|gcp_kms|vault_transit)$")
    config: Dict[str, Any] = Field(default_factory=dict)
    credentials: Dict[str, str] = Field(default_factory=dict)  # write-only; omitted keeps the stored ones


def _ring() -> cmk.KeyRing:
    ring = cmk.ring()
    if ring is None:
        raise HTTPException(503, "customer-managed keys need migration 059 (tenant_keys_mt)")
    return ring


def _user(request: Request) -> str:
    return str(getattr(getattr(request.state, "user", None), "id", "") or "")


@router.get("")
async def get_key(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    key = await asyncio.to_thread(_ring().store.get, customer_id)
    return {"key": key.public() if key else None, "providers": {k: {"config": list(c.required),
            "credentials": list(c.secret_names)} for k, c in cmk.CLASSES.items()}}


@router.put("")
async def put_key(body: KeyBody, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    ring = _ring()
    unknown = set(body.credentials) - set(cmk.CLASSES[body.provider].secret_names)
    if unknown:
        raise HTTPException(422, f"unknown credentials: {', '.join(sorted(unknown))}")
    try:
        key = await asyncio.to_thread(ring.configure, customer_id, body.provider, body.config, body.credentials,
                                      _user(request))
    except cmk.KeyError_ as e:
        raise HTTPException(422, f"the key can't be used: {e}")
    return {"key": key.public()}


@router.post("/reseal")
async def reseal(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    """Open and save each stored secret again, so it is sealed under the tenant's key (or the platform key)."""
    from dependencies import get_clickhouse_client
    from integrations.store import IntegrationStore
    from connectors.store import ConnectorStore

    client = get_clickhouse_client()

    def run() -> Dict[str, int]:
        counts = {"integrations": 0, "connectors": 0}
        istore = IntegrationStore(client)
        for row in istore.list(customer_id):
            full = istore.get(customer_id, row["id"], with_secrets=True)
            istore.save(customer_id, {k: full[k] for k in ("id", "name", "kind", "config", "enabled")}, {},
                        full.get("updated_by", ""))
            counts["integrations"] += 1
        cstore = ConnectorStore(client)
        for row in cstore.list(customer_id):
            cstore.save(customer_id, {"id": row["id"]}, {}, row.get("updated_by", ""))
            counts["connectors"] += 1
        return counts

    try:
        return {"resealed": await asyncio.to_thread(run)}
    except cmk.KeyError_ as e:
        raise HTTPException(409, str(e))


@router.delete("")
async def disable_key(request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    await asyncio.to_thread(_ring().disable, customer_id, _user(request))
    return {"status": "disabled"}
