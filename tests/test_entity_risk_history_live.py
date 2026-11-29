"""Stored daily risk (enterprise plan 3.3, migration 049).

The replay and row logic run without ClickHouse; the store and the snapshot
run against it (LOGFORGE_TEST_CLICKHOUSE, migrations applied; skipped
otherwise, unless LOGFORGE_REQUIRE_CLICKHOUSE is set).
"""

import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests"))

import entity_risk_history as erh  # noqa: E402
from entity_risk import rank  # noqa: E402

NOW = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
TODAY = NOW.date()


def alert(rule, severity, at, techniques=(), **entities):
    return {"id": f"{rule}-{at.isoformat()}", "rule_id": rule, "title": rule.replace("_", " "),
            "severity": severity, "ts": at.isoformat(), "mitre_techniques": list(techniques),
            "entities": {k: [v] for k, v in entities.items()}}


# Bob: one alert 6 days ago, then a chain 2 days ago. A scanner: noise every day.
ALERTS = [alert("ssh_brute_force_success", "high", NOW - timedelta(days=6), ["T1110"], user="bob")]
ALERTS += [alert("new_local_admin", "critical", NOW - timedelta(days=2, hours=2), ["T1136.001"], user="bob"),
           alert("lsass_dump", "critical", NOW - timedelta(days=2, hours=1), ["T1003.001"], user="bob")]
ALERTS += [alert("port_scan", "low", NOW - timedelta(days=d, hours=3), ["T1046"], src_ip="203.0.113.9")
           for d in range(10)]


def test_replay_scores_each_day_as_it_ended():
    days = [TODAY - timedelta(days=n) for n in range(8, -1, -1)]
    out = erh.replay(ALERTS, days, NOW)
    bob = {d: next((r.score for r in out[d] if r.value == "bob"), 0) for d in days}
    assert bob[TODAY - timedelta(days=8)] == 0 and bob[TODAY - timedelta(days=7)] == 0  # before his first alert
    assert bob[TODAY - timedelta(days=6)] > 0
    assert bob[TODAY - timedelta(days=2)] > bob[TODAY - timedelta(days=3)]  # the chain raised it
    assert bob[TODAY] < bob[TODAY - timedelta(days=2)]  # and it decays after
    # Today's replay is the same ranking as now.
    assert bob[TODAY] == next(r.score for r in rank(ALERTS, NOW) if r.value == "bob")


def test_rows_keep_the_top_entities_and_mark_the_day(monkeypatch):
    monkeypatch.setattr(erh, "KEEP_PER_DAY", 1)
    ranked = rank(ALERTS, NOW)
    rows = erh.rows_for("t", TODAY, ranked, "live", NOW)
    assert [r[2] for r in rows] == [ranked[0].entity_type, "*"] and rows[-1][6] == 1
    assert rows[0][8]  # the top factor's label


# -- against ClickHouse ----------------------------------------------------------

@pytest.fixture()
def store():
    from test_logql_pipeline_live import _client

    client = _client()
    if client is None:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse is required but not reachable")
        pytest.skip("ClickHouse is not reachable")
    if not client.query("EXISTS TABLE entity_risk_daily_mt").result_rows[0][0]:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("migration 049 is not applied")
        pytest.skip("migration 049 not applied")
    return erh.RiskHistoryStore(client)


def test_snapshot_replays_once_then_keeps_the_days_last_run(store):
    tenant = f"rh-{uuid.uuid4().hex[:10]}"
    loads = []

    async def load(days):
        loads.append(days)
        return ALERTS

    first = asyncio.run(erh.snapshot(store, tenant, load, NOW))
    assert first["replayed_days"] == erh.BACKFILL_DAYS and loads == [erh.BACKFILL_DAYS + 15]
    assert first["entities"] == len([r for r in rank(ALERTS, NOW) if r.raw > 0])
    history = store.history(tenant, "user", "bob", today=TODAY)
    assert [h["day"] for h in history][-1] == TODAY.isoformat() and len(history) == erh.BACKFILL_DAYS + 1
    by_day = {h["day"]: h for h in history}
    assert by_day[(TODAY - timedelta(days=7)).isoformat()]["score"] == 0
    peak = by_day[(TODAY - timedelta(days=2)).isoformat()]
    assert peak["score"] > 0 and peak["source"] == "replay" and peak["alerts"] == 3
    assert by_day[TODAY.isoformat()]["source"] == "live"

    # Later the same day: no replay, and today's row is replaced by the new ranking.
    later = ALERTS + [alert("data_exfil", "critical", NOW + timedelta(minutes=30), ["T1048"], user="bob")]

    async def load_later(days):
        loads.append(days)
        return later

    second = asyncio.run(erh.snapshot(store, tenant, load_later, NOW + timedelta(hours=1)))
    assert second["replayed_days"] == 0 and loads[1:] == [15]  # only the scoring window
    today = store.history(tenant, "user", "bob", today=TODAY)[-1]
    assert today["alerts"] == 4 and today["score"] > by_day[TODAY.isoformat()]["score"]

    week = store.scores_on(tenant, TODAY - timedelta(days=7))
    assert week is not None and ("user", "bob") not in week and ("ip", "203.0.113.9") in week
    assert store.scores_on(f"other-{tenant}", TODAY) is None


def test_a_gap_is_replayed(store):
    tenant = f"rh-gap-{uuid.uuid4().hex[:8]}"

    async def load(days):
        return ALERTS

    asyncio.run(erh.snapshot(store, tenant, load, NOW))
    store.client.command("ALTER TABLE entity_risk_daily_mt DELETE WHERE customer_id = {t:String} AND day = {d:Date}",
                         parameters={"t": tenant, "d": TODAY - timedelta(days=3)}, settings={"mutations_sync": 1})
    assert len(store.history(tenant, "user", "bob", today=TODAY)) == erh.BACKFILL_DAYS
    again = asyncio.run(erh.snapshot(store, tenant, load, NOW))
    assert again["replayed_days"] == 1 and len(store.history(tenant, "user", "bob", today=TODAY)) == erh.BACKFILL_DAYS + 1
