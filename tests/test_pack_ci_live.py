"""
Pack CI, live (Phase 7): each pack's parsed samples are stored in a scratch
copy of logs_raw_mt, and every dashboard panel and saved search of the pack
runs against them in ClickHouse. A query that errors fails the pack, and
each dashboard must show data from the samples.

Skipped without ClickHouse; the live-stack CI job runs it.
"""

import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

import dashboard_queries as dq
import logql_pipeline as lp
import pack_ci
import source_packs as sp
from test_logql_pipeline_live import MIGRATION, _client

NOW = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)
COLUMNS = ["ts", "host", "service", "level", "msg", "trace_id", "span_id", "attrs", "status", "src_ip", "user_id",
           "ingested_at", "severity_num", "facility", "parser_version", "customer_id"]
CATALOGUE, _ = sp.load_catalogue()


def row(event, ts, tenant):
    status = event.get("status") or 0
    try:
        status = int(status)
    except (TypeError, ValueError):
        status = 0
    return [ts, str(event.get("host") or ""), str(event.get("service") or ""), str(event.get("level") or "info"),
            str(event.get("msg") or ""), str(event.get("trace_id") or ""), "", json.dumps(event.get("attrs") or {}),
            status, str(event.get("src_ip") or ""), str(event.get("user_id") or ""), ts, 0, 16, "v1", tenant]


@pytest.fixture(scope="module")
def ch():
    client = _client()
    if client is None:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE") == "1":
            pytest.fail("ClickHouse is not reachable and LOGFORGE_REQUIRE_CLICKHOUSE=1")
        pytest.skip("ClickHouse is not reachable")
    sql = "\n".join(l for l in open(MIGRATION).read().splitlines() if not l.lstrip().startswith("--"))
    for statement in sql.split(";"):
        if "CREATE TABLE" in statement:
            client.command(statement)
    table = f"test_packs_{uuid.uuid4().hex[:8]}"
    client.command(f"CREATE TABLE {table} AS logs_raw_mt")
    yield client, table
    client.command(f"DROP TABLE IF EXISTS {table}")


@pytest.mark.parametrize("pack", CATALOGUE, ids=[p.id for p in CATALOGUE])
def test_pack_queries_run_on_its_samples(ch, pack):
    client, table = ch
    tenant = f"pack-ci-{pack.id}"
    report = pack_ci.check_pack(pack, now=NOW)
    assert report.ok, report.failures
    rows = []
    # An overview pack shows the source packs' data: every source pack's samples, and every panel must show data.
    sources = [pack_ci.check_pack(p, now=NOW) for p in CATALOGUE if p.kind == "source"] \
        if pack.kind == "overview" else [report]
    for events in (e for r in sources for e in r.events.values()):
        for i, event in enumerate(events):
            rows.append(row(event, NOW - timedelta(minutes=50) + timedelta(seconds=i * 10 % 2400), tenant))
    client.insert(table, rows, column_names=COLUMNS)
    if pack.lookups:
        client.insert("lookup_rows_mt", [[tenant, name, 1, key, values] for name, t in pack.lookups.items()
                                         for key, values in t["rows"].items()],
                      column_names=["tenant_id", "lookup", "version", "key", "values"])
    lookups = {name: lp.LookupMeta(name, 1, t["columns"], t["key"]) for name, t in pack.lookups.items()}
    start, end = NOW - timedelta(hours=1), NOW

    def run(query, variables=None):
        compiled = lp.compile_pipeline(query, customer_id=tenant, start=start, end=end, table=table,
                                       lookups=lookups, variables=variables or {})
        return lp.execute(client, compiled)

    try:
        for search in pack.searches:
            run(search.query)
        for dashboard in pack.dashboards:
            values = dq.resolve(dashboard["variables"], {})
            shown = 0
            for panel in dashboard["panels"]:
                result = run(panel["query"], values)
                shaped = dq.shape(panel["type"], result)
                has_data = bool(result["rows"]) and shaped.get("value", 1) is not None
                shown += has_data
                if pack.kind == "overview":
                    assert has_data, f"{dashboard['name']} / {panel['name']}: no data from the source packs"
            assert shown, f"{dashboard['name']}: no panel shows data from the samples"
    finally:
        client.command("ALTER TABLE lookup_rows_mt DELETE WHERE tenant_id = %(t)s", {"t": tenant})


def test_the_overview_spans_the_sources(ch):
    """The cross-source dashboards (packages/packs/overview) see sign-ins and API calls from each source pack
    that sends them, through the ocsf.* fields alone."""
    client, table = ch
    tenant = "pack-ci-overview-span"
    rows = []
    for source in (p for p in CATALOGUE if p.kind == "source"):
        report = pack_ci.check_pack(source, now=NOW)
        for events in report.events.values():
            for i, event in enumerate(events):
                rows.append(row(event, NOW - timedelta(minutes=50) + timedelta(seconds=i * 10 % 2400), tenant))
    client.insert(table, rows, column_names=COLUMNS)

    def services(query):
        compiled = lp.compile_pipeline(query, customer_id=tenant, start=NOW - timedelta(hours=1), end=NOW,
                                       table=table)
        return {r["service"] for r in lp.execute(client, compiled)["rows"]}

    sign_ins = services('| where ocsf.class_uid = 3002 | stats count() by service')
    failed = services('| where ocsf.class_uid = 3002 and ocsf.status_id = 2 | stats count() by service')
    api = services('| where ocsf.class_uid = 6003 | stats count() by service')
    api_failed = services('| where ocsf.class_uid = 6003 and ocsf.status_id = 2 | stats count() by service')
    assert len(sign_ins) >= 5 and len(failed) >= 4, (sign_ins, failed)
    assert len(api) >= 5 and len(api_failed) >= 3, (api, api_failed)  # the GitHub and M365 samples have no failures
