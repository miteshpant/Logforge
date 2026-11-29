"""
Pull connectors against the real stack (enterprise plan 2.1): the store in
ClickHouse (secrets sealed, never returned; checkpoint and health), and a run
whose events go through the running API's ingest path and come back from a
query. The source (Okta) is faked in process.

    LOGFORGE_TEST_CLICKHOUSE=localhost:8124 LOGFORGE_API_URL=http://localhost:7080 \
      pytest tests/test_pull_connectors_live.py
"""

import asyncio
import json
import os
import sys
import time
import urllib.request
import uuid
from datetime import datetime, timezone

import httpx
import pytest

sys.path[:0] = [os.path.join(os.path.dirname(__file__), "..", "apps", "api"), os.path.dirname(__file__)]

from test_logql_pipeline_live import _client  # noqa: E402

API = os.getenv("LOGFORGE_API_URL", "http://localhost:7080")
TENANT = f"connector-test-{uuid.uuid4().hex[:8]}"


@pytest.fixture(scope="module")
def store():
    client = _client()
    if client is None:
        pytest.skip("ClickHouse is not reachable")
    try:
        client.query("SELECT 1 FROM pull_connectors_mt LIMIT 1")
    except Exception:
        pytest.skip("migration 045 not applied")
    from connectors.store import ConnectorStore
    from integrations.secrets import SecretBox

    from integrations.secrets import new_key

    yield ConnectorStore(client, SecretBox(new_key()))
    for table in ("pull_connectors_mt", "pull_connector_state_mt"):
        client.command(f"ALTER TABLE {table} DELETE WHERE customer_id = {{t:String}}", parameters={"t": TENANT})


def test_secrets_are_sealed_and_never_returned(store):
    saved = store.save(TENANT, {"name": "Okta", "kind": "okta", "config": {"domain": "acme.okta.com"},
                                "interval_seconds": 120}, {"api_token": "s3cret-token"}, "u1")
    raw = store.client.query("SELECT secrets FROM pull_connectors_mt WHERE customer_id = {t:String}",
                             parameters={"t": TENANT}).result_rows[0][0]
    assert "s3cret" not in raw
    public = store.get(TENANT, saved["id"])
    assert public["secrets_set"] == ["api_token"] and "secrets" not in public and "s3cret" not in json.dumps(public)
    assert store.get(TENANT, saved["id"], with_secrets=True)["secrets"] == {"api_token": "s3cret-token"}
    store.save(TENANT, {"id": saved["id"], "name": "Okta prod", "kind": "okta", "config": {"domain": "acme.okta.com"}},
               {}, "u1")  # no secrets given: kept
    assert store.get(TENANT, saved["id"], with_secrets=True)["secrets"] == {"api_token": "s3cret-token"}


def _login():
    req = urllib.request.Request(f"{API}/v1/auth/login", method="POST", headers={"Content-Type": "application/json"},
                                 data=json.dumps({"email": "dana@acme.example", "password": "Acme-Demo-Pass-123!"}).encode())
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())["access_token"]
    except Exception:
        return None


def test_a_run_lands_searchable_events_and_records_health(store):
    token = _login()
    if not token:
        pytest.skip("the API (and its demo tenant) isn't running")
    tenant = "d1aad1f4-7def-4dbd-8d89-56b19d01ec98"
    marker = f"okta-live-{uuid.uuid4().hex[:8]}"

    def okta(request):
        events = [{"uuid": f"{marker}-{i}", "published": datetime.now(timezone.utc).isoformat(),
                   "eventType": "user.session.start", "severity": "INFO", "displayMessage": f"{marker} login {i}",
                   "actor": {"alternateId": f"u{i}@acme.example"}, "client": {"ipAddress": "198.51.100.9"},
                   "outcome": {"result": "SUCCESS"}} for i in range(7)]
        return httpx.Response(200, json=events, headers={"Link": '<https://acme.okta.com/api/v1/logs?after=z>; rel="next"'})

    async def publish(tenant_id, events):  # the real ingest path, through the running API
        async with httpx.AsyncClient() as http:
            r = await http.post(f"{API}/v1/ingest/logs/batch", json={"logs": events},
                                headers={"Authorization": f"Bearer {token}", "X-Customer-ID": tenant_id})
            return r.status_code in (200, 202)

    from connectors.runner import ConnectorRunner

    row = {"tenant_id": tenant, "id": f"live-{marker}", "kind": "okta", "interval_seconds": 300, "enabled": True,
           "config": {"domain": "acme.okta.com"}, "secrets": {"api_token": "t"}}
    tenant_store = type(store)(store.client, store.box)
    out = asyncio.run(ConnectorRunner(tenant_store, publish, httpx.AsyncClient(transport=httpx.MockTransport(okta)))
                      .run(row, None, datetime.now(timezone.utc)))
    try:
        assert out["events"] == 7 and out["error"] is None
        state = tenant_store.states(tenant)[row["id"]]
        assert state["checkpoint"] == {"next": "https://acme.okta.com/api/v1/logs?after=z"} and state["events_total"] == 7
        deadline = time.time() + 120
        while time.time() < deadline:
            r = httpx.post(f"{API}/v1/query/logql", json={"query": f'"{marker}" | where service = "okta" | stats count() as n',
                                                          "since": "1h"},
                           headers={"Authorization": f"Bearer {token}", "X-Customer-ID": tenant}, timeout=30)
            if r.status_code == 200 and (r.json().get("logs") or [{}])[0].get("n") == 7:
                break
            time.sleep(2)
        else:
            pytest.fail(f"the 7 Okta events weren't searchable: {r.status_code} {r.text[:200]}")
    finally:
        store.client.command("ALTER TABLE pull_connector_state_mt DELETE WHERE id = {i:String}",
                             parameters={"i": row["id"]})
