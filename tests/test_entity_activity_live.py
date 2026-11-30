"""Entity activity per hour for behaviour baselines (enterprise plan 3.3, migration 051).

When the summaries cover the period, baselines read them instead of the logs;
when they don't (a new install, the job behind), the logs. Against ClickHouse
(LOGFORGE_TEST_CLICKHOUSE, migrations applied; skipped otherwise, unless
LOGFORGE_REQUIRE_CLICKHOUSE is set).
"""

import asyncio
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

import entity_activity as ea  # noqa: E402

UTC = timezone.utc
COLUMNS = ["ts", "host", "service", "level", "msg", "trace_id", "span_id", "attrs", "status", "src_ip", "user_id",
           "ingested_at", "severity_num", "facility", "parser_version", "customer_id"]


class FakeDB:
    """fetch_all answers for summary_window: the latest run hour, then the hours covered."""

    def __init__(self, last, covered):
        self.answers = [[{"last": last}], [{"n": covered}]]

    async def fetch_all(self, sql, params):
        return self.answers.pop(0)


def test_the_summaries_are_used_only_when_they_cover_the_baseline():
    now = datetime(2026, 11, 29, 12, 20, tzinfo=UTC)
    full = ea.BASELINE_DAYS * 24
    window = asyncio.run(ea.summary_window(FakeDB(datetime(2026, 11, 29, 11), full), now))
    assert window == (datetime(2026, 10, 30, 12, tzinfo=UTC), datetime(2026, 11, 29, 12, tzinfo=UTC))
    assert asyncio.run(ea.summary_window(FakeDB(datetime(2026, 11, 29, 11), full - 1), now)) is None  # filling
    assert asyncio.run(ea.summary_window(FakeDB(datetime(1970, 1, 1), 0), now)) is None  # never ran
    assert asyncio.run(ea.summary_window(FakeDB(None, 0), now)) is None


# -- against ClickHouse ----------------------------------------------------------

class Adapter:
    def __init__(self, client):
        self.client = client

    async def fetch_all(self, sql, params):
        return list(self.client.query(sql, parameters=params).named_results())


@pytest.fixture(scope="module")
def client():
    from test_logql_pipeline_live import _client

    client = _client()
    if client is None or not client.query("EXISTS TABLE entity_activity_hourly_mt").result_rows[0][0]:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse with migration 051 is required")
        pytest.skip("ClickHouse with migration 051 not reachable")
    import data_scope

    data_scope.install()
    return client


END = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)


@pytest.fixture(scope="module")
def tenant(client):
    """bob: 20 days on ws-1 from DE at office hours; his last day at 03:00 from RO on 12 hosts."""
    tenant = f"activity-{uuid.uuid4().hex[:8]}"
    rows = []

    def add(at, host, user, country, service="sshd"):
        rows.append([at, host, service, "info", "Accepted password", "", "", json.dumps({"geo": {"country": country}}),
                     0, "10.0.0.5", user, at, 0, 16, "v1", tenant])

    day0 = END.replace(hour=0) - timedelta(days=1)
    for day in range(2, 22):
        for hour in (9, 11, 14, 16):
            add(day0 - timedelta(days=day) + timedelta(hours=hour), "ws-1", "bob", "DE")
    last_day_3am = END - timedelta(hours=(END.hour - 3) % 24 or 24)
    for i in range(12):
        add(last_day_3am + timedelta(minutes=i), f"srv-{i}", "bob", "RO", service="vpn")
    for u in range(10):
        add(END - timedelta(hours=2), "ws-9", f"peer{u}", "DE")
    client.insert("logs_raw_mt", rows, column_names=COLUMNS)
    store = ea.ActivityStore(client)
    for hour in sorted({ea.floor_hour(r[0]) for r in rows}):
        store.aggregate_hour(hour, tenant_id=tenant)
    return tenant


def as_tuples(found):
    return {v: sorted((a.kind, a.severity, a.label) for a in items) for v, items in found.items()}


def test_summaries_give_the_anomalies_the_logs_give(client, tenant):
    from entity_baselines import BASELINE_DAYS, BaselineStore

    store = BaselineStore(Adapter(client))
    end = END + timedelta(hours=1)
    from_logs = asyncio.run(store.anomalies(tenant, "user", ["bob", "peer1"], now=end, source="logs"))
    window = (end - timedelta(days=BASELINE_DAYS), end)
    from_summaries = asyncio.run(store._from_summaries(tenant, "user", ["bob", "peer1"], window, end))
    assert {a.kind for a in from_logs["bob"]} >= {"country", "volume", "peers"}
    assert as_tuples(from_summaries) == as_tuples(from_logs)
    # Hosts too: srv-0 was reached by bob only once, ws-1 every day.
    hosts = ["ws-1", "srv-0", "ws-9"]
    assert as_tuples(asyncio.run(store._from_summaries(tenant, "host", hosts, window, end))) == \
        as_tuples(asyncio.run(store.anomalies(tenant, "host", hosts, now=end, source="logs")))


def test_a_repair_replaces_a_tenants_hour(client, tenant):
    store = ea.ActivityStore(client)
    hour = ea.floor_hour(END - timedelta(hours=2))
    count = """SELECT sum(events) FROM entity_activity_hourly_mt WHERE customer_id = {t:String}
               AND hour = {h:DateTime('UTC')} AND entity_type = 'user'"""
    before = client.query(count, parameters={"t": tenant, "h": hour}).result_rows[0][0]
    store.aggregate_hour(hour, tenant_id=tenant)
    assert client.query(count, parameters={"t": tenant, "h": hour}).result_rows[0][0] == before == 10


def test_the_summaries_follow_data_scopes(client, tenant):
    from data_scope import DataScope, scoped

    sql = "SELECT DISTINCT service FROM entity_activity_hourly_mt WHERE customer_id = {t:String}"
    assert {r[0] for r in client.query(sql, parameters={"t": tenant}).result_rows} == {"sshd", "vpn"}
    with scoped(DataScope(services=("sshd",))):
        assert {r[0] for r in client.query(sql, parameters={"t": tenant}).result_rows} == {"sshd"}
