"""
Stored daily risk (enterprise plan 3.3, migration 049, docs/entities.md#risk-over-time).

Entity risk (entity_risk.rank) is computed when a page asks for it, over the
last 14 days of alerts. This keeps each entity's score per day, so an entity
page shows how its risk moved and the risk list shows the change over a week.

- Every hour, for each tenant with alerts in the last 14 days, the job writes
  today's ranking (source "live"). Rows are replaced per (entity, day), so a
  day keeps its last run.
- Days in the last BACKFILL_DAYS that have no run (a tenant the job hasn't
  seen before, or a stretch the job was off) are replayed from the stored
  alerts as each day ended (source "replay"), so the history doesn't start
  empty or keep gaps.
- Stored scores come from alerts and intel. Baseline anomalies, which entity
  pages add to the current score, aren't stored: they cost queries per
  entity type for every tenant each hour, and replayed days can't have them.
- At most KEEP_PER_DAY entities per tenant and day, highest first. A row with
  entity_type "*" marks a day the job ran: that day, an entity without a row
  had no alert risk (score 0), or was below the top KEEP_PER_DAY.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

from entity_risk import WINDOW, Risk, rank

logger = logging.getLogger(__name__)

KEEP_PER_DAY = 5000
BACKFILL_DAYS = 13
HISTORY_DAYS = 30
RUN_SECONDS = 3600
MARKER = "*"
COLUMNS = ["customer_id", "day", "entity_type", "value", "score", "raw", "alerts", "tactics", "top_factor",
           "source", "computed_at"]


def _ts(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def rows_for(tenant_id: str, day: date, ranked: Iterable[Risk], source: str,
             at: Optional[datetime] = None) -> List[List[Any]]:
    at = at or datetime.now(timezone.utc)
    kept = [r for r in ranked if r.raw > 0][:KEEP_PER_DAY]
    rows = [[tenant_id, day, r.entity_type, r.value, int(r.score), float(r.raw), int(r.alerts), list(r.tactics),
             max(r.factors, key=lambda f: f.points).label[:300] if r.factors else "", source, at] for r in kept]
    rows.append([tenant_id, day, MARKER, "", 0, 0.0, len(kept), [], "", source, at])
    return rows


def replay(alerts: List[Dict[str, Any]], days: Iterable[date], now: datetime) -> Dict[date, List[Risk]]:
    """Each day's ranking as it stood at the end of that day (or now, for today), from alerts alone."""
    stamped = [(a, _ts(a.get("ts"))) for a in alerts]
    out: Dict[date, List[Risk]] = {}
    for day in days:
        cutoff = min(datetime.combine(day + timedelta(days=1), dtime.min, tzinfo=timezone.utc), now)
        seen = [a for a, t in stamped if t is not None and cutoff - WINDOW <= t <= cutoff]
        out[day] = rank(seen, cutoff, limit=KEEP_PER_DAY) if seen else []
    return out


class RiskHistoryStore:
    def __init__(self, client):
        self.client = client

    def write(self, rows: List[List[Any]]) -> None:
        if rows:
            self.client.insert("entity_risk_daily_mt", rows, column_names=COLUMNS)

    def days_run(self, tenant_id: str, since: date) -> List[date]:
        rows = self.client.query(
            "SELECT DISTINCT day FROM entity_risk_daily_mt WHERE customer_id = {t:String} "
            "AND entity_type = '*' AND value = '' AND day >= {s:Date} ORDER BY day",
            parameters={"t": tenant_id, "s": since}).result_rows
        return [r[0] for r in rows]

    def history(self, tenant_id: str, entity_type: str, value: str, days: int = HISTORY_DAYS,
                today: Optional[date] = None) -> List[Dict[str, Any]]:
        """One entry per day the job ran in the last `days`: the score then (0 without a row)."""
        today = today or datetime.now(timezone.utc).date()
        since = today - timedelta(days=days - 1)
        rows = self.client.query(
            "SELECT day, argMax(score, computed_at), argMax(alerts, computed_at), argMax(tactics, computed_at), "
            "argMax(top_factor, computed_at), argMax(source, computed_at) FROM entity_risk_daily_mt "
            "WHERE customer_id = {t:String} AND entity_type = {e:String} AND value = {v:String} "
            "AND day >= {s:Date} GROUP BY day",
            parameters={"t": tenant_id, "e": entity_type, "v": value, "s": since}).result_rows
        by_day = {r[0]: r for r in rows}
        out = []
        for day in self.days_run(tenant_id, since):
            r = by_day.get(day)
            out.append({"day": day.isoformat(), "score": int(r[1]) if r else 0, "alerts": int(r[2]) if r else 0,
                        "tactics": list(r[3]) if r else [], "top_factor": r[4] if r else "",
                        "source": r[5] if r else None})
        return out

    def scores_on(self, tenant_id: str, day: date) -> Optional[Dict[Tuple[str, str], int]]:
        """Every entity's score on `day`; None if the job didn't run for the tenant that day."""
        rows = self.client.query(
            "SELECT entity_type, value, argMax(score, computed_at) FROM entity_risk_daily_mt "
            "WHERE customer_id = {t:String} AND day = {d:Date} GROUP BY entity_type, value",
            parameters={"t": tenant_id, "d": day}).result_rows
        if not rows:
            return None
        return {(r[0], r[1]): int(r[2]) for r in rows if r[0] != MARKER}


