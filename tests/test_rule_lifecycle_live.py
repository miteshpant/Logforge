"""Detection lifecycle (enterprise plan 3.2): draft -> testing -> staged ->
enabled, gated by fixtures and a backtest; staged rules counted, not raised;
owner, review date and every change kept.

The gates and the engine hook run without ClickHouse (an in-memory store);
the API flow runs against the real tables (LOGFORGE_TEST_CLICKHOUSE,
migration 048; skipped otherwise)."""

import asyncio
import os
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests"))

import rule_lifecycle as rl  # noqa: E402

GOOD = next(d for d in yaml.safe_load_all((ROOT / "packages/packs/entra/rules/entra.yml").read_text())
            if d and d["id"] == "entra-admin-role-granted")
BAD = {**GOOD, "fixtures": {"true_positive": {"service": "entra_id", "event_type": "Nothing like it"},
                            "true_negative": GOOD["fixtures"]["true_negative"]}}


class MemoryStore(rl.LifecycleStore):
    """The store's interface over lists (the SQL is tested live below)."""

    def __init__(self):
        self.rows, self.staged = [], {}

    def history(self, tenant_id, rule_id):
        return [r for r in self.rows if r["customer_id"] == tenant_id and r["rule_id"] == rule_id]

    def all_current(self, tenant_id):
        out = {}
        for r in self.rows:
            if r["customer_id"] == tenant_id:
                out[r["rule_id"]] = r
        return out

    def record(self, tenant_id, rule_id, stage, action, user, owner="", review_by=None, note="", evidence=None):
        self.rows.append({"customer_id": tenant_id, "rule_id": rule_id, "stage": stage, "action": action,
                          "owner": owner, "review_by": review_by.isoformat() if review_by else None, "note": note,
                          "evidence": evidence or {}, "changed_by": user,
                          "changed_at": datetime.now(timezone.utc).isoformat()})
        rl._cache.pop(tenant_id, None)

    def add_staged(self, counts):
        for key, (n, _) in counts.items():
            self.staged[key] = self.staged.get(key, 0) + n


@pytest.fixture()
def mem():
    store = MemoryStore()
    rl.set_store_factory(lambda: store)
    rl._pending.clear()
    yield store
    rl.set_store_factory(None)


def test_gates_and_allowed_moves(mem):
    t, r = "t1", GOOD["id"]
    with pytest.raises(rl.LifecycleError, match="enabled to testing"):  # a legacy rule is enabled
        rl.transition(mem, t, r, "testing", "u", rule_document=lambda: GOOD, owner="dana")
    with pytest.raises(rl.LifecycleError, match="backtest the rule first"):
        rl.transition(mem, t, r, "staged", "u", owner="dana")
    mem.record(t, r, "draft", "transition", "u")  # a new rule starts as a draft
    with pytest.raises(rl.LifecycleError, match="needs an owner"):
        rl.transition(mem, t, r, "testing", "u", rule_document=lambda: GOOD)
    with pytest.raises(rl.LifecycleError, match="fixtures failed"):
        rl.transition(mem, t, r, "testing", "u", rule_document=lambda: BAD, owner="dana")
    out = rl.transition(mem, t, r, "testing", "u", rule_document=lambda: GOOD, owner="dana",
                        review_by=date(2027, 3, 1))
    assert out["evidence"] == {"fixtures": "passed"} and out["from"] == "draft"
    with pytest.raises(rl.LifecycleError, match="testing to enabled"):
        rl.transition(mem, t, r, "enabled", "u")
    with pytest.raises(rl.LifecycleError, match="backtest the rule first"):
        rl.transition(mem, t, r, "staged", "u")
    rl.record_backtest(mem, t, r, "u", {"alerts_total": 3, "alerts": [{"sample": 1}], "events_scanned": 12000})
    out = rl.transition(mem, t, r, "staged", "u")
    assert out["evidence"]["backtest"] == {"alerts_total": 3, "events_scanned": 12000} and out["owner"] == "dana"  # the owner is kept
    rl.transition(mem, t, r, "enabled", "u", note="quiet for a week")
    assert [h["stage"] for h in mem.history(t, r)] == ["draft", "testing", "testing", "staged", "enabled"]
    assert mem.history(t, r)[-1]["review_by"] == "2027-03-01"  # carried along
    with pytest.raises(rl.LifecycleError, match="already enabled"):
        rl.transition(mem, t, r, "enabled", "u")
    with pytest.raises(rl.LifecycleError, match="stage must be"):
        rl.transition(mem, t, r, "live", "u")


