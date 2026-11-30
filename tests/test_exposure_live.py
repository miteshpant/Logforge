"""
Exposure context against ClickHouse (migration 064; apps/api/exposure/store.py, routers/exposure_api.py):
imports of each kind land per tenant, lookups by host name, address and resource id find them, a
re-import replaces rather than duplicates, the entity route adds up the risk points, attack paths
come from the stored IAM snapshot, and another tenant sees none of it. The data is synthetic.
Skipped without LOGFORGE_TEST_CLICKHOUSE, unless LOGFORGE_REQUIRE_CLICKHOUSE is set.
"""

import asyncio
import json
import os
import uuid

import pytest
from test_exposure import AWS_CONFIG, AZURE_IAM, GCP_IAM, IAM, TENABLE, TRIVY
from test_logql_pipeline_live import _client


@pytest.fixture(scope="module")
def client():
    c = _client()
    if c is None or not c.query("EXISTS TABLE assets_mt").result_rows[0][0]:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse with migration 064 is required")
        pytest.skip("ClickHouse with migration 064 not reachable")
    return c


class _Request:
    def __init__(self, body: bytes):
        self._body = body

    async def body(self):
        return self._body


def test_exposure_store_and_routes(client, monkeypatch):
    from fastapi import HTTPException
    from routers import exposure_api as api

    from exposure.store import ExposureStore

    monkeypatch.setattr(api, "_store", lambda: ExposureStore(client))
    tenant, other = f"exp-{uuid.uuid4().hex[:8]}", f"exp-other-{uuid.uuid4().hex[:8]}"
    run = asyncio.run
    try:
        out = run(api.import_assets(_Request(json.dumps(AWS_CONFIG).encode()), source="aws_config", cluster="",
                                    customer_id=tenant))
        assert out["imported"] == 3 and out["internet_exposed"] == 2
        run(api.import_assets(_Request(json.dumps(AWS_CONFIG).encode()), source="aws_config", cluster="",
                              customer_id=tenant))  # re-import: replaced, not doubled
        out = run(api.import_findings(_Request(json.dumps(TENABLE).encode()), source="tenable", customer_id=tenant))
        assert out["imported"] == 1 and out["by_severity"]["high"] == 1
        run(api.import_findings(_Request(json.dumps(TRIVY).encode()), source="trivy", customer_id=tenant))
        out = run(api.import_iam(_Request(json.dumps(IAM).encode()), account="111122223333", provider="aws",
                                 customer_id=tenant))
        assert (out["users"], out["roles"], out["provider"]) == (3, 2, "aws")

        out = run(api.import_iam(_Request(json.dumps(AZURE_IAM).encode()), account="s1", provider="azure",
                                 customer_id=tenant))
        assert out["provider"] == "azure" and out["kinds"]["managed_identity"] == 1
        run(api.import_iam(_Request(json.dumps(GCP_IAM).encode()), account="acme-prod", provider="gcp",
                           customer_id=tenant))
        with pytest.raises(HTTPException):
            run(api.import_iam(_Request(b'{"roleAssignments": 5}'), account="s2", provider="azure", customer_id=tenant))
        azure = run(api.attack_paths(principal="dana@acme.example", customer_id=tenant))
        assert azure["principal"] == "u-dana" and azure["paths"][0]["capability"] == "admin"
        gcp = run(api.attack_paths(principal="fay@acme.example", customer_id=tenant))
        assert gcp["paths"][0]["via"] == ["serviceAccount:deployer@acme-prod.iam.gserviceaccount.com"]

        assets = run(api.list_assets(q=None, customer_id=tenant))["assets"]
        assert len(assets) == 3 and assets[0]["internet_exposed"]
        assert [a["name"] for a in run(api.list_assets(q="WEB-01", customer_id=tenant))["assets"]] == ["web-01"]
        assert [a["name"] for a in run(api.list_assets(q="10.0.1.15", customer_id=tenant))["assets"]] == ["web-01"]
        found = run(api.list_findings(handle="web-01", status="open", customer_id=tenant))["findings"]
        assert [f["title"] for f in found] == ["Apache Log4j RCE"] and found[0]["exploit_available"] is True
        assert len(run(api.list_findings(handle=None, status="open", customer_id=tenant))["findings"]) == 3

        host = run(api.entity_exposure(type="host", value="WEB-01", customer_id=tenant))
        assert {e["kind"] for e in host["exposures"]} == {"internet", "criticality", "vulnerability"}
        assert host["risk_points"] == 37.0
        key = run(api.entity_exposure(type="access_key", value="AKIAIOSFODNN7EXAMPLE", customer_id=tenant))
        assert any(e["kind"] == "attack_path" and e["severity"] == "critical" for e in key["exposures"])
        paths = run(api.attack_paths(principal="ci-deploy", customer_id=tenant))
        assert paths["paths"][0]["capability"] == "admin" and len(paths["paths"][0]["via"]) == 2

        # the risk ranking reads the same tables (entity_risk_service._exposures)
        from datetime import datetime, timezone

        import dependencies
        import entity_risk_service as ers
        from entity_risk import rank

        monkeypatch.setattr(dependencies, "get_clickhouse_client", lambda: client)
        now = datetime.now(timezone.utc)
        alerts = [{"id": f"a{i}", "rule_id": "r1", "title": "t", "severity": "medium", "ts": now.isoformat(),
                   "entities": {"hostname": [h], "user": [u]}}
                  for i, (h, u) in enumerate([("WEB-01", "ci-deploy"), ("web-02", "nobody")])]
        found = ers._exposures(tenant, rank(alerts, now))
        assert set(found) == {("host", "WEB-01"), ("user", "ci-deploy")}
        assert ers._exposures(other, rank(alerts, now)) == {}

        # another tenant: nothing
        assert run(api.list_assets(q=None, customer_id=other))["assets"] == []
        assert run(api.entity_exposure(type="host", value="web-01", customer_id=other))["risk_points"] == 0
        with pytest.raises(HTTPException) as e:
            run(api.attack_paths(principal="ci-deploy", customer_id=other))
        assert e.value.status_code == 404
        with pytest.raises(HTTPException) as e:
            run(api.import_findings(_Request(b"not json"), source="wiz", customer_id=tenant))
        assert e.value.status_code == 422
    finally:
        for table in ("assets_mt", "exposure_findings_mt", "iam_snapshots_mt"):
            client.command(f"ALTER TABLE {table} DELETE WHERE customer_id = {{t:String}} SETTINGS mutations_sync = 2",
                           parameters={"t": tenant})
