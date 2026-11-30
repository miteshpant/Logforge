"""
Collector fleet API (enterprise plan 2.1, docs/fleet.md).

Admin endpoints, /v1/fleet/... (settings permissions): enrollment tokens,
the collectors with their health, version and applied configuration, and
the configuration each group gets.

Collector endpoints, /v1/fleet/agent/... (public to the auth middleware;
they authenticate themselves):
  - enroll     Bearer lfenroll_...  -> the collector's own key (lfcol_...)
  - heartbeat  Bearer lfcol_...     -> the group's configuration when it changed
  - logs       Bearer lfcol_...     -> events queued for ingest like a batch

A collector key can do nothing else: it is not an API key and has no role.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from error_handling import internal_error
from tenant_dependencies import MiddlewareTenant

router = APIRouter(prefix="/v1/fleet", tags=["fleet"])

GROUP = r"^[a-z0-9][a-z0-9_.-]{0,62}$"
AGENTS = ("vector",)
MAX_CONFIG = 256 * 1024
MAX_EVENTS = 10_000
MAX_BODY = 20 * 1024 ** 2

_store_instance = None


def _store():
    global _store_instance
    if _store_instance is None:  # one per process, so the collector key cache is shared
        from dependencies import get_clickhouse_client
        from fleet.store import FleetStore

        _store_instance = FleetStore(get_clickhouse_client())
    return _store_instance


def _user(request: Request) -> str:
    return str(getattr(getattr(request.state, "user", None), "id", "") or "")


def _bearer(request: Request) -> str:
    header = request.headers.get("Authorization") or ""
    return header[7:].strip() if header.startswith("Bearer ") else ""


# -- admin: enrollment tokens ------------------------------------------------

class TokenBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    group: str = Field("default", pattern=GROUP)
    expires_in_days: float = Field(7, gt=0, le=365)


@router.post("/enrollment-tokens", status_code=201)
async def create_token(body: TokenBody, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    """A token collectors enroll with, into `group`. Shown once; any number of
    collectors can use it until it expires or is revoked."""
    return await asyncio.to_thread(_store().create_token, customer_id, body.name, body.group, body.expires_in_days,
                                   _user(request))


@router.get("/enrollment-tokens")
async def list_tokens(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    return {"tokens": await asyncio.to_thread(_store().list_tokens, customer_id)}


@router.delete("/enrollment-tokens/{token_id}")
async def revoke_token(token_id: str, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    if not await asyncio.to_thread(_store().revoke_token, customer_id, token_id):
        raise HTTPException(status_code=404, detail="Enrollment token not found")
    return {"revoked": token_id}


# -- admin: collectors -------------------------------------------------------

@router.get("/collectors")
async def list_collectors(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    """Every collector with its health (online, stale, offline, never_seen),
    agent and supervisor versions, and whether it runs its group's current
    configuration (current, pending, failed)."""
    try:
        collectors = await asyncio.to_thread(_store().list_collectors, customer_id)
    except Exception as e:
        raise internal_error(e, "Failed to list collectors", customer_id=customer_id)
    summary: Dict[str, int] = {}
    for c in collectors:
        summary[c["health"]] = summary.get(c["health"], 0) + 1
    return {"collectors": collectors, "summary": summary}


class CollectorPatch(BaseModel):
    group: Optional[str] = Field(None, pattern=GROUP)
    labels: Optional[Dict[str, str]] = None


@router.patch("/collectors/{collector_id}")
async def update_collector(collector_id: str, body: CollectorPatch,
                           customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    """Move a collector to another group (it picks up that group's
    configuration at its next heartbeat) or change its labels."""
    row = await asyncio.to_thread(_store().update_collector, customer_id, collector_id, body.group, body.labels)
    if row is None:
        raise HTTPException(status_code=404, detail="Collector not found")
    return {"id": collector_id, "group": row["group"], "labels": row["labels"]}


@router.delete("/collectors/{collector_id}")
async def remove_collector(collector_id: str, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    """Revoke a collector: its key stops working (within 30 seconds on every
    API replica) and its supervisor stops the agent."""
    if await asyncio.to_thread(_store().update_collector, customer_id, collector_id, None, None, True) is None:
        raise HTTPException(status_code=404, detail="Collector not found")
    return {"revoked": collector_id}


# -- admin: configuration ----------------------------------------------------

class ConfigBody(BaseModel):
    agent: str = "vector"
    config: str = Field(..., min_length=1)


def _check_config(body: ConfigBody) -> List[str]:
    if body.agent not in AGENTS:
        raise HTTPException(status_code=422, detail=f"agent must be one of {', '.join(AGENTS)}")
    if len(body.config.encode()) > MAX_CONFIG:
        raise HTTPException(status_code=422, detail="The configuration is larger than 256 KB")
    try:
        import tomllib

        tomllib.loads(body.config)
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"Not valid TOML: {e}")
    warnings = []
    if "${LOGFORGE_COLLECTOR_KEY}" not in body.config:
        warnings.append("No sink uses ${LOGFORGE_COLLECTOR_KEY}: these collectors won't send to Logforge.")
    return warnings


@router.get("/configs")
async def list_configs(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    """The configuration of each group that has its own; every other group
    gets the built-in default (GET /v1/fleet/configs/{group} shows it)."""
    return {"configs": await asyncio.to_thread(_store().list_configs, customer_id)}


@router.get("/configs/{group}")
async def get_config(group: str, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    if not re.match(GROUP, group):
        raise HTTPException(status_code=422, detail="Invalid group name")
    return await asyncio.to_thread(_store().get_config, customer_id, group)


@router.put("/configs/{group}")
async def put_config(group: str, body: ConfigBody, request: Request,
                     customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    """Set a group's configuration. Its collectors apply it at their next
    heartbeat; one whose agent rejects it keeps running the previous one and
    reports `config.state: failed` with the agent's error."""
    if not re.match(GROUP, group):
        raise HTTPException(status_code=422, detail="Invalid group name")
    warnings = _check_config(body)
    out = await asyncio.to_thread(_store().put_config, customer_id, group, body.agent, body.config, _user(request))
    return {**out, "warnings": warnings}


