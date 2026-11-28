#!/usr/bin/env python3
"""
Backfill the promoted-attribute columns (apps/api/promoted_attrs.py,
migration 044) for events stored before the columns existed.

New events get the columns on insert. Older parts compute them from `attrs`
on every read, which is as slow as before, until this has run. It runs one
ClickHouse mutation per column (ALTER TABLE ... MATERIALIZE COLUMN), which
writes the column's files for every existing part and leaves the rest of
the part as it is. Each column takes roughly a pass over `attrs`; check free
disk first (each column's size is printed after it finishes).

    CLICKHOUSE_URL=http://localhost:8124 python scripts/materialize_promoted_attrs.py [--columns attr_outcome,...]
"""

import argparse
import os
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import promoted_attrs  # noqa: E402


def sql(query: str) -> str:
    base = os.getenv("CLICKHOUSE_URL", "http://localhost:8123")
    params = urllib.parse.urlencode({"database": os.getenv("CLICKHOUSE_DATABASE", "logforge")})
    req = urllib.request.Request(f"{base}/?{params}", data=query.encode(), method="POST")
    req.add_header("X-ClickHouse-User", os.getenv("CLICKHOUSE_USER", "logforge"))
    req.add_header("X-ClickHouse-Key", os.getenv("CLICKHOUSE_PASSWORD", "logforge123"))
    with urllib.request.urlopen(req, timeout=600) as resp:
        return resp.read().decode()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--columns", help="comma-separated; default: every promoted column")
    args = parser.parse_args()
    columns = args.columns.split(",") if args.columns else list(promoted_attrs.PROMOTED.values())
    unknown = set(columns) - set(promoted_attrs.PROMOTED.values())
    if unknown:
        print(f"Not promoted columns: {sorted(unknown)}", file=sys.stderr)
        return 2
    table = promoted_attrs.TABLE
    for column in columns:
        began = time.time()
        sql(f"ALTER TABLE {table} MATERIALIZE COLUMN {column}")
        while sql(f"SELECT count() FROM system.mutations WHERE table = '{table}' AND NOT is_done "
                  f"AND position(command, '{column}') > 0").strip() != "0":
            time.sleep(2)
        size = sql(f"SELECT formatReadableSize(sum(data_compressed_bytes)) FROM system.columns "
                   f"WHERE table = '{table}' AND name = '{column}'").strip()
        print(f"{column}: {time.time() - began:.0f} s, {size} on disk", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
