"""
Query isolation per tenant (enterprise plan 1.2).

One tenant's queries must not slow another's. Each tenant gets, by plan
(config/query_limits.yml):

- **max_concurrent** queries running at once, across every API replica. A
  query over the limit waits up to **queue_seconds** for a slot, then is
  refused with 429 and Retry-After.
- **max_memory_bytes** per query (ClickHouse `max_memory_usage`): a query
  over it fails on its own instead of pushing the server into swap or the
  OOM killer for everyone.
- a ClickHouse `query_id` of `lf-<tenant>-<uuid>`, so the tenant can list
  and cancel its running queries (`KILL QUERY`) and nobody else's.

Slots live in Redis (a sorted set per tenant, the score being when the slot
expires, so a crashed replica's slots free themselves). Without Redis each
process enforces the limit on its own.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

import yaml

logger = logging.getLogger(__name__)

_CONFIG = Path(__file__).parent / "config" / "query_limits.yml"
_HOST = socket.gethostname()
_UUID = re.compile(r"^[0-9a-f]{32}$")

DEFAULTS = {"max_concurrent": 4, "max_memory_bytes": 4 * 1024 ** 3, "queue_seconds": 10.0, "max_threads": 0,
            "heavy_priority": 0, "heavy_max_threads": 0, "heavy_max_concurrent": 0}
_ENV = {
    "max_concurrent": "LOGFORGE_QUERY_MAX_CONCURRENT",
    "max_memory_bytes": "LOGFORGE_QUERY_MAX_MEMORY_BYTES",
    "queue_seconds": "LOGFORGE_QUERY_QUEUE_SECONDS",
    "max_threads": "LOGFORGE_QUERY_MAX_THREADS",
    "heavy_priority": "LOGFORGE_QUERY_HEAVY_PRIORITY",
    "heavy_max_threads": "LOGFORGE_QUERY_HEAVY_MAX_THREADS",
    "heavy_max_concurrent": "LOGFORGE_QUERY_HEAVY_MAX_CONCURRENT",
}
# Query kinds that scan a lot by design: they get heavy_priority (a lower ClickHouse priority than
# interactive queries, which ClickHouse pauses in their favour) so a hunt never slows a dashboard.
HEAVY_KINDS = {"msp-hunt", "archive", "export", "retro-hunt", "backtest"}


@dataclass(frozen=True)
class Isolation:
    max_concurrent: int
    max_memory_bytes: int
    queue_seconds: float
    max_threads: int = 0  # ClickHouse max_threads per query; 0: the server's default
    heavy_priority: int = 0  # ClickHouse priority for HEAVY_KINDS (interactive queries get 1); 0: no priorities
    heavy_max_threads: int = 0  # max_threads for HEAVY_KINDS; 0: as max_threads
    heavy_max_concurrent: int = 0  # how many HEAVY_KINDS queries a tenant runs at once; 0: as max_concurrent


def clickhouse_settings(limits: Isolation, tenant_id: str = "", heavy: bool = False) -> Dict[str, Any]:
    """The ClickHouse settings a tenant's query runs with (without its query_id)."""
    out: Dict[str, Any] = {}
    if limits.max_memory_bytes:
        out["max_memory_usage"] = limits.max_memory_bytes
    threads = (limits.heavy_max_threads if heavy and limits.heavy_max_threads else limits.max_threads)
    if threads:
        out["max_threads"] = threads
    if limits.heavy_priority:
        out["priority"] = limits.heavy_priority if heavy else 1
    return out


