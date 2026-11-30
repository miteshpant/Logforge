"""
Response actions (apps/api/integrations/response.py, response_identity.py).

Guardrails, dry runs, audit, undo and the two-person rule, against fake
vendor APIs (httpx.MockTransport) and an in-memory audit store; and a
playbook whose containment step goes through them.
"""

import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "api"))

from integrations import actions, response  # noqa: E402


class MemoryStore(response.ResponseStore):
    """ResponseStore's interface over lists (the SQL is covered by the live test)."""

    def __init__(self, settings=None):
        self.rows, self._settings = [], settings or response.Settings()

    def settings(self, tenant_id):
        return self._settings

    def save_settings(self, tenant_id, settings, user):
        self._settings = settings

    def write(self, row):
        self.rows.append({**row, "updated_at": datetime.now(timezone.utc)})

    def list(self, tenant_id, limit=100, action_id=None):
        latest = {}
        for r in self.rows:
            if r["tenant_id"] == tenant_id and (action_id is None or r["id"] == action_id):
                latest[r["id"]] = r
        return list(latest.values())[:limit]

    def done_last_hour(self, tenant_id, operation, now):
        return sum(1 for r in self.list(tenant_id) if r["operation"] == operation
                   and r["status"] in ("done", "undone") and not r.get("dry_run"))


class FakeOkta:
    def __init__(self):
        self.calls = []
        self.status = "ACTIVE"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        assert request.headers["Authorization"] == "SSWS okta-token"
        if request.method == "GET" and request.url.path == "/api/v1/users/mallory@acme.example":
            return httpx.Response(200, json={"id": "00u1", "status": self.status})
        if request.method == "GET":
            return httpx.Response(404, json={"errorSummary": "Not found: Resource not found"})
        if request.url.path.endswith("/lifecycle/suspend"):
            self.status = "SUSPENDED"
        if request.url.path.endswith("/lifecycle/unsuspend"):
            self.status = "ACTIVE"
        return httpx.Response(200, json={})


OKTA = {"name": "okta-prod", "kind": "okta", "config": {"org_url": "https://acme.okta.example"},
        "secrets": {"api_token": "okta-token"}}


def run(coro):
    return asyncio.run(coro)


