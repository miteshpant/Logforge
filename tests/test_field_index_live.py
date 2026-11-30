"""Persistent field catalogue (enterprise plan 2.3, migration 047): every
field of every event, per day, service and type, kept for 400 days.

The merge and history logic are tested without ClickHouse; the rest inserts
events into the real logs_raw_mt (LOGFORGE_TEST_CLICKHOUSE, migrations
applied; skipped otherwise) and reads them back through the materialized
view and the API's queries.
"""

import json
import os
import subprocess
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests"))

import field_index  # noqa: E402


def T(day, hour=10):
    return datetime(2026, 11, day, hour, tzinfo=timezone.utc)


# -- without ClickHouse ------------------------------------------------------

def test_merge_keeps_every_indexed_field_with_its_types_and_adds_sample_details():
    index = [
        {"field": "*", "type": "event", "events": 1000, "first_seen": T(1), "last_seen": T(20), "services": ["web"]},
        {"field": "attrs.status", "type": "number", "events": 900, "first_seen": T(1), "last_seen": T(10), "services": ["web"]},
        {"field": "attrs.status", "type": "string", "events": 100, "first_seen": T(11), "last_seen": T(20), "services": ["web"]},
        {"field": "attrs.rare", "type": "string", "events": 1, "first_seen": T(3), "last_seen": T(3), "services": ["batch"]},
    ]
    sampled = {"sampled_events": 50, "fields": [
        {"name": "attrs.status", "type": "string", "schema": False, "present": 50, "presence_pct": 100.0,
         "cardinality": 3, "cardinality_capped": False, "examples": [{"value": "OK", "count": 50}], "services": ["web"]},
        {"name": "ocsf.http_response.code", "type": "number", "schema": True, "present": 50, "presence_pct": 100.0,
         "cardinality": 3, "cardinality_capped": False, "examples": [], "services": ["web"]}]}
    out = field_index.merge(index, sampled)
    by = {f["name"]: f for f in out["fields"]}
    assert out["events"] == 1000 and out["sampled_events"] == 50
    status = by["attrs.status"]
    assert (status["type"], status["type_changed"], status["events"], status["presence_pct"]) == ("number", True, 1000, 100.0)
    assert [t["type"] for t in status["types"]] == ["number", "string"] and status["examples"][0]["value"] == "OK"
    assert status["first_seen"].startswith("2026-11-01") and status["last_seen"].startswith("2026-11-20")
    # A field the sample never saw is still listed (the point of the index).
    assert by["attrs.rare"]["events"] == 1 and by["attrs.rare"]["presence_pct"] == 0.1 and by["attrs.rare"]["examples"] == []
    # Derived schema fields come from the sample.
    assert by["ocsf.http_response.code"]["indexed"] is False
    assert [f["name"] for f in out["fields"]][:1] == ["attrs.status"]


def test_history_per_day_and_type_changes():
    rows = [{"day": date(2026, 11, 1), "field": "*", "type": "event", "events": 10},
            {"day": date(2026, 11, 1), "field": "attrs.status", "type": "number", "events": 10},
            {"day": date(2026, 11, 2), "field": "*", "type": "event", "events": 10},
            {"day": date(2026, 11, 2), "field": "attrs.status", "type": "number", "events": 2},
            {"day": date(2026, 11, 2), "field": "attrs.status", "type": "string", "events": 8},
            {"day": date(2026, 11, 3), "field": "*", "type": "event", "events": 5}]
    h = field_index.history(rows, "attrs.status")
    assert [(d["day"], d["events"], d["with_field"]) for d in h["days"]] == [
        ("2026-11-01", 10, 10), ("2026-11-02", 10, 10), ("2026-11-03", 5, 0)]
    assert h["days"][1]["types"] == {"number": 2, "string": 8}
    assert h["type_changes"] == [{"day": "2026-11-02", "from": "number", "to": "string"}]


# -- against ClickHouse ----------------------------------------------------------

@pytest.fixture()
def ch():
    from test_logql_pipeline_live import _client

    client = _client()
    if client is None:
        pytest.skip("ClickHouse is not reachable")
    if not client.query("EXISTS TABLE field_index_mv").result_rows[0][0]:
        pytest.skip("migration 047 not applied")
    return client


