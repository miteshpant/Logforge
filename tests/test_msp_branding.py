"""White-labelling and usage exports (apps/api/msp/branding.py, routers/msp_api.py)."""

import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))
sys.path.insert(0, os.path.dirname(__file__))

from msp import branding as b  # noqa: E402

GUARDIAN = {"product_name": "Guardian SOC", "logo_url": "https://cdn.guardian.example/logo.svg",
            "primary_color": "#0f766e", "domains": ["soc.guardian.example"], "email_from_name": "Guardian SOC",
            "email_from_address": "noreply@guardian.example"}


def test_validation():
    ok = b.validate(GUARDIAN)
    assert ok.product_name == "Guardian SOC" and ok.domains == ["soc.guardian.example"]
    for bad in ({"product_name": ""}, {"product_name": "<script>"}, {"logo_url": "http://x/logo.png"},
                {"logo_url": "javascript:alert(1)"}, {"primary_color": "teal"}, {"domains": ["not a host"]},
                {"email_from_address": "nope"}, {"email_from_name": "a\r\nBcc: x@y.z"}, {"support_url": "ftp://x"}):
        with pytest.raises(b.BrandingError):
            b.validate({**GUARDIAN, **bad})
    assert b.validate({**GUARDIAN, "logo_url": "data:image/png;base64,iVBORw0KGgo="}).logo_url


def test_inheritance_and_host():
    brandings = {"mssp": b.validate(GUARDIAN)}
    up = {"acme-eu": ["acme", "mssp"], "acme": ["mssp"]}
    assert b.for_tenant("acme-eu", brandings, lambda t: up.get(t, []))[1] == "mssp"
    assert b.for_tenant("solo", brandings, lambda t: [])[0].product_name == "Logforge"
    assert b.for_host("SOC.guardian.example:443", brandings)[1] == "mssp"
    assert b.for_host("logforge.example", brandings)[0].product_name == "Logforge"
    assert b.sender(brandings["mssp"], "x") == "Guardian SOC <noreply@guardian.example>"


def test_branded_invitation():
    import account_emails

    msg = account_emails.invite_message("dana@acme.test", "tok", "acme", "security_analyst", "Sam",
                                        branding=b.validate(GUARDIAN))
    assert msg["subject"] == "You're invited to Guardian SOC"
    assert "https://soc.guardian.example/accept-invite?token=tok" in msg["body"]
    assert msg["from"] == "Guardian SOC <noreply@guardian.example>"
    plain = account_emails.invite_message("dana@acme.test", "tok", "acme", "viewer", "Sam")
    assert plain["subject"] == "You're invited to Logforge" and "from" not in plain


@pytest.fixture
def api(monkeypatch):
    from test_msp import api as base_api  # noqa: F401 - reuse the fixture's setup
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from tenant_dependencies import get_middleware_tenant_id
    from test_msp import tree

    import routers.msp_api as module

    state = SimpleNamespace(saved={}, tenant="mssp", usage=[])

    class Store:
        def all(self):
            return dict(state.saved)

        def save(self, tenant, branding, user):
            if branding:
                state.saved[tenant] = branding
            else:
                state.saved.pop(tenant, None)

    async def nodes():
        return tree()

    monkeypatch.setattr(module, "_brandings", lambda: Store())
    monkeypatch.setattr(module, "_nodes", nodes)
    monkeypatch.setattr("dependencies.get_clickhouse_client", lambda: SimpleNamespace(
        query=lambda sql, parameters=None: SimpleNamespace(result_rows=[r for r in state.usage
                                                                        if r[0] in parameters["t"]])))
    app = FastAPI()

    @app.middleware("http")
    async def auth(request: Request, call_next):
        request.state.user = SimpleNamespace(id="u1")
        request.state.roles = [{"tenant_id": state.tenant, "role": "tenant_admin"}]
        request.state.delegated_from = None
        return await call_next(request)

    app.dependency_overrides[get_middleware_tenant_id] = lambda: state.tenant
    for r in (module.router, module.public_router):
        app.include_router(r)
    client = TestClient(app)
    client.state = state
    return client


def test_branding_routes(api):
    assert api.put("/v1/msp/branding", json={"branding": GUARDIAN}).status_code == 200
    public = api.get("/v1/branding?host=soc.guardian.example").json()
    assert public["product_name"] == "Guardian SOC" and "email_from_address" not in public
    api.state.tenant = "acme-eu"
    got = api.get("/v1/msp/branding").json()
    assert got["set_on"] == "mssp" and not got["own"] and got["branding"]["primary_color"] == "#0f766e"
    clash = api.put("/v1/msp/branding", json={"branding": {**GUARDIAN, "product_name": "Fake"}})
    assert clash.status_code == 409  # another tenant's domain
    assert api.put("/v1/msp/branding", json={"branding": {"primary_color": "red"}}).status_code == 422


def test_usage_export(api):
    from datetime import date

    api.state.usage = [("acme", date(2026, 11, 1), 1000, 10), ("globex", date(2026, 11, 1), 500, 5),
                       ("outsider", date(2026, 11, 1), 9, 1)]
    out = api.get("/v1/msp/usage?start=2026-11-01&end=2026-11-30").json()
    assert out["totals_bytes"] == {"acme": 1000, "globex": 500}
    csv = api.get("/v1/msp/usage?start=2026-11-01&end=2026-11-30&format=csv").text
    assert csv.splitlines()[0] == "tenant_id,tenant_name,day,bytes,requests" and '"Acme"' in csv
    assert api.get("/v1/msp/usage?start=2026-11-30&end=2026-11-01").status_code == 400
