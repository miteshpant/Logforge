"""Log patterns kept per service (enterprise plan 3.3, migration 050).

Which queries the index answers, and re-clustering stored templates, run
without ClickHouse. The rest inserts logs for a fresh tenant into
logs_raw_mt and indexes them (LOGFORGE_TEST_CLICKHOUSE, migrations applied;
skipped otherwise, unless LOGFORGE_REQUIRE_CLICKHOUSE is set).
"""

import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests"))

import pattern_index as pi  # noqa: E402
from log_patterns import Clusterer  # noqa: E402

UTC = timezone.utc
COLUMNS = ["ts", "host", "service", "level", "msg", "trace_id", "span_id", "attrs", "status", "src_ip", "user_id",
           "ingested_at", "severity_num", "facility", "parser_version", "customer_id"]


def test_the_queries_the_index_answers():
    assert pi.index_filters("") == {} and pi.index_filters("*") == {}
    assert pi.index_filters('| where service = "sshd"') == {"service": "sshd"}
    assert pi.index_filters('| where service == "api" and level = "error"') == {"service": "api", "level": "error"}
    assert pi.index_filters('| where level = "a \\"b\\""') == {"level": 'a "b"'}
    for needs_lines in ['"timeout"', '| where host = "a"', '| where service = "a" or level = "b"',
                        '| where service = "a" | where level = "b"', '| where service = "a" and service = "b"',
                        '| where service != "a"']:
        assert pi.index_filters(needs_lines) is None, needs_lines


def lines(n_hours=3):
    out = []
    for h in range(n_hours):
        for i in range(40):
            out.append(f"Accepted password for user{i % 7} from 10.0.{h}.{i} port {4000 + i} ssh2")
            out.append(f"Failed password for invalid user admin{i % 3} from 192.0.2.{i} port {5000 + i} ssh2")
        out.append(f"session opened for user root by (uid={h})")
    return out


def test_stored_templates_recluster_to_the_same_counts():
    """Clustering each hour, then the hours' templates by count, gives what clustering all lines gives."""
    direct = Clusterer()
    for line in lines():
        direct.add(line)
    combined = Clusterer()
    per_hour = [lines()[k * 81:(k + 1) * 81] for k in range(3)]
    for chunk in per_hour:
        hour = Clusterer()
        for line in chunk:
            hour.add(line)
        for t in hour.templates:
            combined.add(t.text, weight=t.count, example=t.example)
    assert sorted((r["pattern"], r["count"]) for r in combined.results()) == \
        sorted((r["pattern"], r["count"]) for r in direct.results())


# -- against ClickHouse ----------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    from test_logql_pipeline_live import _client

    client = _client()
    if client is None or not client.query("EXISTS TABLE log_patterns_hourly_mt").result_rows[0][0]:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse with migration 050 is required")
        pytest.skip("ClickHouse with migration 050 not reachable")
    import data_scope

    data_scope.install()
    return client


NOW = datetime.now(UTC).replace(minute=30, second=0, microsecond=0)


def insert(client, tenant, rows):
    client.insert("logs_raw_mt", [[ts, "h1", service, level, msg, "", "", json.dumps({}), 0, "", "", ts, 0, 16, "v1",
                                   tenant] for ts, service, level, msg in rows], column_names=COLUMNS)


@pytest.fixture(scope="module")
def tenant(client):
    """Three days of sshd and api logs; on the last day a new api error appears."""
    tenant = f"pidx-{uuid.uuid4().hex[:10]}"
    rows = []
    for d in range(3, 0, -1):
        for h in range(0, 24, 6):
            t = pi.floor_hour(NOW) - timedelta(days=d, hours=-h)
            for i in range(20):
                rows.append((t + timedelta(seconds=i), "sshd", "info", f"Accepted password for user{i % 4} from 10.0.0.{i} port {4000 + i} ssh2"))
                rows.append((t + timedelta(seconds=i), "api", "info", f"GET /orders/{i} 200 {i * 3}ms"))
            if d == 1:
                rows.append((t, "api", "error", f"payment provider timeout after {h + 30}s for order {h}"))
    # And the current hour, not indexed yet.
    rows.append((pi.floor_hour(NOW) + timedelta(minutes=1), "api", "error", "payment provider timeout after 31s for order 9"))
    insert(client, tenant, rows)
    return tenant


