"""Customer-managed keys against ClickHouse (migration 059): the key record round-trips, credentials sealed."""

import os
import uuid

import httpx
import pytest
from test_cmk import VAULT, FakeVault
from test_logql_pipeline_live import _client


@pytest.fixture(scope="module")
def client():
    client = _client()
    if client is None or not client.query("EXISTS TABLE tenant_keys_mt").result_rows[0][0]:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse with migration 059 is required")
        pytest.skip("ClickHouse with migration 059 not reachable")
    return client


def test_key_record_round_trip(client):
    import cmk

    tenant, vault = f"cmk-live-{uuid.uuid4().hex[:8]}", FakeVault()
    ring = cmk.KeyRing(cmk.KeyStore(client), http_factory=lambda: httpx.Client(transport=httpx.MockTransport(vault)))
    ring.configure(tenant, "vault_transit", VAULT, {"token": "s.good"}, "admin1")
    raw = client.query("SELECT sealed_secrets, wrapped_dek FROM tenant_keys_mt WHERE customer_id = {t:String}",
                       parameters={"t": tenant}).result_rows[0]
    assert "s.good" not in raw[0] and raw[1].startswith("vault:v1:")
    cmk._cache.clear()
    sealed = ring.seal(tenant, {"api_token": "t0p"}, ring.store.platform)
    assert ring.open(tenant, sealed, ring.store.platform) == {"api_token": "t0p"}
    ring.disable(tenant, "admin1")
    assert ring.store.get(tenant).status == "disabled"
