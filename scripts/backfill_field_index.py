#!/usr/bin/env python3
"""
Index events stored before the persistent field catalogue existed
(migration 047): runs the materialized view's own SELECT over logs_raw_mt,
one day at a time, for events older than the view, into field_index_mt.

    CLICKHOUSE_URL=http://localhost:8124 python scripts/backfill_field_index.py [--tenant ID] [--days 30]

Events the view already saw (inserted after it was created) are left out,
so nothing is counted twice; running it again repeats the days it covers,
so run it once per tenant (or pass --until to resume).
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta


def query(url: str, user: str, password: str, sql: str) -> str:
    req = urllib.request.Request(f"{url}/?database=logforge", data=sql.encode(), method="POST",
                                 headers={"X-ClickHouse-User": user, "X-ClickHouse-Key": password})
    with urllib.request.urlopen(req, timeout=3600) as r:
        return r.read().decode().strip()


def view_select(url, user, password) -> tuple:
    """The view's SELECT (as ClickHouse stores it) and when it was created."""
    row = query(url, user, password, "SELECT as_select, toString(metadata_modification_time) FROM system.tables "
                                     "WHERE database = 'logforge' AND name = 'field_index_mv' FORMAT TabSeparatedRaw")
    if not row:
        sys.exit("field_index_mv doesn't exist: apply migration 047 first")
    select, created = row.split("\t")
    return select, datetime.fromisoformat(created)


def restrict(select: str, where: str) -> str:
    """Filter the inner SELECT's rows (FROM logforge.logs_raw_mt) with `where`."""
    new, n = re.subn(r"FROM (logforge\.)?logs_raw_mt\b", lambda m: f"{m.group(0)} WHERE {where}", select, count=1)
    if n != 1:
        sys.exit("unexpected view definition: can't find FROM logs_raw_mt")
    return new


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--tenant", help="one tenant (default: all)")
    p.add_argument("--days", type=int, default=400, help="how far back (the index keeps 400 days)")
    p.add_argument("--until", help="last day to index, YYYY-MM-DD (default: the view's creation)")
    a = p.parse_args()
    url = os.getenv("CLICKHOUSE_URL", "http://localhost:8124").rstrip("/")
    user, password = os.getenv("CLICKHOUSE_USER", "logforge"), os.getenv("CLICKHOUSE_PASSWORD", "logforge123")
    select, created = view_select(url, user, password)
    last = date.fromisoformat(a.until) if a.until else created.date()
    day = last - timedelta(days=a.days)
    tenant = f" AND customer_id = '{a.tenant.replace(chr(39), '')}'" if a.tenant else ""
    total = 0
    while day <= last:
        nxt = datetime.combine(day + timedelta(days=1), datetime.min.time())
        upper = min(nxt, created) if day == created.date() else nxt
        where = (f"ts >= toDateTime64('{day.isoformat()} 00:00:00', 3, 'UTC') "
                 f"AND ts < toDateTime64('{upper.isoformat(sep=' ')}', 3, 'UTC'){tenant}")
        count = int(query(url, user, password, f"SELECT count() FROM logs_raw_mt WHERE {where}") or 0)
        if count:
            began = time.time()
            query(url, user, password, "INSERT INTO field_index_mt " + restrict(select, where))
            total += count
            print(f"{day}: {count:,} events indexed in {time.time() - began:.1f} s")
        day += timedelta(days=1)
    print(f"done: {total:,} events")
    return 0


if __name__ == "__main__":
    sys.exit(main())
