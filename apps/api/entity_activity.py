"""
Entity activity per hour (enterprise plan 3.3, migration 051, docs/entities.md#behaviour-baselines).

Behaviour baselines (entity_baselines) compare an entity's last day with its
last 30. Read from the logs, that is four scans of 30 days of a tenant's
logs for every entity page and every risk ranking. This job aggregates each
completed hour once, for all tenants, into entity_activity_hourly_mt: per
user, host and address, the events per service and country, and the set of
other entities seen with it (a uniq state, for the peer comparison).
Baselines read these rows when they cover the period (summary_window).

- Hourly, the job aggregates every hour from the last BACKFILL_DAYS that has
  no run, oldest first, at most HOURS_PER_RUN per run (a new install fills
  30 days over the first runs; `python entity_activity.py backfill` does it
  at once). An hour is aggregated GRACE after it ends, so late lines are in.
- One INSERT ... SELECT per hour, in ClickHouse; nothing is read into Python.
- A run interrupted between the insert and its run row would be aggregated
  twice: the hour's rows are deleted first if any exist.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from entity_baselines import BASELINE_DAYS, EXPRESSIONS, SPREAD

logger = logging.getLogger(__name__)

UTC = timezone.utc
BACKFILL_DAYS = BASELINE_DAYS + 1
HOURS_PER_RUN = 48
GRACE = timedelta(minutes=10)
RUN_SECONDS = 3600
LAG_HOURS = 3  # baselines use the summaries only if the job is at most this far behind


def floor_hour(t: datetime) -> datetime:
    t = t if t.tzinfo else t.replace(tzinfo=UTC)
    return t.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def aggregate_sql(tenant: bool = False) -> str:
    """The hour's activity of every tenant (or of {t:String}): one row per (tenant, type, entity, service,
    country)."""
    kinds = ", ".join(f"('{etype}', {EXPRESSIONS[etype]}, {EXPRESSIONS[SPREAD[etype][0]]})" for etype in EXPRESSIONS)
    return (
        "INSERT INTO entity_activity_hourly_mt (customer_id, hour, entity_type, value, service, country, events, "
        "others) SELECT customer_id, toStartOfHour(ts) AS hour, k.1 AS entity_type, k.2 AS value, service, "
        "JSONExtractString(attrs, 'geo', 'country') AS country, count() AS events, uniqStateIf(k.3, k.3 != '') "
        f"FROM logs_raw_mt ARRAY JOIN [{kinds}] AS k "
        "WHERE ts >= {s:DateTime('UTC')} AND ts < {u:DateTime('UTC')} AND k.2 != '' "
        + ("AND customer_id = {t:String} " if tenant else "") +
        "GROUP BY customer_id, hour, entity_type, value, service, country")


class ActivityStore:
    def __init__(self, client):
        self.client = client

    def done_hours(self, since: datetime, until: datetime) -> set:
        rows = self.client.query("SELECT DISTINCT hour FROM entity_activity_runs_mt WHERE hour >= {s:DateTime('UTC')} "
                                 "AND hour < {u:DateTime('UTC')}", parameters={"s": since, "u": until}).result_rows
        return {floor_hour(r[0]) for r in rows}

    def pending(self, now: datetime, days: int = BACKFILL_DAYS) -> List[datetime]:
        until = floor_hour(now - GRACE)
        since = until - timedelta(days=days)
        done = self.done_hours(since, until)
        hours = (since + timedelta(hours=k) for k in range(days * 24))
        return [h for h in hours if h not in done]

    def aggregate_hour(self, hour: datetime, tenant_id: Optional[str] = None) -> int:
        """Aggregate one hour for every tenant (and record it), or again for one tenant (a repair; no record)."""
        params: Dict[str, Any] = {"s": hour, "u": hour + timedelta(hours=1)}
        scope = "hour = {s:DateTime('UTC')}"
        if tenant_id is not None:
            params["t"] = tenant_id
            scope += " AND customer_id = {t:String}"
        leftover = self.client.query(f"SELECT count() FROM entity_activity_hourly_mt WHERE {scope}",
                                     parameters=params).result_rows[0][0]
        if leftover:  # an earlier run stopped before its run row, or a repair
            self.client.command(f"ALTER TABLE entity_activity_hourly_mt DELETE WHERE {scope}",
                                parameters=params, settings={"mutations_sync": 1})
        self.client.command(aggregate_sql(tenant=tenant_id is not None), parameters=params)
        events = self.client.query(f"SELECT sum(events) FROM entity_activity_hourly_mt WHERE {scope}",
                                   parameters=params).result_rows[0][0] or 0
        if tenant_id is None:
            self.client.insert("entity_activity_runs_mt", [[hour, int(events)]], column_names=["hour", "events"])
        return int(events)

    def catch_up(self, now: datetime, days: int = BACKFILL_DAYS, max_hours: int = HOURS_PER_RUN) -> int:
        hours = self.pending(now, days)[:max_hours]
        for hour in hours:
            self.aggregate_hour(hour)
        return len(hours)


async def summary_window(db, now: datetime) -> Optional[Tuple[datetime, datetime]]:
    """(start, end) of the BASELINE_DAYS the summaries cover for a baseline at `now`, or None (read the logs).

    The window ends after the latest aggregated hour, which must be at most LAG_HOURS before now, and every
    hour in it must be aggregated (a new install fills them over the first runs)."""
    latest = await db.fetch_all("SELECT max(hour) AS last FROM entity_activity_runs_mt WHERE hour >= %(since)s",
                                {"since": floor_hour(now) - timedelta(hours=LAG_HOURS)})
    if not latest or latest[0]["last"] is None or floor_hour(latest[0]["last"]).year < 2000:
        return None
    end = floor_hour(latest[0]["last"]) + timedelta(hours=1)
    start = end - timedelta(days=BASELINE_DAYS)
    covered = await db.fetch_all("SELECT uniqExact(hour) AS n FROM entity_activity_runs_mt "
                                 "WHERE hour >= %(start)s AND hour < %(end)s", {"start": start, "end": end})
    if not covered or int(covered[0]["n"]) < BASELINE_DAYS * 24:
        return None
    return start, end


# -- the job ---------------------------------------------------------------------

_status: Dict[str, Any] = {"last_run": None}


def _client():
    from dependencies import get_clickhouse_client

    return get_clickhouse_client()


def run_once(now: Optional[datetime] = None, client=None) -> int:
    now = now or datetime.now(UTC)
    client = client or _client()
    n = ActivityStore(client).catch_up(now)
    refreshed = 0
    try:
        from peer_groups import refresh_due

        refreshed = refresh_due(client, now)  # daily, from the activity just aggregated
    except Exception as e:
        logger.warning("peer groups refresh failed: %s", e)
    _status["last_run"] = {"at": datetime.now(UTC).isoformat(), "hours": n, "peer_groups_refreshed": refreshed}
    return n


async def job_loop(first_delay: float = 240.0) -> None:
    await asyncio.sleep(first_delay)
    while True:
        try:
            import scheduler_lease

            if await scheduler_lease.acquire("entity-activity", RUN_SECONDS):  # one API replica per run
                await asyncio.to_thread(run_once)
        except Exception as e:
            logger.error("entity activity run failed: %s", e)
        await asyncio.sleep(RUN_SECONDS)


def start() -> bool:
    """Hourly, unless LOGFORGE_ENTITY_ACTIVITY_JOB is off."""
    if os.getenv("LOGFORGE_ENTITY_ACTIVITY_JOB", "on").lower() in ("off", "false", "0"):
        return False
    asyncio.create_task(job_loop())
    return True


def _main(argv: Optional[List[str]] = None) -> int:
    """`backfill [--days N]`: aggregate every pending hour now (ClickHouse from CLICKHOUSE_HOST, ...)."""
    import argparse
    import time

    import clickhouse_connect

    from app_config import clickhouse_settings

    p = argparse.ArgumentParser(description="Aggregate entity activity for behaviour baselines")
    p.add_argument("command", choices=["backfill"])
    p.add_argument("--days", type=int, default=BACKFILL_DAYS)
    a = p.parse_args(argv)
    store = ActivityStore(clickhouse_connect.get_client(**clickhouse_settings()))
    began, total = time.perf_counter(), 0
    while True:
        n = store.catch_up(datetime.now(UTC), a.days, max_hours=24)
        total += n
        print(f"{total} hours aggregated, {time.perf_counter() - began:.1f} s")
        if n < 24:
            return 0


if __name__ == "__main__":
    import sys

    sys.exit(_main())
