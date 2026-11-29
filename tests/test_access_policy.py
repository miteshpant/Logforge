"""
Session policies and just-in-time elevated access (enterprise plan Phase 6): apps/api/access/policy.py,
access/elevation.py and routers/access_api.py, with in-memory stores and a fake role service.
"""

import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

from access import elevation as jit  # noqa: E402
from access import policy as P  # noqa: E402

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


# -- policy ------------------------------------------------------------------------------------------

def test_defaults_and_validation():
    assert P.validate({}) == P.DEFAULT_POLICY
    out = P.validate({"allowed_networks": ["203.0.113.7/24", "2001:db8::/32"], "idle_minutes": 30,
                      "elevation": {"roles": ["tenant_admin", "security_analyst"], "max_minutes": 120}})
    assert out["allowed_networks"] == ["203.0.113.0/24", "2001:db8::/32"]
    assert out["elevation"]["require_approval"] is True and out["max_session_hours"] == 0
    for bad in ({"allowed_networks": ["not-a-net"]}, {"idle_minutes": -1}, {"idle_minutes": True},
                {"elevation": {"roles": ["super_admin"]}}, {"elevation": {"max_minutes": 9999}},
                {"elevation": "yes"}):
        with pytest.raises(P.PolicyError):
            P.validate(bad)


def test_networks():
    policy = P.validate({"allowed_networks": ["10.0.0.0/8", "2001:db8::/32"]})
    assert P.network_allowed(policy, "10.1.2.3") and P.network_allowed(policy, "::ffff:10.1.2.3")
    assert P.network_allowed(policy, "2001:db8::1")
    assert not P.network_allowed(policy, "198.51.100.1") and not P.network_allowed(policy, None)
    assert P.network_allowed(P.validate({}), None)


def run_check(policy, claims, now, clock=None, path="/v1/logs", api_key=False, mfa=True, address="10.0.0.1"):
    return P.check(policy, claims=claims, token="tok", address=address, path=path, is_api_key=api_key,
                   mfa_on=lambda: mfa, clock=clock or P.IdleClock(), now=now)


def test_session_age_counts_from_the_sign_in_not_the_refresh():
    policy = P.validate({"max_session_hours": 8})
    t = 1_000_000.0
    assert run_check(policy, {"iat": t}, t + 7 * 3600) is None
    assert "8 hour" in run_check(policy, {"iat": t}, t + 9 * 3600)
    # a token refreshed an hour ago, from a sign-in nine hours ago
    assert "8 hour" in run_check(policy, {"iat": t + 8 * 3600, "auth_time": t}, t + 9 * 3600)


def test_idle_timeout():
    policy, clock, t = P.validate({"idle_minutes": 15}), P.IdleClock(), 1_000_000.0
    assert run_check(policy, {"iat": t}, t + 60, clock) is None
    assert run_check(policy, {"iat": t}, t + 14 * 60, clock) is None  # used 13 minutes later: fine
    assert "15 minute" in run_check(policy, {"iat": t}, t + 30 * 60, clock)
    assert "15 minute" in run_check(policy, {"iat": t}, t + 46 * 60, P.IdleClock())  # unknown session: from iat


def test_mfa_required_for_password_sessions_only():
    policy = P.validate({"require_mfa": True})
    assert "two-step" in run_check(policy, {"iat": 1.0}, 2.0, mfa=False)
    assert run_check(policy, {"iat": 1.0}, 2.0, mfa=True) is None
    assert run_check(policy, {"iat": 1.0, "amr": "sso"}, 2.0, mfa=False) is None
    assert run_check(policy, {"iat": 1.0}, 2.0, mfa=False, path="/v1/auth/mfa/enroll") is None


def test_networks_apply_to_api_keys_too():
    policy = P.validate({"allowed_networks": ["10.0.0.0/8"], "max_session_hours": 1})
    assert "networks" in run_check(policy, None, 2.0, api_key=True, address="198.51.100.1")
    assert run_check(policy, None, 1e9, api_key=True) is None


