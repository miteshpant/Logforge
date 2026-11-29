"""
Session policies and elevation history against ClickHouse (migration 056). Skipped without
LOGFORGE_TEST_CLICKHOUSE, unless LOGFORGE_REQUIRE_CLICKHOUSE is set.
"""

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from test_logql_pipeline_live import _client


@pytest.fixture(scope="module")
def client():
    client = _client()
    if client is None or not client.query("EXISTS TABLE access_elevations_mt").result_rows[0][0]:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse with migration 056 is required")
        pytest.skip("ClickHouse with migration 056 not reachable")
    return client


def test_policy_round_trip(client):
    from access.policy import DEFAULT_POLICY, PolicyStore

    tenant = f"policy-live-{uuid.uuid4().hex[:8]}"
    store = PolicyStore(client)
    assert store.get(tenant) == DEFAULT_POLICY
    store.save(tenant, {"idle_minutes": 20, "allowed_networks": ["10.0.0.0/8"]}, "admin")
    store.save(tenant, {"idle_minutes": 30}, "admin")
    got = store.get(tenant)
    assert got["idle_minutes"] == 30 and got["allowed_networks"] == []


def test_elevation_history(client):
    from access.elevation import Elevation, ElevationStore

    tenant, store = f"jit-live-{uuid.uuid4().hex[:8]}", ElevationStore(client)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    e = Elevation(tenant, uuid.uuid4().hex, "u1", "dana@acme.test", "tenant_admin", "rotate certs", 30, "pending", now)
    store.append(e)
    e.status, e.decided_by, e.decided_at, e.expires_at = "active", "admin1", now, now + timedelta(minutes=30)
    store.append(e)
    got = store.get(tenant, e.id)
    assert got.status == "active" and got.decided_by == "admin1"
    assert [h["status"] for h in got.history] == ["pending", "active"]
    assert got.expires_at.replace(tzinfo=timezone.utc) == now + timedelta(minutes=30)
    assert [x.id for x in store.list(tenant, "u1")] == [e.id] and store.list(tenant, "someone-else") == []
    assert store.get("another-tenant", e.id) is None


def test_refresh_rows_keep_the_sign_in(client):
    cols = {r[0] for r in client.query("DESCRIBE TABLE user_sessions_mt").result_rows}
    assert {"auth_time", "amr"} <= cols
