"""
Log patterns kept per service (enterprise plan 3.3, migration 050, docs/entities.md#log-patterns).

`| patterns` reads the window's lines (up to 1 M) and clusters them, so it
covers hours, not months. This job clusters each completed hour once and
keeps its templates per service and level (log_patterns_hourly_mt). A
`| patterns` query over a long window, on all logs or on services and levels
(`| where service = "x" and level = "error"`), re-clusters those stored
templates by their counts instead of reading the lines.

- Hourly, for each tenant with logs in the last LOOKBACK_HOURS, every
  completed hour not indexed yet is clustered (at most HOURS_PER_RUN with
  logs per tenant and run, oldest first, so a backlog catches up over a few
  runs). Hours without logs are recorded as indexed. Older hours:
  `python pattern_index.py backfill --tenant ID --days N`.
- An hour above HOUR_LINES lines is sampled: the first HOUR_LINES are
  clustered and their counts scaled up to the hour's total.
- log_pattern_runs_mt records each indexed hour; an hour without a run is
  reported as not indexed by the query, and the last unindexed hours before
  now (the current one, and the last if the job hasn't run yet) are read
  from the logs as before.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from log_patterns import Clusterer

logger = logging.getLogger(__name__)

HOUR_LINES = 200_000
HOURS_PER_RUN = 48
LOOKBACK_HOURS = 24 * 7
RUN_SECONDS = 3600
MIN_INDEX_HOURS = 24  # windows shorter than this read the lines, as before
COLUMNS = ["customer_id", "hour", "service", "level", "template", "count", "first_seen", "last_seen", "example"]
RUN_COLUMNS = ["customer_id", "hour", "lines", "clustered", "templates"]
UTC = timezone.utc


def utc(t: Optional[datetime]) -> Optional[datetime]:
    if t is None:
        return None
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)


def floor_hour(t: datetime) -> datetime:
    t = t if t.tzinfo else t.replace(tzinfo=UTC)
    return t.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


# -- which queries the index answers -------------------------------------------------

_COND = re.compile(r'^\s*(service|level)\s*==?\s*"((?:[^"\\]|\\.)*)"\s*$', re.I)


def index_filters(base: str) -> Optional[Dict[str, str]]:
    """{column: value} for a base query the index can answer, else None.

    All logs (`*` or nothing), or `| where` with `service = "x"` and/or
    `level = "y"` joined by `and`. Anything else (text search, other fields,
    or, not) needs the lines."""
    text = (base or "").strip()
    if text in ("", "*"):
        return {}
    m = re.fullmatch(r"\|\s*where\s+(.+)", text, re.I | re.S)
    if not m:
        return None
    out: Dict[str, str] = {}
    for part in re.split(r"\s+and\s+", m.group(1).strip(), flags=re.I):
        c = _COND.match(part)
        if not c or c.group(1).lower() in out:
            return None
        out[c.group(1).lower()] = c.group(2).replace('\\"', '"').replace("\\\\", "\\")
    return out


# -- indexing one hour ---------------------------------------------------------------

def cluster_hour(rows: Iterable[Tuple[datetime, str, str, str]]) -> Tuple[Dict[Tuple[str, str], Clusterer], int]:
    """(service, level) -> its clusterer, from (ts, service, level, msg) rows; and the row count."""
    clusterers: Dict[Tuple[str, str], Clusterer] = {}
    n = 0
    for ts, service, level, msg in rows:
        key = (service or "", level or "")
        clusterer = clusterers.get(key)
        if clusterer is None:
            clusterer = clusterers[key] = Clusterer()
        clusterer.add(msg, utc(ts))
        n += 1
    return clusterers, n


def rows_for(tenant_id: str, hour: datetime, clusterers: Dict[Tuple[str, str], Clusterer],
             scale: float = 1.0) -> List[List[Any]]:
    rows = []
    for (service, level), clusterer in clusterers.items():
        for t in clusterer.templates:
            if t.count:
                rows.append([tenant_id, hour, service, level, t.text, max(1, round(t.count * scale)),
                             t.first_seen or hour, t.last_seen or hour, t.example])
    return rows


class PatternIndex:
    def __init__(self, client):
        self.client = client

    def hours_with_logs(self, tenant_id: str, since: datetime, until: datetime) -> Dict[datetime, int]:
        rows = self.client.query(
            "SELECT toStartOfHour(ts) AS h, count() FROM logs_raw_mt WHERE customer_id = {t:String} "
            "AND ts >= {s:DateTime64(3, 'UTC')} AND ts < {u:DateTime64(3, 'UTC')} GROUP BY h",
            parameters={"t": tenant_id, "s": since, "u": until}).result_rows
        return {floor_hour(r[0]): int(r[1]) for r in rows}

    def indexed_hours(self, tenant_id: str, since: datetime, until: datetime) -> set:
        rows = self.client.query(
            "SELECT DISTINCT hour FROM log_pattern_runs_mt WHERE customer_id = {t:String} "
            "AND hour >= {s:DateTime('UTC')} AND hour < {u:DateTime('UTC')}",
            parameters={"t": tenant_id, "s": since, "u": until}).result_rows
        return {floor_hour(r[0]) for r in rows}

    def index_hour(self, tenant_id: str, hour: datetime, lines: Optional[int] = None) -> Dict[str, Any]:
        """Cluster one hour of a tenant's logs and store its templates (blocking)."""
        end = hour + timedelta(hours=1)
        params = {"t": tenant_id, "s": hour, "u": end}
        if lines is None:
            lines = int(self.client.query(
                "SELECT count() FROM logs_raw_mt WHERE customer_id = {t:String} AND ts >= {s:DateTime64(3, 'UTC')} "
                "AND ts < {u:DateTime64(3, 'UTC')}", parameters=params).result_rows[0][0])

        def stream():
            with self.client.query_row_block_stream(
                    "SELECT ts, service, level, msg FROM logs_raw_mt WHERE customer_id = {t:String} "
                    "AND ts >= {s:DateTime64(3, 'UTC')} AND ts < {u:DateTime64(3, 'UTC')} "
                    f"LIMIT {HOUR_LINES}", parameters=params) as blocks:
                for block in blocks:
                    yield from block

        clusterers, clustered = cluster_hour(stream())
        rows = rows_for(tenant_id, hour, clusterers, scale=(lines / clustered) if clustered else 1.0)
        if rows:
            self.client.insert("log_patterns_hourly_mt", rows, column_names=COLUMNS)
        self.client.insert("log_pattern_runs_mt", [[tenant_id, hour, lines, clustered, len(rows)]],
                           column_names=RUN_COLUMNS)
        return {"hour": hour.isoformat(), "lines": lines, "clustered": clustered, "templates": len(rows)}

    def pending(self, tenant_id: str, now: datetime, lookback_hours: int = LOOKBACK_HOURS) -> List[Tuple[datetime, int]]:
        """Completed hours in the lookback with no run, oldest first, with their line counts (0: no logs)."""
        until = floor_hour(now)
        since = until - timedelta(hours=lookback_hours)
        done = self.indexed_hours(tenant_id, since, until)
        counts = self.hours_with_logs(tenant_id, since, until)
        hours = (since + timedelta(hours=k) for k in range(lookback_hours))
        return [(h, counts.get(h, 0)) for h in hours if h not in done]

    def mark_empty(self, tenant_id: str, hours: List[datetime]) -> None:
        """Hours without logs: recorded as indexed, so a query doesn't report them missing."""
        if hours:
            self.client.insert("log_pattern_runs_mt", [[tenant_id, h, 0, 0, 0] for h in hours],
                               column_names=RUN_COLUMNS)

    def catch_up(self, tenant_id: str, now: datetime, lookback_hours: int = LOOKBACK_HOURS,
                 max_hours: int = HOURS_PER_RUN) -> int:
        """Index up to max_hours pending hours with logs (oldest first) and mark the empty ones."""
        pending = self.pending(tenant_id, now, lookback_hours)
        self.mark_empty(tenant_id, [h for h, n in pending if n == 0])
        busy = [(h, n) for h, n in pending if n > 0][:max_hours]
        for hour, lines in busy:
            self.index_hour(tenant_id, hour, lines)
        return len(busy)

    # -- reading ---------------------------------------------------------------------

    def templates(self, tenant_id: str, start: datetime, end: datetime,
                  filters: Dict[str, str]) -> List[Tuple[str, str, int, datetime, datetime, str]]:
        """(service, template, count, first, last, example) over whole hours in [start, end)."""
        where = ["customer_id = {t:String}", "hour >= {s:DateTime('UTC')}", "hour < {u:DateTime('UTC')}"]
        params: Dict[str, Any] = {"t": tenant_id, "s": start, "u": end}
        for column, value in filters.items():
            where.append(f"{column} = {{{column}:String}}")
            params[column] = value
        # FINAL: a re-indexed hour's rows replace the earlier ones.
        return [(r[0], r[1], r[2], utc(r[3]), utc(r[4]), r[5]) for r in self.client.query(
            "SELECT service, template, sum(count), min(first_seen), max(last_seen), any(example) "
            f"FROM log_patterns_hourly_mt FINAL WHERE {' AND '.join(where)} GROUP BY service, template "
            "ORDER BY sum(count) DESC LIMIT 200000", parameters=params).result_rows]


