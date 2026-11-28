"""
Ingest metering (LICENSING.md): how much data each tenant sends, per day.

The free production tier is defined by ingest volume (a 30-day average of up
to 50 GB/day), so this must be reliable and simple to explain:

* Counted: the request body of a successful (2xx) POST to an ingest endpoint
  (`/v1/ingest/...`, `/v1/observability/traces/ingest`,
  `/v1/observability/metrics/ingest`), after gzip decompression, so the
  number doesn't depend on how a shipper compresses.
* Not counted: refused or failed requests, and anything else.

Counts are kept in memory per (tenant, day) and flushed to `ingest_meter_mt`
(migration 043) every LOGFORGE_INGEST_METER_FLUSH_SECONDS (60) and at
shutdown. A process killed between flushes under-counts, never over-counts.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from datetime import date, datetime, timezone
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

TABLE = "ingest_meter_mt"
FLUSH_SECONDS = int(os.getenv("LOGFORGE_INGEST_METER_FLUSH_SECONDS", "60"))
_METERED = ("/v1/ingest", "/v1/observability/traces/ingest", "/v1/observability/metrics/ingest")


def metered(path: str, method: str) -> bool:
    return method == "POST" and any(path == p or path.startswith(p + "/") for p in _METERED)


class IngestMeter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: Dict[Tuple[str, date], list] = {}

    def record(self, tenant_id: str, nbytes: int, day: Optional[date] = None) -> None:
        if not tenant_id or nbytes < 0:
            return
        key = (tenant_id, day or datetime.now(timezone.utc).date())
        with self._lock:
            entry = self._counts.setdefault(key, [0, 0])
            entry[0] += nbytes
            entry[1] += 1

    def drain(self) -> Dict[Tuple[str, date], Tuple[int, int]]:
        with self._lock:
            counts, self._counts = self._counts, {}
        return {k: (v[0], v[1]) for k, v in counts.items()}

    def flush(self, client: Any) -> int:
        counts = self.drain()
        if not counts:
            return 0
        rows = [[day, tenant, b, r] for (tenant, day), (b, r) in counts.items()]
        try:
            client.insert(TABLE, rows, column_names=["day", "tenant_id", "bytes", "requests"])
        except Exception:
            # Put them back so the next flush tries again.
            with self._lock:
                for (tenant, day), (b, r) in counts.items():
                    entry = self._counts.setdefault((tenant, day), [0, 0])
                    entry[0] += b
                    entry[1] += r
            raise
        return len(rows)


meter = IngestMeter()


class IngestMeterMiddleware:
    """Pure ASGI: counts the body the route reads, if the response is 2xx.
    Registered innermost (before the decompression middleware), so it sees
    the decompressed body and the tenant the auth middleware resolved."""

    def __init__(self, app, recorder: Optional[IngestMeter] = None):
        self.app = app
        self.meter = recorder or meter

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not metered(scope.get("path", ""), scope.get("method", "")):
            return await self.app(scope, receive, send)
        size = 0
        status = 0

        async def counting_receive():
            nonlocal size
            message = await receive()
            if message["type"] == "http.request":
                size += len(message.get("body", b""))
            return message

        async def watching_send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        await self.app(scope, counting_receive, watching_send)
        if 200 <= status < 300:
            state = scope.get("state") or {}
            tenant = state.get("tenant_id") or _header(scope, b"x-customer-id")
            self.meter.record(tenant or "", size)


def _header(scope, name: bytes) -> str:
    for k, v in scope.get("headers") or []:
        if k.lower() == name:
            return v.decode("latin-1")
    return ""


async def loop() -> None:
    from dependencies import get_clickhouse_client

    while True:
        await asyncio.sleep(FLUSH_SECONDS)
        try:
            await asyncio.to_thread(meter.flush, get_clickhouse_client())
        except Exception as e:
            logger.warning("Ingest meter flush failed, will retry: %s", e)


def start() -> bool:
    asyncio.create_task(loop())
    return True


def flush_now() -> None:
    from dependencies import get_clickhouse_client

    try:
        meter.flush(get_clickhouse_client())
    except Exception as e:
        logger.warning("Ingest meter final flush failed: %s", e)
