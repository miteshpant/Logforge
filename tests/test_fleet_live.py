"""Collector fleet (enterprise plan 2.1): enroll with a token, heartbeat,
receive the group's configuration, report a bad one, send logs, get revoked.

The API flow runs against the real store in ClickHouse (LOGFORGE_TEST_CLICKHOUSE,
migrations applied; skipped otherwise). The helpers are tested without it.

    LOGFORGE_TEST_CLICKHOUSE=localhost:8124 pytest tests/test_fleet_live.py
"""

import gzip
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))
sys.path.insert(0, os.path.dirname(__file__))

from fleet import store as fleet_store  # noqa: E402
from fleet.store import DEFAULT_CONFIG, FleetStore, config_hash, health  # noqa: E402
from routers import fleet_api  # noqa: E402


# -- without ClickHouse ------------------------------------------------------

def test_health_from_the_last_heartbeat():
    now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    assert health(None, now) == "never_seen"
    assert health(now - timedelta(seconds=40), now) == "online"
    assert health(now - timedelta(minutes=5), now) == "stale"
    assert health(now - timedelta(hours=1), now) == "offline"


def test_log_bodies_arrays_objects_and_ndjson():
    assert fleet_api._events(b'[{"msg": "a"}, {"msg": "b"}]', "application/json") == [{"msg": "a"}, {"msg": "b"}]
    assert fleet_api._events(b'{"logs": [{"msg": "a"}]}', "application/json") == [{"msg": "a"}]
    assert fleet_api._events(b'{"msg": "a"}\n{"msg": "b"}\nplain\n', "application/x-ndjson") == [
        {"msg": "a"}, {"msg": "b"}, {"message": "plain"}]
    assert fleet_api._events(b"", "") == []


def test_configs_must_be_toml_and_the_default_is_valid():
    import tomllib

    parsed = tomllib.loads(DEFAULT_CONFIG)
    sink = parsed["sinks"]["logforge"]
    assert sink["uri"] == "${LOGFORGE_ENDPOINT}/v1/fleet/agent/logs" and sink["auth"]["token"] == "${LOGFORGE_COLLECTOR_KEY}"
    assert fleet_api._check_config(fleet_api.ConfigBody(config=DEFAULT_CONFIG)) == []
    with pytest.raises(Exception) as e:
        fleet_api._check_config(fleet_api.ConfigBody(config="[sources\nbroken"))
    assert e.value.status_code == 422
    warned = fleet_api._check_config(fleet_api.ConfigBody(config='[sources.x]\ntype = "stdin"\n'))
    assert warned and "LOGFORGE_COLLECTOR_KEY" in warned[0]
    with pytest.raises(Exception):
        fleet_api._check_config(fleet_api.ConfigBody(agent="fluentbit", config=DEFAULT_CONFIG))
    assert config_hash("vector", "a") != config_hash("vector", "b")


# -- against ClickHouse ----------------------------------------------------------

