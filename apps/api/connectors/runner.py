"""
Runs pull connectors (enterprise plan 2.1).

Every tick (one API replica per tick: scheduler_lease), each enabled
connector whose next run is due fetches pages from its checkpoint, up to
MAX_PAGES a run. Each page's events are queued for ingest exactly as
POST /v1/ingest/logs/batch queues them (pipelines, detection, storage,
the ingest meter), and the checkpoint is saved only once the broker holds
them. A failed run backs off exponentially (1, 2, 4 … up to 60 minutes),
or for as long as the source asked (429 Retry-After).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx

from .base import ConnectorError, Context
from .sources import get as get_connector

logger = logging.getLogger(__name__)

TICK_SECONDS = 30
MAX_PAGES = 20
MAX_BATCH = 1000
MAX_BACKOFF = timedelta(minutes=60)

Publish = Callable[[str, List[Dict[str, Any]]], Awaitable[bool]]


async def publish_events(tenant_id: str, events: List[Dict[str, Any]]) -> bool:
    """Queue events like the batch ingest endpoint does, metered the same way."""
    import ingest_meter
    from dependencies import publish_logs_durably
    from models import LogEntry

    now = datetime.now(timezone.utc)
    logs = []
    for e in events:
        log = LogEntry(**{k: v for k, v in e.items() if v is not None})
        log.ingested_at, log.customer_id = now, tenant_id
        logs.append(log)
    if not await publish_logs_durably(logs, tenant_id, "/v1/connectors", "json",
                                      sum(len(str(l.msg)) for l in logs), 0):
        return False
    ingest_meter.meter.record(tenant_id, sum(len(json.dumps(e, default=str)) for e in events))
    return True


def backoff(failures: int, retry_after: Optional[float]) -> timedelta:
    wait = min(timedelta(minutes=2 ** max(0, failures - 1)), MAX_BACKOFF)
    if retry_after:
        wait = max(wait, timedelta(seconds=min(retry_after, MAX_BACKOFF.total_seconds())))
    return wait


class ConnectorRunner:
    def __init__(self, store, publish: Publish = publish_events, http: Optional[httpx.AsyncClient] = None):
        self.store, self.publish, self.http = store, publish, http

    async def run_due(self, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        now = now or datetime.now(timezone.utc)
        states = self.store.states()
        results = []
        for row in self.store.all_enabled():
            state = states.get((row["tenant_id"], row["id"]))
            due = state is None or datetime.fromisoformat(state["next_run_at"]) <= now
            if due:
                results.append(await self.run(row, state, now))
        return results

    async def run(self, row: Dict[str, Any], state: Optional[Dict[str, Any]], now: datetime) -> Dict[str, Any]:
        state = dict(state or {"checkpoint": {}, "consecutive_failures": 0, "events_total": 0})
        connector = get_connector(row["kind"])
        checkpoint = dict(state.get("checkpoint") or {})
        events_run, error, retry_after = 0, "", None
        http = self.http or httpx.AsyncClient(follow_redirects=False)
        try:
            if connector is None:
                raise ConnectorError(f"unknown connector kind {row['kind']!r}")
            if row.get("secrets_error"):  # the tenant's customer-managed key is unavailable (cmk.py)
                raise ConnectorError(row["secrets_error"])
            ctx = Context(config=row["config"], secrets=row.get("secrets") or {}, http=http, now=now)
            for _ in range(MAX_PAGES):
                page = await connector.fetch(ctx, checkpoint)
                for i in range(0, len(page.events), MAX_BATCH):
                    if not await self.publish(row["tenant_id"], page.events[i:i + MAX_BATCH]):
                        raise ConnectorError("the events could not be queued for storage")
                events_run += len(page.events)
                checkpoint = page.checkpoint  # only after the broker holds the page
                if page.ack:
                    try:
                        await page.ack()
                    except Exception as e:  # not lost: the source hands the page out again (a duplicate)
                        logger.warning("connector %s: acknowledging a page failed: %s", row["id"], e)
                if not page.more:
                    break
        except ConnectorError as e:
            error, retry_after = str(e), e.retry_after
        except Exception as e:  # a connector bug must not stop the others
            logger.exception("connector %s failed", row["id"])
            error = f"{type(e).__name__}: {e}"
        finally:
            if self.http is None:
                await http.aclose()
        failures = int(state.get("consecutive_failures") or 0) + 1 if error else 0
        interval = timedelta(seconds=int(row.get("interval_seconds") or 300))
        new_state = {
            "checkpoint": checkpoint, "last_run_at": now,
            "last_success_at": now if not error else state.get("last_success_at"),
            "last_error": error, "consecutive_failures": failures, "events_last_run": events_run,
            "events_total": int(state.get("events_total") or 0) + events_run,
            "next_run_at": now + (backoff(failures, retry_after) if error else interval),
        }
        self.store.write_state(row["tenant_id"], row["id"], new_state)
        if error:
            logger.warning("connector %s (%s) failed (%d in a row): %s", row["id"], row["kind"], failures, error)
        return {"id": row["id"], "tenant_id": row["tenant_id"], "events": events_run, "error": error or None,
                "next_run_at": new_state["next_run_at"].isoformat()}


async def loop(store_factory: Callable[[], Any]) -> None:
    """The scheduler loop (API processes, one replica per tick)."""
    import asyncio

    import scheduler_lease

    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            if await scheduler_lease.acquire("pull-connectors", TICK_SECONDS):
                await ConnectorRunner(store_factory()).run_due()
        except Exception as e:
            logger.warning("pull connectors tick failed: %s", e)
