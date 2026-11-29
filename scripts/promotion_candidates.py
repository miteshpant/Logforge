"""
The attrs keys worth promoting to their own columns (enterprise plan 1.2): keys tenants' queries read
that aren't promoted yet, the most query time first, from query_field_usage_mt (apps/api/field_usage.py),
and the migration that would promote the top ones.

    CLICKHOUSE_URL=http://localhost:8123 python scripts/promotion_candidates.py [--days 30] [--tenant ID] [--top 3]

Promoting is a schema change for every tenant: review the list, add the keys to
apps/api/promoted_attrs.py, put the printed ALTERs in a new migration, then backfill with
scripts/materialize_promoted_attrs.py.
"""

from __future__ import annotations

import argparse
import os
import sys
from urllib.parse import urlparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import field_usage  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--tenant")
    parser.add_argument("--top", type=int, default=3, help="keys to put in the migration")
    args = parser.parse_args()
    import clickhouse_connect

    url = urlparse(os.getenv("CLICKHOUSE_URL", "http://localhost:8123"))
    client = clickhouse_connect.get_client(host=url.hostname, port=url.port or 8123,
                                           username=os.getenv("CLICKHOUSE_USER", "logforge"),
                                           password=os.getenv("CLICKHOUSE_PASSWORD", "logforge123"),
                                           database=os.getenv("CLICKHOUSE_DATABASE", "logforge"))
    found = field_usage.candidates(client, days=args.days, tenant_id=args.tenant)
    if not found:
        print("No unpromoted attrs keys were queried in the window.")
        return 0
    print(f"{'key':<24} {'queries':>8} {'seconds':>9} {'tenants':>8}  heaviest tenants")
    for c in found:
        top = ", ".join(f"{t['tenant_id']} ({t['seconds']} s)" for t in c["top_tenants"][:3])
        print(f"{c['key']:<24} {c['queries']:>8} {c['seconds']:>9} {c['tenants']:>8}  {top}")
    print("\n-- migration for the top keys:")
    print(field_usage.migration_sql(c["key"] for c in found[: args.top]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