def run_from_index(client, tenant_id: str, filters: Dict[str, str], mode: str, start: datetime, end: datetime,
                   tail=None) -> Dict[str, Any]:
    """`| patterns` from stored templates (blocking). `tail(start, end, clusterer)` adds lines for the hours not
    indexed yet at the end of the window; the result says how many hours of the window had no index."""
    import time

    from pattern_query import BASELINE_DAYS, COLUMNS as RESULT_COLUMNS, MAX_PATTERNS

    began = time.perf_counter()
    index = PatternIndex(client)
    first, last = floor_hour(start), floor_hour(end)
    if last < end:
        last += timedelta(hours=1)
    indexed = index.indexed_hours(tenant_id, first, last)
    # The unindexed hours at the end (the job hasn't reached them) are read from the logs.
    tail_start = last
    while tail_start - timedelta(hours=1) >= first and tail_start - timedelta(hours=1) not in indexed:
        tail_start -= timedelta(hours=1)
    # ...but only the last two: older unindexed hours (the job off, or before it) are reported, not scanned.
    tail_start = min(max(tail_start, floor_hour(datetime.now(UTC)) - timedelta(hours=2), first), last)
    total_hours = int((last - first) / timedelta(hours=1))
    missing = sum(1 for k in range(int((tail_start - first) / timedelta(hours=1)))
                  if first + timedelta(hours=k) not in indexed)

    clusterer = Clusterer()
    baseline_start = first - timedelta(days=BASELINE_DAYS)
    baseline = index.templates(tenant_id, baseline_start, first, filters)
    clusterer.baseline((template, int(count)) for _, template, count, *_ in baseline)
    stored = index.templates(tenant_id, first, tail_start, filters)
    templates_in = 0
    for service, template, count, seen_first, seen_last, example in stored:
        clusterer.add(template, seen_first, service, weight=int(count), last=seen_last, example=example)
        templates_in += 1
    tail_lines = tail(max(tail_start, start), end, clusterer) if tail and tail_start < end else 0
    rows = clusterer.results(mode, with_baseline=bool(baseline))
    return {"rows": rows[:MAX_PATTERNS], "columns": RESULT_COLUMNS, "result_type": "table",
            "truncated": len(rows) > MAX_PATTERNS,
            "patterns": {"source": "index", "stored_templates": templates_in, "baseline_templates": len(baseline),
                         "lines": tail_lines, "hours": total_hours, "hours_not_indexed": missing,
                         "templates": len(rows), "mode": mode, "seconds": round(time.perf_counter() - began, 2)}}


