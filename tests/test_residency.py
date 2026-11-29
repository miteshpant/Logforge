"""Data residency (apps/api/residency.py, routers/residency_api.py): a tenant pinned elsewhere is redirected."""

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import residency  # noqa: E402


@pytest.fixture(autouse=True)
def eu(monkeypatch):
    monkeypatch.setenv("LOGFORGE_REGION", "eu-west")
    monkeypatch.setenv("LOGFORGE_REGIONS", "eu-west=https://eu.logforge.test, us-east=https://us.logforge.test/")
    residency._cache.clear()


def test_regions_and_validation():
    assert residency.regions() == {"eu-west": "https://eu.logforge.test", "us-east": "https://us.logforge.test"}
    assert residency.validate_region(" US-East ") == "us-east"
    for bad in ("", "x", "eu west", "ap-south"):
        with pytest.raises(residency.ResidencyError):
            residency.validate_region(bad)


def test_refusal():
    pins = {"acme": "us-east", "globex": "eu-west"}
    load = pins.get
    assert residency.refusal("acme", load) == {"region": "us-east", "api_url": "https://us.logforge.test"}
    assert residency.refusal("globex", load) is None
    assert residency.refusal("initech", load) is None  # not pinned
    assert residency.refusal("platform", load) is None


def test_single_region_deployments_need_nothing(monkeypatch):
    monkeypatch.delenv("LOGFORGE_REGION")
    assert residency.refusal("acme", lambda t: "us-east") is None


def test_cache_keeps_the_last_known_pin_when_unreadable():
    assert residency.pinned_region("acme", lambda t: "us-east", now=0) == "us-east"
    assert residency.pinned_region("acme", lambda t: 1 / 0, now=100) == "us-east"
    assert residency.pinned_region("new", lambda t: 1 / 0, now=100) is None


def test_middleware_hook(monkeypatch):
    import authn_authz_middleware as mw

    monkeypatch.setattr(residency.RegionStore, "get", lambda self, t: {"acme": "us-east"}.get(t))
    monkeypatch.setattr("dependencies.get_clickhouse_client", lambda: None)
    assert asyncio.run(mw._residency_refusal("acme"))["api_url"] == "https://us.logforge.test"
    assert asyncio.run(mw._residency_refusal("globex")) is None


def test_pinning_refuses_to_strand_data(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routers.residency_api as module

    class Store:
        pins, data = {}, {"acme"}

        def get(self, t):
            return self.pins.get(t)

        def set(self, t, r, u):
            self.pins[t] = r

        def has_data(self, t):
            return t in self.data

    monkeypatch.setattr(module, "_store", lambda: Store())
    app = FastAPI()
    app.include_router(module.admin_router)
    client = TestClient(app)
    assert client.put("/v1/admin/residency/acme", json={"region": "us-east"}).status_code == 409
    assert client.put("/v1/admin/residency/acme", json={"region": "eu-west"}).json()["region"] == "eu-west"
    assert client.put("/v1/admin/residency/acme", json={"region": "us-east", "force": True}).status_code == 200
    assert client.put("/v1/admin/residency/new", json={"region": "us-east"}).json()["previous"] is None
    assert client.put("/v1/admin/residency/new", json={"region": "mars"}).status_code == 422
