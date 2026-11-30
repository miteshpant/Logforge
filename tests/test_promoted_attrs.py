"""Promoted attributes (enterprise plan 1.2): the migration's columns are
exactly what the compiler reads for those keys, and the compiler reads the
column only where it exists."""

import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import promoted_attrs  # noqa: E402
from logql_pipeline import compile_pipeline  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
END = datetime(2026, 11, 28, tzinfo=timezone.utc)
START = END - timedelta(days=7)


def test_the_migration_defines_each_column_as_the_compilers_expression():
    sql = (ROOT / "infra/docker/clickhouse/migrations/044_promoted_attrs.sql").read_text()
    defined = dict(re.findall(r"ADD COLUMN IF NOT EXISTS (\w+) String MATERIALIZED (.+);", sql))
    assert set(defined) == set(promoted_attrs.PROMOTED.values())
    for key, column in promoted_attrs.PROMOTED.items():
        assert defined[column] == promoted_attrs.column_expression(key), key


def test_promoted_keys_compile_to_their_column_and_others_to_json():
    q = compile_pipeline('| where attrs.outcome = "failure" | stats count() by attrs.country, attrs.team',
                         customer_id="t", start=START, end=END)
    assert "attr_outcome" in q.sql and "attr_country" in q.sql
    # attrs.team is not promoted: still read from the JSON
    assert "team" in q.params.values() and "JSONExtractString(attrs" in q.sql


def test_promoted_keys_skip_the_json_prefilter_and_others_keep_it():
    """position(attrs, ...) would read the whole JSON column the promoted column avoids reading."""
    q = compile_pipeline('| where attrs.outcome = "failure"', customer_id="t", start=START, end=END)
    assert "position(attrs," not in q.sql and "(attr_outcome = " in q.sql
    other = compile_pipeline('| where attrs.team = "core"', customer_id="t", start=START, end=END)
    assert "position(attrs," in other.sql


def test_the_numeric_migration_matches_and_arithmetic_reads_typed_columns():
    sql = (ROOT / "infra/docker/clickhouse/migrations/065_promoted_numeric.sql").read_text()
    defined = dict(re.findall(r"ADD COLUMN IF NOT EXISTS (\w+) Nullable\(Float64\) MATERIALIZED (.+);", sql))
    assert set(defined) == set(promoted_attrs.NUMERIC.values())
    for key, column in promoted_attrs.NUMERIC.items():
        assert defined[column] == f"toFloat64OrNull({promoted_attrs.PROMOTED[key]})", key
    q = compile_pipeline('| where attrs.duration_ms > 500 | stats avg(attrs.bytes) as b, count() by attrs.method',
                         customer_id="t", start=START, end=END)
    assert "attr_duration_ms_num" in q.sql and "attr_bytes_num" in q.sql and "toFloat64OrNull(attr_" not in q.sql
    # a string comparison still reads the string column
    q = compile_pipeline('| where attrs.duration_ms = "120"', customer_id="t", start=START, end=END)
    assert "attr_duration_ms_num" not in q.sql.split("WHERE", 2)[-1]


def test_other_tables_never_use_the_columns():
    q = compile_pipeline('| where attrs.outcome = "failure"', customer_id="t", start=START, end=END,
                         table="archive_placeholder")
    assert "attr_outcome" not in q.sql
    assert promoted_attrs.column_for("attrs.outcome", "logs_raw_mt") == "attr_outcome"
    assert promoted_attrs.column_for("attrs.outcome.deep", "logs_raw_mt") is None
    assert promoted_attrs.column_for("ocsf.outcome", "logs_raw_mt") is None


def test_the_base_relation_names_the_promoted_columns():
    """`SELECT *` leaves MATERIALIZED columns out, so the base names them."""
    q = compile_pipeline('| where attrs.outcome = "failure"', customer_id="t", start=START, end=END)
    assert "SELECT *, attr_outcome, attr_duration_ms" in q.sql and "attr_bytes_num" in q.sql
    other = compile_pipeline('| where attrs.outcome = "failure"', customer_id="t", start=START, end=END,
                             table="archive_placeholder")
    assert "SELECT *," not in other.sql