# -- the job ---------------------------------------------------------------------

_status: Dict[str, Any] = {"last_run": None}


def _client():
    from dependencies import get_clickhouse_client

    return get_clickhouse_client()


def active_tenants(client, now: datetime) -> List[str]:
    rows = client.query("SELECT DISTINCT customer_id FROM logs_raw_mt WHERE ts >= {s:DateTime64(3, 'UTC')} "
                        "AND ts < {u:DateTime64(3, 'UTC')}",
                        parameters={"s": floor_hour(now) - timedelta(hours=LOOKBACK_HOURS),
                                    "u": floor_hour(now)}).result_rows
    return [r[0] for r in rows]


def run_once(now: Optional[datetime] = None, client=None) -> List[Dict[str, Any]]:
    """Index the pending hours of every active tenant (blocking)."""
    now = now or datetime.now(UTC)
    client = client or _client()
    index = PatternIndex(client)
    results = []
    for tenant_id in active_tenants(client, now):
        try:
            results.append({"tenant_id": tenant_id, "hours": index.catch_up(tenant_id, now)})
        except Exception as e:  # one tenant's failure doesn't stop the others
            logger.warning("pattern index for %s failed: %s", tenant_id, e)
            results.append({"tenant_id": tenant_id, "error": str(e)[:300]})
    _status["last_run"] = {"at": datetime.now(UTC).isoformat(), "tenants": len(results),
                           "hours": sum(r.get("hours", 0) for r in results),
                           "errors": sum(1 for r in results if "error" in r)}
    return results


