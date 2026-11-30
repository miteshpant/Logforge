"""Learned peer groups (enterprise plan 3.3, migration 052).

The assignment runs without ClickHouse; the store reads a tenant's events
(departments, group membership changes) and entity activity from ClickHouse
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

import peer_groups as pg  # noqa: E402

UTC = timezone.utc


def test_names_are_one_user_across_sources():
    assert pg.norm("ACME\\Dana") == pg.norm("dana@acme.example") == pg.norm(" DANA ") == "dana"


def test_activity_clusters_users_by_the_services_they_use():
    services = {f"dev{i}": {"github", "jenkins", "k8s-audit", "vpn"} for i in range(6)}
    services.update({f"fin{i}": {"sap", "m365", "vpn", "expensify"} for i in range(6)})
    services["odd"] = {"vpn", "printer"}
    clusters = pg.cluster(services)
    assert len({clusters[f"dev{i}"][0] for i in range(6)}) == 1 and len({clusters[f"fin{i}"][0] for i in range(6)}) == 1
    assert clusters["dev0"][0] != clusters["fin0"][0] != clusters["odd"][0]
    assert "vpn" not in clusters["dev0"][1]  # everyone has it: it says nothing about a role
    assert set(clusters["fin0"][1]) <= {"sap", "m365", "expensify"}


def test_department_then_smallest_useful_group_then_activity():
    departments = {f"s{i}": "Sales" for i in range(5)} | {"lonely": "Legal"}
    groups = {f"a{i}": {"Domain Users", "Server Admins"} for i in range(6)} | {"lonely": {"Tiny"}}
    groups.update({f"s{i}": {"Domain Users"} for i in range(5)})
    services = {f"d{i}": {"github", "jenkins"} for i in range(5)} | {"lonely": {"vpn"}}
    out = pg.assign(departments, groups, services)
    assert out["s0"] == {"peer_group": "department: Sales", "source": "directory", "members": 5}
    assert out["a0"]["peer_group"] == "group: Server Admins"  # smaller than Domain Users (11)
    assert out["d0"]["source"] == "activity" and out["d0"]["members"] == 5
    assert "lonely" not in out  # Legal and Tiny are too small, and no cluster of 5: compared with everyone


# -- against ClickHouse ----------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    from test_logql_pipeline_live import _client

    client = _client()
    if client is None or not client.query("EXISTS TABLE entity_peer_groups_mt").result_rows[0][0]:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse with migration 052 is required")
        pytest.skip("ClickHouse with migration 052 not reachable")
    return client


COLUMNS = ["ts", "host", "service", "level", "msg", "trace_id", "span_id", "attrs", "status", "src_ip", "user_id",
           "ingested_at", "severity_num", "facility", "parser_version", "customer_id"]


def test_the_store_reads_directory_and_activity_and_baselines_use_it(client):
    import entity_activity as ea
    from entity_baselines import BaselineStore

    tenant = f"peers-{uuid.uuid4().hex[:8]}"
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    rows = []

    def add(at, user, service, host, attrs):
        rows.append([at, host, service, "info", "m", "", "", json.dumps(attrs), 0, "10.0.0.5", user, at, 0, 16, "v1",
                     tenant])

    for i in range(6):  # Finance, from the web proxy's department field
        add(now - timedelta(days=2), f"fin{i}@acme.example", "zscaler", "proxy", {"department": "Finance"})
    for i in range(7):  # Server Admins, from Windows group changes; adm6 was removed again
        add(now - timedelta(days=3), "", "windows", "DC01",
            {"ocsf": {"class_uid": 3006, "user": {"name": f"ACME\\adm{i}"}, "group": {"name": "Server Admins"},
                      "activity_name": "Add User"}})
    add(now - timedelta(days=1), "", "windows", "DC01",
        {"ocsf": {"class_uid": 3006, "user": {"name": "ACME\\adm6"}, "group": {"name": "Server Admins"},
                  "activity_name": "Remove User"}})
    for i in range(15):  # developers: no directory data, the same services
        for service in ("github", "jenkins", "k8s-audit"):
            add(now - timedelta(hours=5), f"dev{i}", service, f"build{i}", {})
    for i in range(6):  # admins touch many hosts today
        for h in range(10 + i):
            add(now - timedelta(hours=2), f"adm{i}", "windows", f"srv-{h}", {})
    client.insert("logs_raw_mt", rows, column_names=COLUMNS)
    store = ea.ActivityStore(client)
    for hour in sorted({ea.floor_hour(r[0]) for r in rows}):
        store.aggregate_hour(hour, tenant_id=tenant)

    groups = pg.PeerGroupStore(client).refresh(tenant, now + timedelta(hours=1))
    assert groups["fin0"]["peer_group"] == "department: Finance" and groups["fin0"]["members"] == 6
    assert groups["adm0"]["peer_group"] == "group: Server Admins" and groups["adm0"]["members"] == 6  # adm6 removed
    assert "adm6" not in groups or groups["adm6"]["source"] == "activity"
    assert groups["dev0"]["source"] == "activity" and "github" in groups["dev0"]["peer_group"]

    class Adapter:
        async def fetch_all(self, sql, params):
            return list(client.query(sql, parameters=params).named_results())

    loaded = asyncio.run(pg.groups_for(Adapter(), tenant, "user"))
    assert loaded["adm3"] == ("group: Server Admins", 6)
    # adm4 touched 14 hosts today: usual among the admins (10-15), so no peer anomaly; compared with everyone it
    # would be (the developers touched one host each).
    found = asyncio.run(BaselineStore(Adapter()).anomalies(tenant, "user", ["adm4"], now=now + timedelta(hours=1),
                                                           source="logs"))
    assert not [a for a in found.get("adm4", []) if a.kind == "peers"]
    no_groups = BaselineStore(Adapter())

    async def nothing(*_):
        return {}

    no_groups._peer_groups = nothing
    alone = asyncio.run(no_groups.anomalies(tenant, "user", ["adm4"], now=now + timedelta(hours=1), source="logs"))
    assert [a.kind for a in alone["adm4"]] == ["peers"]