def limits_for(tier: Optional[str], path: Path = _CONFIG) -> Isolation:
    """The tenant's isolation limits: the tier's, else `default`, else built in;
    LOGFORGE_QUERY_* override every tier (single-tenant deployments)."""
    data = yaml.safe_load(path.read_text()) or {}
    values: Dict[str, Any] = dict(DEFAULTS)
    for source in ((data.get("default") or {}), ((data.get("tiers") or {}).get(str(tier or "")) or {})):
        values.update({k: source[k] for k in DEFAULTS if k in source})
    for key, env in _ENV.items():
        if os.getenv(env):
            values[key] = os.environ[env]
    return Isolation(max_concurrent=max(1, int(values["max_concurrent"])),
                     max_memory_bytes=max(0, int(values["max_memory_bytes"])),
                     queue_seconds=max(0.0, float(values["queue_seconds"])),
                     max_threads=max(0, int(values["max_threads"])),
                     heavy_priority=max(0, int(values["heavy_priority"])),
                     heavy_max_threads=max(0, int(values["heavy_max_threads"])),
                     heavy_max_concurrent=max(0, int(values["heavy_max_concurrent"])))


class QueryBusy(Exception):
    """The tenant already runs its plan's number of queries."""

    def __init__(self, limit: int, retry_after: int = 2):
        self.limit = limit
        self.retry_after = retry_after
        super().__init__(
            f"Your organization is already running {limit} queries, the most its plan allows at once. "
            f"Try again in a few seconds, or cancel one (GET /v1/query/running).")


def query_id_for(tenant_id: str, client_id: Optional[str] = None) -> str:
    """`lf-<tenant>-<32 hex>`. A caller may choose the uuid part (to cancel the
    query before it returns); anything else is replaced by a random one."""
    part = (client_id or "").replace("-", "").lower()
    return f"lf-{tenant_id}-{part if _UUID.match(part) else uuid.uuid4().hex}"


def owns(tenant_id: str, query_id: str) -> bool:
    prefix = f"lf-{tenant_id}-"
    return query_id.startswith(prefix) and bool(_UUID.match(query_id[len(prefix):]))


@dataclass
class Ticket:
    query_id: str
    limits: Isolation
    waited_ms: float = 0.0
    settings: Dict[str, Any] = field(default_factory=dict)


# --- slot storage -----------------------------------------------------------

_ACQUIRE = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
if redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[2]) then
  redis.call('ZADD', KEYS[1], ARGV[3], ARGV[4])
  redis.call('EXPIRE', KEYS[1], ARGV[5])
  return 1
end
return 0
"""

_local: Dict[str, Dict[str, float]] = {}
_local_info: Dict[str, Dict[str, Any]] = {}


def _key(tenant_id: str) -> str:
    return f"logforge:queries:{tenant_id}"


def _info_key(query_id: str) -> str:
    return f"logforge:query:{query_id}"


async def _redis():
    try:
        from events.management.cache.redis_manager import get_raw_client

        return await get_raw_client()
    except Exception:
        return None


async def _try_acquire(tenant_id: str, query_id: str, limit: int, lease_s: int, info: Dict[str, Any]) -> bool:
    now = time.time()
    client = await _redis()
    if client is not None:
        try:
            got = await client.eval(_ACQUIRE, 1, _key(tenant_id), now, limit, now + lease_s, query_id, lease_s + 60)
            if got:
                await client.set(_info_key(query_id), json.dumps(info), ex=lease_s)
            return bool(got)
        except Exception as e:
            logger.warning("Query slots unavailable in Redis, limiting in this process: %s", e)
    slots = _local.setdefault(tenant_id, {})
    for qid, expires in list(slots.items()):
        if expires <= now:
            slots.pop(qid, None)
            _local_info.pop(qid, None)
    if len(slots) >= limit:
        return False
    slots[query_id] = now + lease_s
    _local_info[query_id] = info
    return True


async def _release(tenant_id: str, query_id: str) -> None:
    _local.get(tenant_id, {}).pop(query_id, None)
    _local_info.pop(query_id, None)
    client = await _redis()
    if client is None:
        return
    try:
        await client.zrem(_key(tenant_id), query_id)
        await client.delete(_info_key(query_id))
    except Exception as e:
        logger.warning("Could not release query slot %s: %s", query_id, e)


async def running(tenant_id: str) -> List[Dict[str, Any]]:
    """The tenant's running queries, oldest first, across replicas (heavy ones too)."""
    rows = await _running(tenant_id) + await _running(f"{tenant_id}:heavy")
    return sorted(rows, key=lambda r: r.get("started_at") or "")