@pytest.fixture()
def api(monkeypatch):
    from test_logql_pipeline_live import _client

    client = _client()
    if client is None:
        pytest.skip("ClickHouse is not reachable")
    try:
        client.query("SELECT 1 FROM fleet_collectors_mt LIMIT 1")
    except Exception:
        pytest.skip("fleet tables missing (migration 046 not applied)")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    store = FleetStore(client)
    monkeypatch.setattr(fleet_api, "_store_instance", store)
    published = []

    async def publish(tenant, events):
        published.append((tenant, events))
        return True

    import connectors.runner

    monkeypatch.setattr(connectors.runner, "publish_events", publish)
    app = FastAPI()
    app.include_router(fleet_api.router)
    tenant = f"t-{uuid.uuid4().hex[:10]}"
    return TestClient(app), {"X-Customer-ID": tenant}, tenant, published, store


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_enroll_heartbeat_config_logs_and_revoke(api):
    http, admin, tenant, published, store = api

    token = http.post("/v1/fleet/enrollment-tokens", json={"name": "web hosts", "group": "web"}, headers=admin).json()
    assert token["token"].startswith("lfenroll_") and token["group"] == "web"
    assert [t["name"] for t in http.get("/v1/fleet/enrollment-tokens", headers=admin).json()["tokens"]] == ["web hosts"]
    assert "token" not in http.get("/v1/fleet/enrollment-tokens", headers=admin).json()["tokens"][0]

    assert http.post("/v1/fleet/agent/enroll", json={"hostname": "x"}, headers=bearer("lfenroll_nope")).status_code == 401
    enrolled = http.post("/v1/fleet/agent/enroll", headers=bearer(token["token"]),
                         json={"hostname": "web-01", "os": "linux", "arch": "x86_64", "labels": {"dc": "fra"}}).json()
    key = enrolled["collector_key"]
    assert key.startswith("lfcol_") and enrolled["group"] == "web" and enrolled["heartbeat_seconds"] == 30

    listed = http.get("/v1/fleet/collectors", headers=admin).json()
    assert [c["health"] for c in listed["collectors"]] == ["never_seen"] and listed["summary"] == {"never_seen": 1}

    # First heartbeat: no config yet, so it gets the built-in default.
    beat = http.post("/v1/fleet/agent/heartbeat", headers=bearer(key),
                     json={"agent_version": "vector 0.43.1", "supervisor_version": "1.0.0", "config_hash": ""}).json()
    assert beat["config"] == DEFAULT_CONFIG and beat["config_hash"] == config_hash("vector", DEFAULT_CONFIG)
    # Running it: nothing more is sent.
    beat2 = http.post("/v1/fleet/agent/heartbeat", headers=bearer(key),
                      json={"agent_version": "vector 0.43.1", "config_hash": beat["config_hash"]}).json()
    assert "config" not in beat2
    c = http.get("/v1/fleet/collectors", headers=admin).json()["collectors"][0]
    assert (c["health"], c["agent_version"], c["config"]["state"], c["labels"]) == (
        "online", "vector 0.43.1", "current", {"dc": "fra"})

    # A new config for the group is pushed at the next heartbeat.
    custom = DEFAULT_CONFIG.replace('read_from = "end"', 'read_from = "beginning"')
    put = http.put("/v1/fleet/configs/web", json={"config": custom}, headers=admin).json()
    assert put["revision"] == 1 and put["warnings"] == []
    assert http.get("/v1/fleet/collectors", headers=admin).json()["collectors"][0]["config"]["state"] == "pending"
    beat3 = http.post("/v1/fleet/agent/heartbeat", headers=bearer(key),
                      json={"config_hash": beat["config_hash"]}).json()
    assert beat3["config"] == custom and beat3["config_hash"] == put["config_hash"]
    # The agent rejected it: the supervisor keeps the old one and says so.
    http.post("/v1/fleet/agent/heartbeat", headers=bearer(key),
              json={"config_hash": beat["config_hash"], "status": "config_error", "error": "unknown field `fooo`"})
    c = http.get("/v1/fleet/collectors", headers=admin).json()["collectors"][0]
    assert c["config"]["state"] == "failed" and c["error"] == "unknown field `fooo`"
    assert http.put("/v1/fleet/configs/web", json={"config": "[x"}, headers=admin).status_code == 422

    # Logs: array, NDJSON and gzip; tagged with the collector, queued for the collector's tenant.
    r = http.post("/v1/fleet/agent/logs", headers=bearer(key),
                  json=[{"msg": "Failed password for root", "service": "auth", "host": "web-01",
                         "ts": "2026-11-29T03:00:00Z", "file": "/var/log/auth.log"}])
    assert r.status_code == 202 and r.json() == {"accepted": 1}
    body = gzip.compress(b'{"message": "one"}\n{"message": "two", "level": "WARNING"}\n')
    r = http.post("/v1/fleet/agent/logs", content=body,
                  headers={**bearer(key), "Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"})
    assert r.json() == {"accepted": 2}
    (t1, first), (t2, second) = published
    assert t1 == t2 == tenant
    assert first[0]["service"] == "auth" and first[0]["attrs"] == {"file": "/var/log/auth.log",
                                                                    "collector_id": enrolled["collector_id"]}
    assert [e["msg"] for e in second] == ["one", "two"] and second[1]["level"] == "warn"
    assert second[0]["service"] == "collector"

    # Another tenant's admin can't see or touch it.
    other = {"X-Customer-ID": f"t-{uuid.uuid4().hex[:10]}"}
    assert http.get("/v1/fleet/collectors", headers=other).json()["collectors"] == []
    assert http.delete(f"/v1/fleet/collectors/{enrolled['collector_id']}", headers=other).status_code == 404

    # Moving it to another group: that group's config (the default) comes next.
    assert http.patch(f"/v1/fleet/collectors/{enrolled['collector_id']}", json={"group": "db"},
                      headers=admin).json()["group"] == "db"
    beat4 = http.post("/v1/fleet/agent/heartbeat", headers=bearer(key), json={"config_hash": put["config_hash"]}).json()
    assert beat4["group"] == "db" and beat4["config"] == DEFAULT_CONFIG

    # Revoked: the key stops working at once on this replica.
    assert http.delete(f"/v1/fleet/collectors/{enrolled['collector_id']}", headers=admin).json()["revoked"]
    assert http.post("/v1/fleet/agent/heartbeat", headers=bearer(key), json={}).status_code == 401
    assert http.post("/v1/fleet/agent/logs", headers=bearer(key), json=[{"msg": "x"}]).status_code == 401
    assert http.get("/v1/fleet/collectors", headers=admin).json()["collectors"] == []


def test_revoked_and_expired_tokens_and_other_replicas(api, monkeypatch):
    http, admin, tenant, published, store = api
    token = http.post("/v1/fleet/enrollment-tokens", json={"name": "t", "expires_in_days": 1}, headers=admin).json()
    ok = http.post("/v1/fleet/agent/enroll", headers=bearer(token["token"]), json={"hostname": "a"})
    assert ok.status_code == 201 and ok.json()["group"] == "default"
    assert http.delete(f"/v1/fleet/enrollment-tokens/{token['id']}", headers=admin).status_code == 200
    assert http.post("/v1/fleet/agent/enroll", headers=bearer(token["token"]), json={"hostname": "b"}).status_code == 401
    # Collectors already enrolled keep working when their token is revoked.
    key = ok.json()["collector_key"]
    assert http.post("/v1/fleet/agent/heartbeat", headers=bearer(key), json={}).status_code == 200

    # An expired token is refused.
    expired = store.create_token(tenant, "old", "default", 1, "")
    store._insert_token(tenant, expired["id"], "old", fleet_store.digest(expired["token"]), "default",
                        datetime.now(timezone.utc) - timedelta(seconds=1), 0, "")
    assert http.post("/v1/fleet/agent/enroll", headers=bearer(expired["token"]), json={"hostname": "c"}).status_code == 401

    # Another replica (its own cache) sees the revocation after the cache time.
    replica = FleetStore(store.client)
    assert replica.resolve_key(key) is not None
    store.update_collector(tenant, ok.json()["collector_id"], revoked=True)
    assert replica.resolve_key(key) is not None  # cached
    monkeypatch.setattr(fleet_store, "KEY_CACHE_SECONDS", 0)
    replica._key_cache.clear()
    assert replica.resolve_key(key) is None