def test_cached_policy_falls_back_when_unreadable():
    P._CACHE.clear()
    assert P.cached_policy("t1", lambda t: P.validate({"idle_minutes": 5}), now=0)["idle_minutes"] == 5
    assert P.cached_policy("t1", lambda t: 1 / 0, now=10)["idle_minutes"] == 5  # cached
    assert P.cached_policy("t1", lambda t: 1 / 0, now=100)["idle_minutes"] == 5  # unreadable: keeps the last
    assert P.cached_policy("t2", lambda t: 1 / 0, now=100) == P.DEFAULT_POLICY


def test_expired_roles_are_dropped():
    now = NOW.timestamp()
    roles = [{"role": "viewer", "expires_at": None},
             {"role": "tenant_admin", "expires_at": NOW - timedelta(seconds=1)},
             {"role": "security_analyst", "expires_at": (NOW + timedelta(minutes=5)).isoformat()},
             {"role": "devops_engineer", "expires_at": "2026-11-29T11:00:00"}]
    assert [r["role"] for r in P.list_unexpired(roles, now)] == ["viewer", "security_analyst"]


# -- elevation ---------------------------------------------------------------------------------------

class MemoryStore:
    def __init__(self):
        self.rows = []

    def append(self, e):
        from copy import deepcopy

        self.rows.append(deepcopy(e))

    def _latest(self):  # copies, as a database read would give
        from copy import deepcopy

        out = {}
        for r in self.rows:
            out[r.id] = deepcopy(r)
        return out

    def get(self, tenant, eid):
        e = self._latest().get(eid)
        return e if e and e.customer_id == tenant else None

    def list(self, tenant, user=None, days=30):
        return [e for e in self._latest().values() if e.customer_id == tenant and (user is None or e.user_id == user)]


class FakeRoles:
    def __init__(self):
        self.assigned, self.removed = [], []

    async def assign_role(self, user_id, tenant_id, role, granted_by, expires_at=None):
        self.assigned.append((user_id, tenant_id, role.value, granted_by, expires_at))

    async def remove_role(self, user_id, tenant_id, role):
        self.removed.append((user_id, tenant_id, role.value))


class Clock:
    def __init__(self):
        self.t = NOW

    def __call__(self):
        return self.t


def service(policy=None):
    clock, store, roles, invalidated = Clock(), MemoryStore(), FakeRoles(), []

    async def invalidate(u, t):
        invalidated.append((u, t))

    s = jit.Elevations(store, roles, P.validate(policy or {}), invalidate=invalidate, now=clock)
    return SimpleNamespace(s=s, clock=clock, store=store, roles=roles, invalidated=invalidated)


ANALYST = [{"role": "security_analyst", "tenant_id": "acme"}]
ADMIN = [{"role": "tenant_admin", "tenant_id": "acme"}]
REASON = "Rotate the SSO certificate for INC-42"


def go(coro):
    return asyncio.run(coro)


def test_request_approve_expire():
    t = service()
    e = go(t.s.request("acme", "u1", "dana@acme.test", ANALYST, "tenant_admin", 30, REASON))
    assert e.status == "pending" and not t.roles.assigned
    with pytest.raises(jit.ElevationError, match="own request"):
        go(t.s.approve("acme", e.id, "u1", ADMIN))
    with pytest.raises(jit.ElevationError, match="only a tenant_admin"):
        go(t.s.approve("acme", e.id, "u2", ANALYST))
    e = go(t.s.approve("acme", e.id, "admin1", ADMIN, "ok for INC-42"))
    assert e.status == "active" and e.expires_at == NOW + timedelta(minutes=30)
    assert t.roles.assigned == [("u1", "acme", "tenant_admin", f"jit:{e.id}", NOW + timedelta(minutes=30))]
    assert t.invalidated == [("u1", "acme")]
    t.clock.t = NOW + timedelta(minutes=31)
    assert t.store.get("acme", e.id).effective_status(t.clock.t) == "expired"
    with pytest.raises(jit.ElevationError, match="expired"):
        go(t.s.revoke("acme", e.id, "u1", ANALYST))
    assert [r.status for r in t.store.rows] == ["pending", "active"]  # the history