def test_a_backtest_older_than_a_week_does_not_count(mem):
    t, r = "t1", "rule-x"
    mem.record(t, r, "testing", "transition", "u", owner="dana")
    mem.record(t, r, "testing", "backtest", "u", owner="dana", evidence={"alerts": 1})
    mem.rows[-1]["changed_at"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    with pytest.raises(rl.LifecycleError, match="last 7 days"):
        rl.transition(mem, t, r, "staged", "u")


def test_the_engine_counts_staged_matches_and_drops_drafts(mem):
    from sigma_engine import SigmaMatch, SigmaRuleEngine

    published = []

    class Publisher:
        async def publish_security_detection_triggered(self, customer_id, detection_data):
            published.append(detection_data["rule_id"])

    engine = SigmaRuleEngine.__new__(SigmaRuleEngine)
    engine._get_security_publisher = lambda: Publisher()
    mem.record("t1", "staged-rule", "staged", "transition", "u", owner="dana")
    mem.record("t1", "draft-rule", "draft", "transition", "u")

    def match(rule_id):
        return SigmaMatch(rule_id=rule_id, rule_title=rule_id, customer_id="t1", severity="high",
                          attack_techniques=[], kill_chain_phases=[], log_entry={"msg": "x"}, matched_fields={},
                          timestamp=datetime.now(timezone.utc))

    async def go():
        for rule_id in ["staged-rule", "staged-rule", "draft-rule", "legacy-rule"]:
            await engine._publish_detection_event(match(rule_id))

    asyncio.run(go())
    assert published == ["legacy-rule"]  # no lifecycle: it alerts, as before
    rl.flush()
    assert mem.staged == {("t1", "staged-rule"): 2}
    assert rl.decision("other-tenant", "staged-rule") == "publish"


def test_staged_counts_are_written_without_a_later_match(mem, monkeypatch):
    """A single burst of matches, then quiet: the counts still reach the store."""
    import time as _time

    monkeypatch.setattr(rl, "FLUSH_SECONDS", 0.2)
    rl._last_flush[0] = _time.monotonic()
    mem.record("t1", "r", "staged", "transition", "u", owner="dana")
    for _ in range(3):
        rl.count_staged("t1", "r")
    assert mem.staged == {}
    for _ in range(50):
        if mem.staged:
            break
        _time.sleep(0.05)
    assert mem.staged == {("t1", "r"): 3}


def test_without_a_lifecycle_store_rules_alert(monkeypatch):
    rl.set_store_factory(lambda: None)
    try:
        assert rl.decision("t1", "anything") == "publish"
    finally:
        rl.set_store_factory(None)


# -- the API against ClickHouse --------------------------------------------------

@pytest.fixture()
def api(monkeypatch):
    from test_logql_pipeline_live import _client

    client = _client()
    if client is None:
        pytest.skip("ClickHouse is not reachable")
    if not client.query("EXISTS TABLE rule_lifecycle_mt").result_rows[0][0]:
        pytest.skip("migration 048 not applied")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routers.security_api as sec
    from authn_authz_middleware import get_current_user

    store = rl.LifecycleStore(client)
    monkeypatch.setattr(sec, "_lifecycle_store", lambda: store)
    rl.set_store_factory(lambda: store)

    async def rules(customer_id):
        return [{"id": GOOD["id"], "rule_content": yaml.safe_dump(GOOD)}]

    async def backtest(db, rules, rule_id, customer_id, start, end, **kw):
        # run_backtest's shape: `alerts` is a sample list, alerts_total the count.
        return {"rule_id": rule_id, "alerts_total": 2, "alerts": [{"ts": "x"}, {"ts": "y"}], "events_scanned": 5000}

    monkeypatch.setattr(sec, "_backtest_rules", rules)
    monkeypatch.setattr(sec, "run_backtest", backtest)
    monkeypatch.setattr(sec, "_backtest_db", lambda: None)

    async def no_tuning(customer_id):
        return None

    monkeypatch.setattr(sec, "_backtest_tuning", no_tuning)
    app = FastAPI()
    app.include_router(sec.router)
    app.dependency_overrides[get_current_user] = lambda: type("U", (), {"id": "u-dana", "email": "d@x"})()
    tenant = f"rl-{uuid.uuid4().hex[:10]}"
    yield TestClient(app), {"X-Customer-ID": tenant}, tenant, store
    rl.set_store_factory(None)


def test_the_lifecycle_through_the_api(api):
    http, h, tenant, store = api
    rid = GOOD["id"]
    assert http.get(f"/v1/security/rules/{rid}/lifecycle", headers=h).json()["stage"] == "enabled"
    # Back to draft: an enabled rule goes to staged or disabled first.
    assert http.post(f"/v1/security/rules/{rid}/lifecycle", json={"stage": "disabled"}, headers=h).status_code == 200
    assert http.post(f"/v1/security/rules/{rid}/lifecycle", json={"stage": "draft"}, headers=h).status_code == 200
    r = http.post(f"/v1/security/rules/{rid}/lifecycle", json={"stage": "testing"}, headers=h)
    assert r.status_code == 422 and "owner" in r.json()["detail"]
    r = http.post(f"/v1/security/rules/{rid}/lifecycle",
                  json={"stage": "testing", "owner": "dana", "review_by": "2026-11-01"}, headers=h)
    assert r.status_code == 200 and r.json()["evidence"] == {"fixtures": "passed"}
    r = http.post(f"/v1/security/rules/{rid}/lifecycle", json={"stage": "staged"}, headers=h)
    assert r.status_code == 422 and "backtest" in r.json()["detail"]
    assert http.post(f"/v1/security/rules/{rid}/backtest", json={}, headers=h).json()["alerts_total"] == 2
    r = http.post(f"/v1/security/rules/{rid}/lifecycle", json={"stage": "staged", "note": "watch a week"}, headers=h)
    assert r.status_code == 200 and r.json()["evidence"]["backtest"]["alerts_total"] == 2
    assert "alerts" not in r.json()["evidence"]["backtest"]  # not the sample list

    # Staged: matches are counted per day, not raised.
    for _ in range(3):
        rl.count_staged(tenant, rid)
    rl.flush()
    listing = http.get("/v1/security/rules/lifecycle", headers=h).json()
    mine = {r["rule_id"]: r for r in listing["rules"]}[rid]
    assert mine["stage"] == "staged" and mine["owner"] == "dana" and mine["staged_matches"]["matches"] == 3
    assert listing["reviews_due"] == [rid] and listing["counts"]["staged"] == 1  # review date has passed

    assert http.put(f"/v1/security/rules/{rid}/lifecycle/owner", json={"owner": "sam", "review_by": "2027-06-01"},
                    headers=h).json()["owner"] == "sam"
    assert http.post(f"/v1/security/rules/{rid}/lifecycle", json={"stage": "enabled"}, headers=h).status_code == 200
    detail = http.get(f"/v1/security/rules/{rid}/lifecycle", headers=h).json()
    assert (detail["stage"], detail["owner"], detail["review_by"]) == ("enabled", "sam", "2027-06-01")
    assert [(e["action"], e["stage"]) for e in detail["history"]] == [
        ("transition", "disabled"), ("transition", "draft"), ("transition", "testing"), ("backtest", "testing"),
        ("transition", "staged"), ("owner", "staged"), ("transition", "enabled")]
    assert all(e["changed_by"] == "u-dana" for e in detail["history"])
    assert detail["staged_matches"]["matches"] == 3
    # Another tenant's lifecycle is separate.
    other = {"X-Customer-ID": f"other-{tenant}"}
    assert http.get(f"/v1/security/rules/{rid}/lifecycle", headers=other).json()["history"] == []