class OsqueryBody(BaseModel):
    config: Optional[str] = Field(None, max_length=256 * 1024)  # osquery.conf JSON; omitted: the osquery pack's
    use_pack_default: bool = False


def _pack_osquery_conf() -> str:
    from source_packs import default_packs_dir

    return (default_packs_dir() / "osquery" / "config" / "logforge.conf").read_text()


@router.get("/configs/{group}/osquery")
async def get_osquery(group: str, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    found = await asyncio.to_thread(_store().get_osquery, customer_id, group)
    return found or {"group": group, "config": None, "enabled": False}


@router.put("/configs/{group}/osquery")
async def put_osquery(group: str, body: OsqueryBody, request: Request, customer_id: str = MiddlewareTenant):
    """Run osqueryd on the group's collectors with this configuration (osquery's JSON format), or with the
    osquery pack's (use_pack_default). They check it with osqueryd --config_check before switching."""
    config = _pack_osquery_conf() if body.use_pack_default or body.config is None else body.config
    try:
        parsed = json.loads(config)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"not JSON: {e}")
    if not isinstance(parsed, dict) or not (parsed.get("schedule") or parsed.get("packs")):
        raise HTTPException(status_code=422, detail="an osquery configuration needs a schedule or packs")
    out = await asyncio.to_thread(_store().put_config, customer_id, f"{group}#osquery", "osquery", config,
                                  _user(request))
    return {**out, "group": group}