async def job_loop(first_delay: float = 180.0) -> None:
    await asyncio.sleep(first_delay)
    while True:
        try:
            await asyncio.to_thread(run_once)  # blocking ClickHouse reads and clustering: off the event loop
        except Exception as e:
            logger.error("pattern index run failed: %s", e)
        await asyncio.sleep(RUN_SECONDS)


def _main(argv: Optional[List[str]] = None) -> int:
    """`backfill --tenant ID --days N`: index older hours (CLICKHOUSE_URL, CLICKHOUSE_USER, CLICKHOUSE_PASSWORD)."""
    import argparse
    from urllib.parse import urlparse

    import clickhouse_connect

    p = argparse.ArgumentParser(description="Index a tenant's older hours of log patterns")
    p.add_argument("command", choices=["backfill"])
    p.add_argument("--tenant", required=True)
    p.add_argument("--days", type=int, default=30)
    a = p.parse_args(argv)
    url = urlparse(os.getenv("CLICKHOUSE_URL", "http://localhost:8124"))
    client = clickhouse_connect.get_client(host=url.hostname, port=url.port or 8123,
                                           username=os.getenv("CLICKHOUSE_USER", "logforge"),
                                           password=os.getenv("CLICKHOUSE_PASSWORD", "logforge123"),
                                           database=os.getenv("CLICKHOUSE_DATABASE", "logforge"))
    index = PatternIndex(client)
    total = 0
    while True:
        n = index.catch_up(a.tenant, datetime.now(UTC), lookback_hours=a.days * 24)
        total += n
        print(f"{total} hours indexed")
        if n < HOURS_PER_RUN:
            return 0


def start() -> bool:
    """Hourly, unless LOGFORGE_PATTERN_INDEX_JOB is off."""
    if os.getenv("LOGFORGE_PATTERN_INDEX_JOB", "on").lower() in ("off", "false", "0"):
        return False
    asyncio.create_task(job_loop())
    return True


if __name__ == "__main__":
    import sys

    sys.exit(_main())
