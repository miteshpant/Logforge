"""MSSP hierarchy, delegation and cross-tenant views (apps/api/msp/hierarchy.py, routers/msp_api.py)."""

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

from msp import hierarchy as h  # noqa: E402

N = h.Node


def tree():
    return {
        "mssp": N("mssp", "provider", name="Guardian MSSP"),
        "acme": N("acme", "customer", "mssp", ["security_analyst", "viewer"], "Acme"),
        "acme-eu": N("acme-eu", "business_unit", "acme", ["security_analyst"], "Acme EU"),
        "globex": N("globex", "customer", "mssp", ["viewer"], "Globex"),
        "initech": N("initech", "customer", "mssp", [], "Initech"),
    }


def test_ancestors_and_descendants():
    t = tree()
    assert h.ancestors(t, "acme-eu") == ["acme", "mssp"]
    assert h.descendants(t, "mssp") == ["acme", "acme-eu", "globex", "initech"]
    assert h.descendants(t, "acme") == ["acme-eu"] and h.descendants(t, "globex") == []


def test_links_are_validated():
    t = tree()
    for node, match in [(N("x", "customer"), "needs a parent"), (N("x", "customer", "acme"), "parent is a provider"),
                        (N("mssp", "customer", "acme-eu"), "parent is a provider"),
                        (N("x", "provider", "mssp"), "no parent"), (N("x", "customer", "nope"), "isn't in"),
                        (N("x", "customer", "mssp", ["super_admin"]), "only tenant roles"),
                        (N("x", "galaxy"), "level")]:
        with pytest.raises(h.HierarchyError, match=match):
            h.validate_link(t, node)
    assert h.validate_link(t, N("x", "business_unit", "globex", ["viewer"])).parent_id == "globex"


def test_delegation_needs_consent_at_every_level():
    t = tree()
    assert h.delegated_roles(t, "mssp", "acme") == ["security_analyst", "viewer"]
    assert h.delegated_roles(t, "mssp", "acme-eu") == ["security_analyst"]  # both links allow it
    assert h.delegated_roles(t, "acme", "acme-eu") == ["security_analyst"]
    assert h.delegated_roles(t, "mssp", "initech") == []  # Initech consented to nothing
    assert h.delegated_roles(t, "acme", "globex") == []  # never sideways
    assert h.delegated_roles(t, "acme-eu", "acme") == []  # never upwards
    staff = {"mssp": [{"tenant_id": "mssp", "role": "security_analyst"}, {"tenant_id": "mssp", "role": "tenant_admin"}]}
    roles, source = h.delegated(t, "acme", lambda x: staff.get(x, []))
    assert source == "mssp" and [r["role"] for r in roles] == ["security_analyst"]
    assert all(r["tenant_id"] == "acme" for r in roles)  # usable by check_permission for acme
    assert h.delegated(t, "initech", lambda x: staff.get(x, [])) == ([], "")
    assert h.operable(t, "mssp", staff["mssp"]) == {"acme": ["security_analyst"], "acme-eu": ["security_analyst"]}


def test_settings_inherit_downwards():
    t = tree()
    values = {("mssp", "session_policy"): {"idle_minutes": 15}, ("acme-eu", "session_policy"): {"idle_minutes": 5}}
    load = lambda tenant, key: values.get((tenant, key))  # noqa: E731
    assert h.effective(t, "acme", "session_policy", load) == ({"idle_minutes": 15}, "mssp")
    assert h.effective(t, "acme-eu", "session_policy", load) == ({"idle_minutes": 5}, "acme-eu")
    assert h.effective(t, "unrelated", "session_policy", load) == (None, "")


def test_session_policy_comes_from_the_provider():
    from access.policy import PolicyStore, validate

    h.invalidate()
    h._cache.update(at=10 ** 12, nodes=tree())
    store = PolicyStore(None)
    store.own = lambda t: validate({"idle_minutes": 15}) if t == "mssp" else None
    policy, source = store.resolve("acme-eu")
    assert policy["idle_minutes"] == 15 and source == "mssp"
    h.invalidate()