def test_hours_are_indexed_once_and_answer_patterns(client, tenant):
    index = pi.PatternIndex(client)
    assert index.catch_up(tenant, NOW, lookback_hours=24 * 4) == 12  # hours with logs
    assert index.catch_up(tenant, NOW, lookback_hours=24 * 4) == 0  # nothing pending: each hour once
    assert len(index.indexed_hours(tenant, pi.floor_hour(NOW) - timedelta(days=4), pi.floor_hour(NOW))) == 96

    start, end = NOW - timedelta(days=4), NOW + timedelta(minutes=10)
    tail_seen = []

    def tail(begin, finish, clusterer):
        tail_seen.append((begin, finish))
        clusterer.add("payment provider timeout after 31s for order 9", begin, "api")
        return 1

    out = pi.run_from_index(client, tenant, {}, "all", start, end, tail)
    rows = {r["pattern"]: r for r in out["rows"]}
    assert out["patterns"]["source"] == "index" and out["patterns"]["hours_not_indexed"] == 0
    assert rows["Accepted password for <*> from <*> port <*> ssh2"]["count"] == 240
    assert rows["GET /orders/<*> <*> <*>"]["count"] == 240
    assert rows["payment provider timeout after <*> for order <*>"]["count"] == 5  # 4 indexed + the tail's
    assert tail_seen and tail_seen[0][0] >= pi.floor_hour(NOW) - timedelta(hours=2)

    errors = pi.run_from_index(client, tenant, {"service": "api", "level": "error"}, "all", start, end)
    assert [r["pattern"] for r in errors["rows"]] == ["payment provider timeout after <*> for order <*>"]
    assert errors["rows"][0]["services"] == "api"


def test_new_patterns_against_the_stored_baseline(client, tenant):
    window_start = pi.floor_hour(NOW) - timedelta(days=1)
    new = pi.run_from_index(client, tenant, {"service": "api"}, "new", window_start, pi.floor_hour(NOW))
    assert [r["pattern"] for r in new["rows"]] == ["payment provider timeout after <*> for order <*>"]
    assert new["patterns"]["baseline_templates"] > 0


def test_a_missing_hour_is_reported(client, tenant):
    hour = pi.floor_hour(NOW) - timedelta(days=2)
    client.command("ALTER TABLE log_pattern_runs_mt DELETE WHERE customer_id = {t:String} AND hour = {h:DateTime('UTC')}",
                   parameters={"t": tenant, "h": hour}, settings={"mutations_sync": 1})
    out = pi.run_from_index(client, tenant, {}, "all", NOW - timedelta(days=4), pi.floor_hour(NOW))
    assert out["patterns"]["hours_not_indexed"] == 1
    assert pi.PatternIndex(client).catch_up(tenant, NOW, lookback_hours=24 * 4) == 1  # re-indexed...
    again = pi.run_from_index(client, tenant, {}, "all", NOW - timedelta(days=4), pi.floor_hour(NOW))
    assert again["patterns"]["hours_not_indexed"] == 0  # ...and its rows replaced, not added
    assert {r["pattern"]: r["count"] for r in again["rows"]}["GET /orders/<*> <*> <*>"] == 240


def test_a_busy_hour_is_sampled_and_scaled(client, monkeypatch):
    tenant = f"pidx-busy-{uuid.uuid4().hex[:8]}"
    hour = pi.floor_hour(NOW) - timedelta(hours=5)
    insert(client, tenant, [(hour + timedelta(seconds=i), "api", "info", f"GET /items/{i} 200") for i in range(500)])
    monkeypatch.setattr(pi, "HOUR_LINES", 100)
    done = pi.PatternIndex(client).index_hour(tenant, hour)
    assert (done["lines"], done["clustered"]) == (500, 100)
    out = pi.run_from_index(client, tenant, {}, "all", hour - timedelta(hours=20), hour + timedelta(hours=1))
    assert out["rows"][0]["count"] == 500


def test_the_index_follows_data_scopes(client, tenant):
    from data_scope import DataScope, scoped

    with scoped(DataScope(services=("sshd",))):
        out = pi.run_from_index(client, tenant, {}, "all", NOW - timedelta(days=4), pi.floor_hour(NOW))
    assert {r["services"] for r in out["rows"]} == {"sshd"}
