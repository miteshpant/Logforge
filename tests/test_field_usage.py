"""
Which attrs keys queries read (apps/api/field_usage.py, migration 066), to choose the keys to promote:
the compiler reports the top-level keys a query reads, the API records them per tenant and day, and
the candidates are the unpromoted keys with the most query time. The live part needs ClickHouse
(LOGFORGE_TEST_CLICKHOUSE).
"""

import os
import sys
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import field_usage  # noqa: E402
from logql_pipeline import compile_pipeline  # noqa: E402

END = datetime(2026, 11, 29, tzinfo=timezone.utc)
START = END - timedelta(days=1)


def test_the_compiler_reports_the_attrs_keys_a_query_reads():
    q = compile_pipeline('| where attrs.outcome = "failure" and attrs.geo.city = "Oslo" '
                         '| stats count() by attrs.team, service', customer_id="t", start=START, end=END)
    assert q.attrs_keys == ["geo", "outcome", "team"]  # top-level keys only; promoted ones too
    assert compile_pipeline("| stats count() by service", customer_id="t", start=START, end=END).attrs_keys == []


class _Failing:
    def insert(self, *a, **k):
        raise RuntimeError("down")


def test_recording_never_fails_and_rejects_odd_keys():
    before = field_usage.dropped
    assert field_usage.record(_Failing(), "t", ["team"], 1.0) == 0 and field_usage.dropped == before + 1

    class Collect:
        rows = []

        def insert(self, table, rows, column_names):
            self.rows += rows

    c = Collect()
    assert field_usage.record(c, "t", ["team", "team", "bad key", "x" * 80], 0.5) == 1
    assert c.rows[0][2] == "team" and c.rows[0][3] == 1


def test_the_migration_for_a_candidate_is_the_compilers_expression():
    import promoted_attrs

    sql = field_usage.migration_sql(["team", "outcome", "bad key"])
    assert sql.count("ALTER TABLE") == 1  # outcome is promoted already, bad key is refused
    assert f"attr_team String MATERIALIZED {promoted_attrs.column_expression('team')};" in sql


@pytest.fixture(scope="module")
def client():
    from test_logql_pipeline_live import _client

    c = _client()
    if c is None or not c.query("EXISTS TABLE query_field_usage_mt").result_rows[0][0]:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse with migration 066 is required")
        pytest.skip("ClickHouse with migration 066 not reachable")
    return c


def test_candidates_rank_unpromoted_keys_by_query_time(client):
    a, b = f"fu-{uuid.uuid4().hex[:8]}", f"fu-{uuid.uuid4().hex[:8]}"
    key, other = f"k{uuid.uuid4().hex[:8]}", f"k{uuid.uuid4().hex[:8]}"
    try:
        for _ in range(3):
            field_usage.record(client, a, [key, "outcome"], 4.0)
        field_usage.record(client, b, [key], 2.0)
        field_usage.record(client, b, [other], 1.0)
        field_usage.record(client, a, [other], 0.5, day=date.today() - timedelta(days=60))  # outside the window
        found = {c["key"]: c for c in field_usage.candidates(client, days=30, limit=1000)}
        assert "outcome" not in found  # promoted already
        assert found[key]["queries"] == 4 and found[key]["seconds"] == 14.0 and found[key]["tenants"] == 2
        assert found[key]["top_tenants"][0] == {"tenant_id": a, "seconds": 12.0}
        assert found[other]["queries"] == 1 and found[other]["seconds"] == 1.0
        mine = field_usage.candidates(client, days=30, tenant_id=b, limit=1000)
        assert {c["key"] for c in mine} >= {key, other} and all(c["tenants"] == 1 for c in mine)
    finally:
        client.command("ALTER TABLE query_field_usage_mt DELETE WHERE customer_id IN ({a:String}, {b:String}) "
                       "SETTINGS mutations_sync = 2", parameters={"a": a, "b": b})
