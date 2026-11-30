"""
Promoted attributes (enterprise plan 1.2): frequently queried `attrs` keys
stored as their own columns of logs_raw_mt.

Reading `attrs.<key>` parses each event's JSON; at 100 M events that was most
of a query's time (docs/benchmarks). A promoted key is a MATERIALIZED column
whose expression is exactly what the query compiler reads for that key
(query_engine.attrs_path_sql), so the compiler can read the column instead and
every answer stays the same. ClickHouse fills the column for new events;
events stored before the column existed are computed from `attrs` on read
until `python scripts/materialize_promoted_attrs.py` backfills them.

Columns are added by migration 044, typed numeric ones by 065. To promote
another key, add it here and in a new migration (tests/test_promoted_attrs.py
checks they agree); `scripts/promotion_candidates.py` ranks the keys a
tenant's queries read most that aren't promoted yet.
"""

from __future__ import annotations

from typing import Optional

# key -> column. Single keys only (no dots): a dotted path reads nested JSON.
PROMOTED = {
    "outcome": "attr_outcome",
    "duration_ms": "attr_duration_ms",
    "uri": "attr_uri",
    "country": "attr_country",
    "method": "attr_method",
    "bytes": "attr_bytes",
    "user_agent": "attr_user_agent",
    "query": "attr_query",
}

# Keys whose values are numbers: a Nullable(Float64) column defined as exactly toFloat64OrNull of the
# string column (migration 065), which arithmetic, comparisons and numeric aggregates read instead of
# parsing the string on every row.
NUMERIC = {
    "duration_ms": "attr_duration_ms_num",
    "bytes": "attr_bytes_num",
}

TABLE = "logs_raw_mt"


def column_for(field: str, table: str) -> Optional[str]:
    """The column holding `attrs.<key>` in `table`, if the key is promoted there."""
    if table != TABLE or not field.startswith("attrs."):
        return None
    return PROMOTED.get(field[len("attrs."):])


def numeric_column_for(field: str, table: str) -> Optional[str]:
    """The typed column holding toFloat64OrNull(attrs.<key>), if the key has one."""
    if table != TABLE or not field.startswith("attrs."):
        return None
    return NUMERIC.get(field[len("attrs."):])


def columns_of(table: str) -> list:
    """The promoted columns `table` has (none for other tables)."""
    return list(PROMOTED.values()) + list(NUMERIC.values()) if table == TABLE else []


def column_expression(key: str) -> str:
    """The column's SQL: query_engine.attrs_path_sql with the key inline."""
    from query_engine import attrs_path_sql

    return attrs_path_sql(key, lambda _name, value: "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'")