AlertLoader = Callable[[int], Awaitable[List[Dict[str, Any]]]]


async def snapshot(store: RiskHistoryStore, tenant_id: str, load_alerts: AlertLoader,
                   now: Optional[datetime] = None, backfill_days: int = BACKFILL_DAYS) -> Dict[str, Any]:
    """Write today's ranking, and replay the days in the last `backfill_days` that have no run. Both are
    scored the same way, from alerts and intel, so the series is consistent from day to day."""
    now = now or datetime.now(timezone.utc)
    today = now.date()
    ran = set(await asyncio.to_thread(store.days_run, tenant_id, today - timedelta(days=backfill_days)))
    missing = [today - timedelta(days=n) for n in range(backfill_days, 0, -1)
               if today - timedelta(days=n) not in ran]
    # A tenant the job hasn't seen before, or days it didn't run, need older alerts too.
    alerts = await load_alerts((backfill_days if missing else 0) + WINDOW.days + 1)
    ranked = await asyncio.to_thread(replay, alerts, missing + [today], now)
    for day in missing:
        await asyncio.to_thread(store.write, rows_for(tenant_id, day, ranked[day], "replay", now))
    rows = rows_for(tenant_id, today, ranked[today], "live", now)
    await asyncio.to_thread(store.write, rows)
    return {"tenant_id": tenant_id, "day": today.isoformat(), "entities": len(rows) - 1,
            "replayed_days": len(missing)}


# -- the job ---------------------------------------------------------------------

_status: Dict[str, Any] = {"last_run": None}


def _client():
    from dependencies import get_clickhouse_client

    return get_clickhouse_client()


async def active_tenants(client) -> List[str]:
    rows = await asyncio.to_thread(lambda: client.query(
        "SELECT DISTINCT customer_id FROM security_events_mt WHERE created_at >= now() - INTERVAL 14 DAY "
        "AND status != 'false_positive'").result_rows)
    return [r[0] for r in rows]


async def run_once(now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    import entity_risk_service as service

    client = _client()
    store = RiskHistoryStore(client)
    results = []
    for tenant_id in await active_tenants(client):
        try:
            async def load(days: int, tenant_id: str = tenant_id) -> List[Dict[str, Any]]:
                return await asyncio.to_thread(service.to_alerts, await service._alert_rows(tenant_id, days))

            results.append(await snapshot(store, tenant_id, load, now))
        except Exception as e:  # one tenant's failure doesn't stop the others
            logger.warning("risk history for %s failed: %s", tenant_id, e)
            results.append({"tenant_id": tenant_id, "error": str(e)[:300]})
    _status["last_run"] = {"at": datetime.now(timezone.utc).isoformat(), "tenants": len(results),
                           "errors": sum(1 for r in results if "error" in r)}
    return results


async def job_loop(first_delay: float = 120.0) -> None:
    await asyncio.sleep(first_delay)  # after startup's own work
    while True:
        try:
            # In its own thread and event loop: DatabaseLayer's queries block the loop they run on, and
            # an hourly pass over every tenant must not stall the API's requests.
            import scheduler_lease

            if await scheduler_lease.acquire("risk-history", RUN_SECONDS):  # one API replica per run
                await asyncio.to_thread(asyncio.run, run_once())
        except Exception as e:
            logger.error("risk history run failed: %s", e)
        await asyncio.sleep(RUN_SECONDS)


def start() -> bool:
    """Hourly, unless LOGFORGE_RISK_HISTORY_JOB is off."""
    if os.getenv("LOGFORGE_RISK_HISTORY_JOB", "on").lower() in ("off", "false", "0"):
        return False
    asyncio.create_task(job_loop())
    return True