def http_for(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_providers_are_containment_kinds_with_reversibility():
    assert actions.KINDS["okta"].containment and actions.KINDS["entra_id"].containment
    okta = {p["kind"]: p for p in response.describe()}["okta"]
    ops = {o["name"]: o for o in okta["operations"]}
    assert ops["suspend_user"]["reversible"] and ops["suspend_user"]["undo"] == "unsuspend_user"
    assert not ops["revoke_sessions"]["reversible"] and "cannot be undone" in ops["revoke_sessions"]["note"]


def test_dry_run_reads_and_changes_nothing():
    okta, store = FakeOkta(), MemoryStore()
    entry = run(response.execute(store, "t1", OKTA, "suspend_user", "mallory@acme.example", dry_run=True,
                                 requested_by="ana", http=http_for(okta)))
    assert entry["status"] == "dry_run" and entry["output"]["would"] == "suspend"
    assert okta.calls == [("GET", "/api/v1/users/mallory@acme.example")] and okta.status == "ACTIVE"


def test_suspend_is_audited_and_undone():
    okta, store = FakeOkta(), MemoryStore()
    done = run(response.execute(store, "t1", OKTA, "suspend_user", "mallory@acme.example", reason="UC1",
                                requested_by="ana", approved_by="ben", http=http_for(okta)))
    assert done["status"] == "done" and okta.status == "SUSPENDED"
    assert done["undo_state"] == {"user_id": "00u1"} and done["reversible"]
    assert [r["status"] for r in store.rows if r["id"] == done["id"]] == ["running", "done"]
    undone = run(response.undo(store, "t1", done["id"], OKTA, "ben", http=http_for(okta)))
    assert undone["status"] == "done" and undone["operation"] == "unsuspend_user" and undone["undo_of"] == done["id"]
    assert okta.status == "ACTIVE" and store.get("t1", done["id"])["status"] == "undone"
    with pytest.raises(response.ResponseError, match="only a done action"):
        run(response.undo(store, "t1", done["id"], OKTA, "ben", http=http_for(okta)))


def test_irreversible_operations_cannot_be_undone():
    okta, store = FakeOkta(), MemoryStore()
    done = run(response.execute(store, "t1", OKTA, "revoke_sessions", "mallory@acme.example", http=http_for(okta)))
    assert done["status"] == "done" and not done["reversible"]
    assert ("DELETE", "/api/v1/users/00u1/sessions") in okta.calls
    with pytest.raises(response.ResponseError, match="irreversible"):
        run(response.undo(store, "t1", done["id"], OKTA, "ben", http=http_for(okta)))


@pytest.mark.parametrize("target", ["Administrator", "ACME\\krbtgt", "break-glass-1@acme.example"])
def test_protected_users_are_refused(target):
    okta, store = FakeOkta(), MemoryStore()
    entry = run(response.execute(store, "t1", OKTA, "suspend_user", target, http=http_for(okta)))
    assert entry["status"] == "refused" and "protected" in entry["error"] and okta.calls == []


def test_protected_hosts_and_networks():
    settings = response.Settings()
    settings.protected["ip"] = ["10.0.0.0/24"]
    assert settings.protected_match("host", "DC01.corp.example") == "dc*"
    assert settings.protected_match("host", "ws-042") is None
    assert settings.protected_match("ip", "10.0.0.53") == "10.0.0.0/24"
    assert settings.protected_match("ip", "203.0.113.9") is None


def test_kill_switch_and_rate_limit():
    okta = FakeOkta()
    off = MemoryStore(response.Settings(enabled=False))
    assert "kill switch" in run(response.execute(off, "t1", OKTA, "suspend_user", "mallory@acme.example",
                                                 http=http_for(okta)))["error"]
    limited = MemoryStore(response.Settings(rate_limits={"revoke_sessions": 2}))
    statuses = [run(response.execute(limited, "t1", OKTA, "revoke_sessions", "mallory@acme.example",
                                     http=http_for(okta)))["status"] for _ in range(3)]
    assert statuses == ["done", "done", "refused"]
    dry = run(response.execute(limited, "t1", OKTA, "revoke_sessions", "mallory@acme.example", dry_run=True,
                               http=http_for(okta)))
    assert dry["status"] == "dry_run"  # a dry run changes nothing: not limited


def test_two_people_for_an_api_request():
    okta, store = FakeOkta(), MemoryStore()
    pending = response.request(store, "t1", OKTA, "suspend_user", "mallory@acme.example", "phish", {}, "ana")
    assert pending["status"] == "requested" and okta.calls == []
    with pytest.raises(response.ResponseError, match="someone other"):
        run(response.decide(store, "t1", pending["id"], OKTA, "ana", True, http=http_for(okta)))
    entry = run(response.decide(store, "t1", pending["id"], OKTA, "ben", True, http=http_for(okta)))
    assert entry["status"] == "done" and entry["approved_by"] == "ben" and entry["requested_by"] == "ana"
    assert okta.status == "SUSPENDED"
    second = response.request(store, "t1", OKTA, "suspend_user", "mallory@acme.example", "again", {}, "ana")
    assert run(response.decide(store, "t1", second["id"], OKTA, "ben", False))["status"] == "rejected"
    with pytest.raises(response.ResponseError, match="protected"):
        response.request(store, "t1", OKTA, "suspend_user", "administrator", "", {}, "ana")


def test_vendor_errors_are_failures_not_crashes():
    okta, store = FakeOkta(), MemoryStore()
    entry = run(response.execute(store, "t1", OKTA, "suspend_user", "nobody@acme.example", http=http_for(okta)))
    assert entry["status"] == "failed" and "404" in entry["error"]


# -- Entra ID and Google Workspace ---------------------------------------------------------------

def test_entra_disable_uses_graph_and_caches_the_token():
    calls = []

    def graph(request):
        calls.append((request.method, request.url.host, request.url.path))
        if request.url.host == "login.microsoftonline.com":
            assert b"client_credentials" in request.content
            return httpx.Response(200, json={"access_token": "graph-token", "expires_in": 3600})
        assert request.headers["Authorization"] == "Bearer graph-token"
        if request.method == "GET":
            return httpx.Response(200, json={"id": "obj-1", "accountEnabled": True})
        assert json.loads(request.content) == {"accountEnabled": False}
        return httpx.Response(204)

    response._TOKENS.clear()
    entra = {"name": "entra", "kind": "entra_id", "secrets": {"client_secret": "s"},
             "config": {"tenant_id": "contoso", "client_id": "app-1"}}
    store = MemoryStore()
    for _ in range(2):
        entry = run(response.execute(store, "t1", entra, "disable_user", "mallory@contoso.example",
                                     http=http_for(graph)))
        assert entry["status"] == "done" and entry["output"]["account_enabled_before"] is True
    assert sum(1 for c in calls if c[1] == "login.microsoftonline.com") == 1
    assert ("PATCH", "graph.microsoft.com", "/v1.0/users/obj-1") in calls


def test_google_suspend_signs_a_delegated_service_account_token():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    import jwt

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    seen = {}

    def google(request):
        if request.url.host == "oauth2.googleapis.com":
            form = dict(x.split("=", 1) for x in request.content.decode().split("&"))
            claims = jwt.decode(form["assertion"], key.public_key(), algorithms=["RS256"], audience=request.url.__str__())
            seen["sub"] = claims["sub"]
            return httpx.Response(200, json={"access_token": "g-token"})
        if request.method == "GET":
            return httpx.Response(200, json={"id": "g-1", "suspended": False})
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={})

    integration = {"name": "gws", "kind": "google_workspace", "config": {"admin_email": "admin@acme.example"},
                   "secrets": {"service_account_json": json.dumps({"client_email": "sa@p.iam.gserviceaccount.com",
                                                                   "private_key": pem})}}
    entry = run(response.execute(MemoryStore(), "t1", integration, "suspend_user", "mallory@acme.example",
                                 http=http_for(google)))
    assert entry["status"] == "done" and seen == {"sub": "admin@acme.example", "body": {"suspended": True}}