def test_middleware_delegation(monkeypatch):
    import authn_authz_middleware as mw

    h.invalidate()
    monkeypatch.setattr(h, "tree", lambda load, now=None: tree())

    class Users:
        async def get_user_tenant_roles(self, user_id, tenant_id):
            return [{"tenant_id": "mssp", "role": "security_analyst"}] if tenant_id == "mssp" else []

    roles, source = asyncio.run(mw._delegated_roles(Users(), "u1", "acme-eu"))
    assert source == "mssp" and roles[0]["tenant_id"] == "acme-eu"
    assert mw.check_permission(roles, "security:read:tenant", "acme-eu")
    assert not mw.check_permission(roles, "settings:write:tenant", "acme-eu")
    assert asyncio.run(mw._delegated_roles(Users(), "u1", "initech")) == ([], "")
    assert asyncio.run(mw._delegated_roles(Users(), "u1", "not-in-tree")) == ([], "")


@pytest.fixture
def api(monkeypatch):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient
    from tenant_dependencies import get_middleware_tenant_id

    import routers.msp_api as module

    state = SimpleNamespace(nodes=tree(), saved=[], roles=[{"tenant_id": "mssp", "role": "security_analyst"}],
                            tenant="mssp", delegated=None)

    class Store:
        def all(self):
            return state.nodes

        def save(self, node, user, deleted=False):
            state.saved.append((node, deleted))

    async def nodes():
        return state.nodes

    monkeypatch.setattr(module, "_store", lambda: Store())
    monkeypatch.setattr(module, "_nodes", nodes)
    app = FastAPI()

    @app.middleware("http")
    async def auth(request: Request, call_next):
        request.state.user = SimpleNamespace(id="u1")
        request.state.roles = state.roles
        request.state.delegated_from = state.delegated
        return await call_next(request)

    app.dependency_overrides[get_middleware_tenant_id] = lambda: state.tenant
    app.include_router(module.router)
    app.include_router(module.admin_router)
    client = TestClient(app)
    client.state = state
    return client


def test_tree_and_hunt(api, monkeypatch):
    import routers.query as query

    out = api.get("/v1/msp/tree").json()
    assert [t["tenant_id"] for t in out["tenants"]] == ["acme", "acme-eu", "globex", "initech"]
    assert {t["tenant_id"]: t["your_roles"] for t in out["tenants"]}["globex"] == []
    ran = []

    async def fake_logql(body, customer_id):
        ran.append((customer_id, body["query"]))
        return {"logs": [{"msg": f"hit in {customer_id}"}]}

    monkeypatch.setattr(query, "logql_query", fake_logql)
    r = api.post("/v1/msp/hunt", json={"query": "mimikatz", "since": "24h"}).json()
    assert sorted(r["results"]) == ["acme", "acme-eu"] and r["matched"] == 2  # not Globex (viewer only) nor Initech
    assert ran[0][1] == "mimikatz | limit 100"
    assert api.post("/v1/msp/hunt", json={"query": "x", "tenants": ["initech"]}).status_code == 403
    api.state.delegated = "mssp"
    assert api.post("/v1/msp/hunt", json={"query": "x"}).status_code == 403  # not from a delegated tenant


def test_consent_and_placement(api):
    api.state.tenant = "acme"
    r = api.put("/v1/msp/consent", json={"delegated_roles": ["viewer"]})
    assert r.status_code == 200 and api.state.saved[-1][0].delegated_roles == ["viewer"]
    assert api.put("/v1/msp/consent", json={"delegated_roles": ["super_admin"]}).status_code == 422
    api.state.tenant = "mssp"
    assert api.put("/v1/msp/consent", json={"delegated_roles": []}).status_code == 404  # a provider has no parent
    assert api.put("/v1/admin/msp/tenants/newco", json={"level": "customer", "parent_id": "mssp"}).status_code == 200
    assert api.put("/v1/admin/msp/tenants/newco", json={"level": "customer", "parent_id": "acme"}).status_code == 422
    assert api.delete("/v1/admin/msp/tenants/acme").status_code == 409  # has a business unit
    assert api.delete("/v1/admin/msp/tenants/globex").json() == {"removed": "globex"}