@router.delete("/configs/{group}/osquery")
async def delete_osquery(group: str, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    """Stop osqueryd on the group's collectors."""
    await asyncio.to_thread(_store().put_config, customer_id, f"{group}#osquery", "osquery", "", _user(request), True)
    return {"group": group, "osquery": "off"}


@router.delete("/configs/{group}")
async def delete_config(group: str, request: Request, customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    """Back to the built-in default configuration."""
    from fleet.store import DEFAULT_CONFIG

    await asyncio.to_thread(_store().put_config, customer_id, group, "vector", DEFAULT_CONFIG, _user(request), True)
    return {"group": group, "default": True}


# -- collector endpoints -------------------------------------------------------

class EnrollBody(BaseModel):
    hostname: str = Field(..., min_length=1, max_length=255)
    os: str = Field("", max_length=64)
    arch: str = Field("", max_length=32)
    agent: str = Field("vector", max_length=32)
    labels: Dict[str, str] = Field(default_factory=dict)


@router.post("/agent/enroll", status_code=201)
async def agent_enroll(body: EnrollBody, request: Request) -> Dict[str, Any]:
    """A collector enrolls with an enrollment token and gets its own key."""
    from fleet.store import HEARTBEAT_SECONDS

    store = _store()
    token = await asyncio.to_thread(store.resolve_token, _bearer(request))
    if token is None:
        raise HTTPException(status_code=401, detail="Invalid or expired enrollment token")
    if len(body.labels) > 32:
        raise HTTPException(status_code=422, detail="At most 32 labels")
    out = await asyncio.to_thread(store.enroll, token, body.model_dump())
    return {**out, "heartbeat_seconds": HEARTBEAT_SECONDS}


async def _collector(request: Request):
    found = await asyncio.to_thread(_store().resolve_key, _bearer(request))
    if found is None:
        raise HTTPException(status_code=401, detail="Unknown or revoked collector")
    return found


class HeartbeatBody(BaseModel):
    agent_version: str = Field("", max_length=64)
    supervisor_version: str = Field("", max_length=32)
    config_hash: str = Field("", max_length=64)
    status: str = Field("running", max_length=32)
    error: str = Field("", max_length=2000)
    restarts: int = Field(0, ge=0)
    events_sent: int = Field(0, ge=0)
    osquery_hash: str = Field("", max_length=64)
    osquery_status: str = Field("off", max_length=32)
    osquery_error: str = Field("", max_length=2000)


@router.post("/agent/heartbeat")
async def agent_heartbeat(body: HeartbeatBody, request: Request) -> Dict[str, Any]:
    """Health in, configuration out: the response carries the group's
    configuration only when it differs from what the collector runs."""
    from fleet.store import HEARTBEAT_SECONDS

    tenant, collector_id = await _collector(request)
    store = _store()
    row = await asyncio.to_thread(store.get_collector, tenant, collector_id)
    if row is None:
        raise HTTPException(status_code=401, detail="Unknown or revoked collector")
    remote = request.client.host if request.client else ""
    beat = body.model_dump()
    if body.osquery_status == "config_error" and body.osquery_error:
        beat["error"] = (beat["error"] + " | " if beat["error"] else "") + "osquery: " + body.osquery_error
    await asyncio.to_thread(store.heartbeat, tenant, collector_id, beat, remote)
    config = await asyncio.to_thread(store.get_config, tenant, row["group"])
    out = {"collector_id": collector_id, "group": row["group"], "config_hash": config["config_hash"],
           "heartbeat_seconds": HEARTBEAT_SECONDS}
    if body.config_hash != config["config_hash"]:
        out.update(agent=config["agent"], config=config["config"])
    # Phase 8: the group's osquery configuration, when it changed ({"config": null} stops osqueryd)
    osq = await asyncio.to_thread(store.get_osquery, tenant, row["group"])
    if body.osquery_hash != (osq["config_hash"] if osq else ""):
        out["osquery"] = {"config": osq["config"] if osq else None, "config_hash": osq["config_hash"] if osq else ""}
    return out


def _events(body: bytes, content_type: str) -> List[Any]:
    text = body.decode("utf-8", errors="replace").strip()
    if not text:
        return []
    if text[0] in "[{" and "ndjson" not in content_type:
        try:
            doc = json.loads(text)
            if isinstance(doc, dict):
                return doc.get("logs") if isinstance(doc.get("logs"), list) else [doc]
            return doc if isinstance(doc, list) else []
        except ValueError:
            pass
    out = []
    for line in text.splitlines():  # newline-delimited JSON
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except ValueError:
                out.append({"message": line})
    return out


@router.post("/agent/logs", status_code=202)
async def agent_logs(request: Request) -> Dict[str, Any]:
    """Events from a collector: a JSON array, {"logs": [...]}, or newline-
    delimited JSON, gzip allowed. Queued exactly like a pull connector's
    events (pipelines, detection, storage, the ingest meter)."""
    from connectors.runner import publish_events
    from kafka_receiver import log_from_dict

    tenant, collector_id = await _collector(request)
    raw = await request.body()
    if request.headers.get("Content-Encoding", "").lower() == "gzip" and raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)  # if the request middleware hasn't already
    if len(raw) > MAX_BODY:
        raise HTTPException(status_code=413, detail="At most 20 MB per request")
    docs = _events(raw, request.headers.get("Content-Type", ""))
    if len(docs) > MAX_EVENTS:
        raise HTTPException(status_code=413, detail=f"At most {MAX_EVENTS} events per request")
    events = []
    for doc in docs:
        if not isinstance(doc, dict):
            doc = {"message": json.dumps(doc, default=str)}
        if "msg" not in doc and "message" not in doc:
            doc = {**doc, "message": json.dumps(doc, default=str)}
        event = log_from_dict(doc)
        event.setdefault("service", "collector")
        event.setdefault("host", "collector")
        event["attrs"]["collector_id"] = collector_id
        events.append(event)
    if events and not await publish_events(tenant, events):
        raise HTTPException(status_code=503, detail="The events could not be queued; retry")
    return {"accepted": len(events)}