# -- in a playbook ------------------------------------------------------------------------------

def test_a_playbook_containment_step_is_guarded_and_records_the_approver(monkeypatch):
    from playbooks import model, service

    okta, store = FakeOkta(), MemoryStore()
    monkeypatch.setattr(response, "ResponseStore", lambda client: store)
    runner = service.build_runner(client=object(), http=http_for(okta))
    runner.integrations = lambda tenant: {"okta-prod": OKTA}
    pb = model.parse("""
name: UC1 suspend
trigger: {on: alert}
steps:
  - id: ok
    approval: {prompt: "Suspend {{ alert.entities.user.0 }}?"}
  - id: suspend
    action:
      integration: okta-prod
      inputs: {operation: suspend_user, target: "{{ alert.entities.user.0 }}"}
""")
    ctx = {"tenant": {"id": "t1"}, "alert": {"id": "a1", "entities": {"user": ["mallory@acme.example"]}}}
    run_ = run(runner.start("t1", pb, "alert", ctx))
    assert run_.status == "waiting_approval" and okta.calls == []
    run_ = run(runner.decide(run_, pb, "ok", "approve", "ben@acme.example"))
    assert run_.status == "succeeded", run_.steps
    audit = store.list("t1")[0]
    assert audit["approved_by"] == "ben@acme.example" and audit["requested_by"] == "playbook:UC1 suspend"
    assert audit["run_id"] == run_.id and audit["status"] == "done" and okta.status == "SUSPENDED"
    assert run_.steps[1]["output"]["action_id"] == audit["id"]