def insert(client, tenant, rows):
    cols = ["customer_id", "ts", "service", "level", "host", "msg", "src_ip", "attrs"]
    client.insert("logs_raw_mt", [[tenant, r["ts"], r.get("service", "web"), "info", "h1", "m", r.get("src_ip", ""),
                                   json.dumps(r["attrs"])] for r in rows], column_names=cols)


def fetch(client, sql, params):
    result = client.query(sql, parameters=params)
    return [dict(zip(result.column_names, r)) for r in result.result_rows]


def test_every_event_is_indexed_with_type_history(ch):
    tenant = f"fi-{uuid.uuid4().hex[:10]}"
    day1, day2 = datetime.now(timezone.utc) - timedelta(days=2), datetime.now(timezone.utc) - timedelta(days=1)
    rows = [{"ts": day1, "src_ip": "10.0.0.1",
             "attrs": {"status": 200, "client": "198.51.100.7", "http": {"method": "GET", "req": {"bytes": 5}}}}
            for _ in range(300)]
    rows += [{"ts": day2, "attrs": {"status": "OK", "http": {"method": "POST"}, "flag": True, "tags": ["x"]}} for _ in range(200)]
    rows += [{"ts": day2, "service": "batch", "attrs": {"once": "only here", "source_format": "json"}}]
    insert(ch, tenant, rows)
    start, end = day1 - timedelta(days=1), datetime.now(timezone.utc)
    sql, params = field_index.index_sql(tenant, start, end)
    out = field_index.merge(fetch(ch, sql, params), {"fields": []})
    by = {f["name"]: f for f in out["fields"]}
    assert out["events"] == 501
    assert by["attrs.status"]["type_changed"] and {t["type"]: t["events"] for t in by["attrs.status"]["types"]} == {
        "number": 300, "string": 200}
    assert by["attrs.client"]["type"] == "ip" and by["src_ip"]["type"] == "ip"
    assert by["attrs.http.method"]["events"] == 500 and by["attrs.http.req.bytes"]["type"] == "number"
    assert by["attrs.flag"]["type"] == "boolean" and by["attrs.tags"]["type"] == "array"
    assert by["attrs.once"]["events"] == 1 and by["attrs.once"]["services"] == ["batch"]  # a sample would miss it
    assert "attrs.source_format" not in by  # added by ingest, not the sender
    sql, params = field_index.index_sql(tenant, start, end, service="batch")
    assert {r["field"] for r in fetch(ch, sql, params)} >= {"*", "attrs.once"}

    sql, params = field_index.history_sql(tenant, "attrs.status", start, end)
    h = field_index.history(fetch(ch, sql, params), "attrs.status")
    assert [d["with_field"] for d in h["days"]] == [300, 200]
    assert h["type_changes"] == [{"day": day2.date().isoformat(), "from": "number", "to": "string"}]
    # Another tenant sees none of it.
    sql, params = field_index.index_sql(f"other-{tenant}", start, end)
    assert fetch(ch, sql, params) == []


def test_backfill_runs_the_views_own_select(ch):
    tenant = f"fi-bf-{uuid.uuid4().hex[:8]}"
    created = ch.query("SELECT metadata_modification_time FROM system.tables WHERE name = 'field_index_mv'").result_rows[0][0]
    old = (created - timedelta(days=3)).replace(tzinfo=timezone.utc)
    insert(ch, tenant, [{"ts": old, "attrs": {"legacy": 1}} for _ in range(40)])
    # The view indexed them on insert; a backfill over those days adds them
    # again (so it's for events stored before the view: run it once).
    env = {**os.environ, "CLICKHOUSE_URL": f"http://{os.getenv('LOGFORGE_TEST_CLICKHOUSE', 'localhost:8124')}"}
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "backfill_field_index.py"), "--tenant", tenant,
                          "--days", "5"], env=env, capture_output=True, text=True, timeout=300)
    assert out.returncode == 0, out.stderr
    assert "40 events indexed" in out.stdout
    sql, params = field_index.index_sql(tenant, old - timedelta(days=1), datetime.now(timezone.utc))
    counts = {r["field"]: int(r["events"]) for r in fetch(ch, sql, params)}
    assert counts["attrs.legacy"] == 80 and counts["*"] == 80
