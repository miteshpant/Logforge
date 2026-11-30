"""
Which `attrs` keys queries read, per tenant and day (enterprise plan 1.2, migration 066), so the keys
to promote to their own columns (promoted_attrs.py) are chosen from what tenants actually query, not
guessed. Each LogforgeQL query run through the API adds one to each top-level key it read, with its
run time; the table is a SummingMergeTree, so a day's rows collapse to one per (tenant, day, key).

`candidates()` ranks the keys that aren't promoted yet by the query time spent on queries reading
them over a window. `scripts/promotion_candidates.py` prints them with the migration that would
promote the top ones. Promoted columns are shared by every tenant (one table), so the choice is
made across tenants, weighted by how many use each key; per-tenant numbers say who would gain.

Recording never fails a query: a write that can't be made is dropped and counted.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional

TABLE = "query_field_usage_mt"
_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
dropped = 0


def record(client, tenant_id: str, keys: Iterable[str], seconds: float, day: Optional[date] = None) -> int:
    """Add one query reading `keys` (top-level attrs keys) that took `seconds`. Returns rows written."""
    global dropped
    rows = [[tenant_id, day or date.today(), k, 1, float(seconds)] for k in sorted(set(keys)) if _KEY.match(k)]
    if not rows:
        return 0
    try:
        client.insert(TABLE, rows, column_names=["customer_id", "day", "key", "queries", "seconds"])
    except Exception:  # noqa: BLE001 - usage statistics must never fail a query
        dropped += 1
        return 0
    return len(rows)


def candidates(client, days: int = 30, tenant_id: Optional[str] = None, limit: int = 20) -> List[Dict[str, Any]]:
    """Keys not yet promoted, the most query time first: {key, queries, seconds, tenants, top_tenants}."""
    import promoted_attrs

    where = "day >= {since:Date} AND key NOT IN {promoted:Array(String)}"
    params: Dict[str, Any] = {"since": date.today() - timedelta(days=days), "promoted": list(promoted_attrs.PROMOTED),
                              "limit": limit}
    if tenant_id:
        where += " AND customer_id = {t:String}"
        params["t"] = tenant_id
    rows = client.query(
        f"SELECT key, sum(q_t) AS q, sum(s_t) AS s, uniqExact(customer_id) AS tenants, "
        f"arraySlice(arrayReverseSort(x -> x.2, groupArray((customer_id, s_t))), 1, 5) AS top "
        f"FROM (SELECT key, customer_id, sum(queries) AS q_t, sum(seconds) AS s_t "
        f"      FROM {TABLE} WHERE {where} GROUP BY key, customer_id) "
        f"GROUP BY key ORDER BY s DESC, key LIMIT {{limit:UInt32}}", parameters=params).result_rows
    return [{"key": k, "queries": int(q), "seconds": round(float(s), 1), "tenants": int(t),
             "top_tenants": [{"tenant_id": tid, "seconds": round(float(ts), 1)} for tid, ts in top]}
            for k, q, s, t, top in rows]


def migration_sql(keys: Iterable[str]) -> str:
    """The ALTERs that would promote `keys` (each column exactly the compiler's expression)."""
    import promoted_attrs

    lines = []
    for key in keys:
        if not _KEY.match(key) or key in promoted_attrs.PROMOTED:
            continue
        lines.append(f"ALTER TABLE {promoted_attrs.TABLE} ADD COLUMN IF NOT EXISTS attr_{key.lower()} String "
                     f"MATERIALIZED {promoted_attrs.column_expression(key)};")
    return "\n".join(lines)