def test_request_rules():
    t = service({"elevation": {"max_minutes": 60}})
    for args, match in [(("viewer", 30, REASON), "can't be requested"), (("tenant_admin", 90, REASON), "between 5 and 60"),
                        (("tenant_admin", 30, "because"), "say why")]:
        with pytest.raises(jit.ElevationError, match=match):
            go(t.s.request("acme", "u1", "", ANALYST, *args))
    with pytest.raises(jit.ElevationError, match="already hold"):
        go(t.s.request("acme", "a", "", ADMIN, "tenant_admin", 30, REASON))
    go(t.s.request("acme", "u1", "", ANALYST, "tenant_admin", 30, REASON))
    with pytest.raises(jit.ElevationError, match="open request"):
        go(t.s.request("acme", "u1", "", ANALYST, "tenant_admin", 30, REASON))
    off = service({"elevation": {"enabled": False}})
    with pytest.raises(jit.ElevationError, match="turned off"):
        go(off.s.request("acme", "u1", "", ANALYST, "tenant_admin", 30, REASON))


def test_no_approval_policy_grants_at_once():
    t = service({"elevation": {"require_approval": False}})
    e = go(t.s.request("acme", "u1", "", ANALYST, "tenant_admin", 15, REASON))
    assert e.status == "active" and e.decided_by.startswith("policy") and len(t.roles.assigned) == 1


def test_deny_and_revoke():
    t = service()
    e = go(t.s.request("acme", "u1", "", ANALYST, "tenant_admin", 30, REASON))
    assert go(t.s.deny("acme", e.id, "admin1", ADMIN, "use the runbook")).status == "denied"
    with pytest.raises(jit.ElevationError, match="denied"):
        go(t.s.approve("acme", e.id, "admin1", ADMIN))
    e2 = go(t.s.request("acme", "u1", "", ANALYST, "tenant_admin", 30, REASON))
    go(t.s.approve("acme", e2.id, "admin1", ADMIN))
    with pytest.raises(jit.ElevationError, match="holder or a tenant_admin"):
        go(t.s.revoke("acme", e2.id, "u3", ANALYST))
    t.clock.t = NOW + timedelta(minutes=5)
    out = go(t.s.revoke("acme", e2.id, "u1", ANALYST, "done early"))
    assert out.status == "revoked" and out.expires_at == t.clock.t
    assert t.roles.removed == [("u1", "acme", "tenant_admin")]


def test_unanswered_requests_lapse_and_other_tenants_are_invisible():
    t = service()
    e = go(t.s.request("acme", "u1", "", ANALYST, "tenant_admin", 30, REASON))
    with pytest.raises(jit.ElevationError, match="No such"):
        go(t.s.approve("other", e.id, "admin1", ADMIN))
    t.clock.t = NOW + timedelta(hours=25)
    with pytest.raises(jit.ElevationError, match="expired"):
        go(t.s.approve("acme", e.id, "admin1", ADMIN))


# -- routes ------------------------------------------------------------------------------------------

@pytest.fixture
def api(monkeypatch):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    import routers.access_api as module

    state = SimpleNamespace(store=MemoryStore(), roles=FakeRoles(), policy=P.validate({}),
                            who={"id": "u1", "email": "dana@acme.test", "roles": ANALYST})

    class PolicyStore:
        def get(self, tenant):
            return state.policy

        def save(self, tenant, policy, user):
            state.policy = P.validate(policy)
            return state.policy

    async def invalidate(u, t):
        return None

    monkeypatch.setattr(module, "_policy_store", lambda: PolicyStore())
    monkeypatch.setattr(module, "_elevation_store", lambda: state.store)
    monkeypatch.setattr(module, "_roles", lambda: state.roles)
    monkeypatch.setattr(module, "_invalidate", invalidate)
    app = FastAPI()

    @app.middleware("http")
    async def fake_auth(request: Request, call_next):
        request.state.user = SimpleNamespace(id=state.who["id"], email=state.who["email"])
        request.state.roles = state.who["roles"]
        request.state.tenant_id = "acme"
        return await call_next(request)

    from tenant_dependencies import get_middleware_tenant_id

    app.dependency_overrides[get_middleware_tenant_id] = lambda: "acme"
    app.include_router(module.router)
    client = TestClient(app)
    client.state = state
    return client