async def _running(tenant_id: str) -> List[Dict[str, Any]]:
    now = time.time()
    client = await _redis()
    ids: List[str] = []
    infos: Dict[str, Any] = {}
    if client is not None:
        try:
            ids = [i.decode() if isinstance(i, bytes) else i
                   for i in await client.zrangebyscore(_key(tenant_id), now, "+inf")]
            for qid in ids:
                raw = await client.get(_info_key(qid))
                if raw:
                    infos[qid] = json.loads(raw)
        except Exception as e:
            logger.warning("Could not list running queries from Redis: %s", e)
            ids = []
    for qid, expires in _local.get(tenant_id, {}).items():
        if expires > now and qid not in ids:
            ids.append(qid)
            infos[qid] = _local_info.get(qid, {})
    rows = [{"query_id": qid, **infos.get(qid, {})} for qid in ids]
    return sorted(rows, key=lambda r: r.get("started_at") or "")


@asynccontextmanager
async def slot(tenant_id: str, *, kind: str, text: str = "", tier: Optional[str] = None,
               lease_seconds: int = 60, client_query_id: Optional[str] = None,
               user: Optional[str] = None) -> AsyncIterator[Ticket]:
    """Hold one of the tenant's query slots while the query runs.

    Waits up to the plan's queue_seconds for a free slot (QueryBusy after). The
    ticket's `settings` go into the ClickHouse call: its query_id and memory
    limit.
    """
    if tier is None:
        import query_cost

        tier = await query_cost.tier_for(tenant_id)
    limits = limits_for(tier)
    heavy = kind in HEAVY_KINDS
    query_id = query_id_for(tenant_id, client_query_id)
    info = {"kind": kind, "query": text[:300], "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "host": _HOST, "user": user}
    began = time.monotonic()
    delay = 0.05
    concurrent = limits.heavy_max_concurrent if heavy and limits.heavy_max_concurrent else limits.max_concurrent
    slot_key = f"{tenant_id}:heavy" if heavy and limits.heavy_max_concurrent else tenant_id
    while not await _try_acquire(slot_key, query_id, concurrent, lease_seconds, info):
        waited = time.monotonic() - began
        if waited >= limits.queue_seconds:
            raise QueryBusy(concurrent)
        await asyncio.sleep(min(delay, limits.queue_seconds - waited))
        delay = min(delay * 2, 0.5)
    settings: Dict[str, Any] = {"query_id": query_id, **clickhouse_settings(limits, tenant_id, heavy)}
    ticket = Ticket(query_id=query_id, limits=limits, waited_ms=round((time.monotonic() - began) * 1000, 1),
                    settings=settings)
    try:
        yield ticket
    finally:
        await _release(slot_key, query_id)


def kill(client, tenant_id: str, query_id: str) -> bool:
    """Cancel one of the tenant's queries in ClickHouse. False if it isn't theirs."""
    if not owns(tenant_id, query_id):
        return False
    client.command("KILL QUERY WHERE query_id = {qid:String} ASYNC", parameters={"qid": query_id})
    return True


async def cancel(client, tenant_id: str, query_id: str) -> bool:
    """Kill the query and free its slot. False if it isn't the tenant's."""
    if not owns(tenant_id, query_id):
        return False
    await asyncio.to_thread(kill, client, tenant_id, query_id)
    await _release(tenant_id, query_id)
    await _release(f"{tenant_id}:heavy", query_id)
    return True


# ClickHouse error codes the API answers with a specific message.
CANCELLED = ("Code: 394.", "QUERY_WAS_CANCELLED")
MEMORY = ("Code: 241.", "MEMORY_LIMIT_EXCEEDED")


def matches(error: BaseException, codes) -> bool:
    text = str(error)
    return any(code in text for code in codes)