def test_routes_end_to_end(api):
    r = api.post("/v1/access/elevations", json={"role": "tenant_admin", "minutes": 20, "reason": REASON})
    assert r.status_code == 201, r.text
    eid = r.json()["elevation"]["id"]
    assert api.post(f"/v1/access/elevations/{eid}/approve").status_code == 403  # own request
    assert [e["id"] for e in api.get("/v1/access/elevations").json()["elevations"]] == [eid]
    api.state.who = {"id": "admin1", "email": "a@acme.test", "roles": ADMIN}
    listing = api.get("/v1/access/elevations").json()
    assert listing["can_approve"] and listing["policy"]["max_minutes"] == 60
    r = api.post(f"/v1/access/elevations/{eid}/approve", json={"note": "ok"})
    assert r.status_code == 200 and r.json()["elevation"]["status"] == "active"
    assert api.post(f"/v1/access/elevations/{eid}/explode").status_code == 404
    assert api.post(f"/v1/access/elevations/{eid}/revoke").json()["elevation"]["status"] == "revoked"


def test_policy_route_refuses_locking_yourself_out(api):
    r = api.put("/v1/access/policy", json={"policy": {"allowed_networks": ["198.51.100.0/24"]}})
    assert r.status_code == 422 and "locked out" in r.json()["detail"]
    r = api.put("/v1/access/policy", json={"policy": {"allowed_networks": ["testclient/32"]}})
    assert r.status_code == 422
    r = api.put("/v1/access/policy", json={"policy": {"idle_minutes": 30, "require_mfa": True}})
    assert r.status_code == 200 and r.json()["policy"]["idle_minutes"] == 30
    assert api.get("/v1/access/policy").json()["policy"]["require_mfa"] is True


def test_middleware_hook(monkeypatch):
    """authn_authz_middleware._session_policy_refusal: the tenant's policy, the token's claims, the address."""
    import jwt as pyjwt

    import authn_authz_middleware as mw

    P._CACHE.clear()
    policies = {"acme": P.validate({"allowed_networks": ["10.0.0.0/8"], "max_session_hours": 1}), "open": P.validate({})}
    monkeypatch.setattr(P, "cached_policy", lambda tenant, load, now=None: policies[tenant])
    token = mw.generate_jwt_token("u1", "acme", "viewer", extra_claims={"amr": "sso", "exp": 1})["access_token"]
    claims = pyjwt.decode(token, mw.JWT_SECRET, algorithms=[mw.JWT_ALGORITHM])
    assert claims["amr"] == "sso" and claims["exp"] != 1  # extra claims can't override the reserved ones

    def request(host):
        return SimpleNamespace(client=SimpleNamespace(host=host), url=SimpleNamespace(path="/v1/logs"))

    hook = mw.UnifiedAuthMiddleware._session_policy_refusal
    user = SimpleNamespace(id="u1")
    jwt_ctx = {"type": "jwt", "token": token}
    assert asyncio.run(hook(None, request("10.2.3.4"), jwt_ctx, user, "acme")) is None
    assert "networks" in asyncio.run(hook(None, request("198.51.100.9"), jwt_ctx, user, "acme"))
    assert asyncio.run(hook(None, request("198.51.100.9"), jwt_ctx, user, "open")) is None
    assert asyncio.run(hook(None, request("198.51.100.9"), jwt_ctx, user, "platform")) is None
    old = pyjwt.encode({**claims, "iat": claims["iat"] - 7200, "auth_time": claims["iat"] - 7200}, mw.JWT_SECRET,
                       algorithm=mw.JWT_ALGORITHM)
    assert "1 hour" in asyncio.run(hook(None, request("10.2.3.4"), {"type": "jwt", "token": old}, user, "acme"))
