"""
Approving playbook steps from Slack and Teams (apps/api/playbooks/chat.py and the
/v1/hooks/{tenant}/{integration}/slack route).
"""

import asyncio
import hashlib
import hmac
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "api"))

from playbooks import chat, model  # noqa: E402
from playbooks.engine import Run, Runner  # noqa: E402

PLAYBOOK = """
name: UC1 contain
trigger: {on: alert}
steps:
  - id: ok
    approval: {prompt: "Isolate ws-042?", notify: [soc-slack, soc-teams], approvers: [tenant_admin]}
  - id: note
    enrich: {indicator: "203.0.113.9"}
"""


def run(coro):
    return asyncio.run(coro)


def waiting_run():
    async def enrich(tenant, spec, ctx):
        return {"verdict": "malicious"}

    runner = Runner(action=None, enrich=enrich, search=None, link_ticket=None, integrations=lambda t: {})
    pb = model.parse(PLAYBOOK)
    return runner, pb, run(runner.start("t1", pb, "alert", {"tenant": {"id": "t1"}}))


def sign(body: bytes, secret: str, ts: int):
    return {"x-slack-request-timestamp": str(ts),
            "x-slack-signature": "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()}


def test_notify_must_name_chat_integrations():
    with pytest.raises(model.PlaybookError, match="not a Slack or Teams"):
        model.parse(PLAYBOOK, integrations={"soc-slack": {"kind": "slack"}, "soc-teams": {"kind": "jira_issue"}})
    model.parse(PLAYBOOK, integrations={"soc-slack": {"kind": "slack"}, "soc-teams": {"kind": "teams"}})


def test_the_request_is_posted_once_with_buttons_and_a_link(monkeypatch):
    monkeypatch.setenv("LOGFORGE_PUBLIC_URL", "https://logforge.acme.example")
    monkeypatch.setenv("LOGFORGE_ALLOW_PRIVATE_INTEGRATIONS", "true")
    _, _, r = waiting_run()
    assert r.status == "waiting_approval" and r.waiting_step()["notify"] == ["soc-slack", "soc-teams"]
    posts = []

    def hook(request):
        posts.append((request.url.host, json.loads(request.content)))
        return httpx.Response(200, text="ok")

    integrations = {"soc-slack": {"kind": "slack", "secrets": {"webhook_url": "https://hooks.slack.example/T/B/x"}},
                    "soc-teams": {"kind": "teams", "secrets": {"webhook_url": "https://teams.example/webhook"}}}
    http = httpx.AsyncClient(transport=httpx.MockTransport(hook))
    assert run(chat.notify(r, integrations, http)) == ["soc-slack", "soc-teams"]
    assert run(chat.notify(r, integrations, http)) == []  # once
    slack, teams = posts[0][1], posts[1][1]
    buttons = slack["blocks"][2]["elements"]
    assert [b["action_id"] for b in buttons] == ["logforge_approve", "logforge_reject", "logforge_open"]
    assert json.loads(buttons[0]["value"]) == {"tenant": "t1", "run": r.id, "step": "ok"}
    card = teams["attachments"][0]["content"]
    assert card["actions"][0]["url"] == f"https://logforge.acme.example/security/playbooks?run={r.id}"
    assert "Isolate ws-042?" in json.dumps(card)


def test_slack_signatures():
    body, secret, now = b"payload=%7B%7D", "s3cret", int(time.time())
    assert chat.verify_slack(sign(body, secret, now), body, secret)
    assert not chat.verify_slack(sign(body, "other", now), body, secret)
    assert not chat.verify_slack(sign(body, secret, now - 600), body, secret)  # replayed
    assert not chat.verify_slack(sign(body, secret, now), body + b"x", secret)
    assert not chat.verify_slack(sign(body, secret, now), body, "")


# -- the route -----------------------------------------------------------------------------------------

class FakePlaybookStore:
    runs = {}

    def __init__(self, client):
        pass

    def get_run(self, tenant, run_id):
        return self.runs.get(run_id)

    def get(self, tenant, playbook_id):
        return {"definition": PLAYBOOK}

    def save_run(self, r):
        self.runs[r.id] = r


@pytest.fixture
def slack_route(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import authn_authz_middleware
    import dependencies
    import playbooks.service as service
    import playbooks.store as pstore
    from routers import integrations_api

    runner, pb, r = waiting_run()
    FakePlaybookStore.runs = {r.id: r}
    integration = {"id": "i1", "kind": "slack", "secrets": {"signing_secret": "s3cret", "bot_token": "xoxb"}}
    monkeypatch.setattr(integrations_api, "_store", lambda: SimpleNamespace(get=lambda t, i, s=False: integration))
    monkeypatch.setattr(pstore, "PlaybookStore", FakePlaybookStore)
    monkeypatch.setattr(dependencies, "get_clickhouse_client", lambda: None)
    monkeypatch.setattr(service, "build_runner", lambda client, http=None: runner)

    async def no_notify(client, r, http=None):
        return None

    monkeypatch.setattr(service, "notify_waiting", no_notify)
    users = {"ana@acme.example": ["tenant_admin"], "eve@acme.example": ["viewer"]}

    class Users:
        async def get_user_by_email(self, email):
            return SimpleNamespace(id=email) if email in users else None

        async def get_user_tenant_roles(self, user_id, tenant):
            return [{"tenant_id": "t1", "role": role} for role in users[user_id]]

    monkeypatch.setattr(authn_authz_middleware, "get_user_service", lambda: Users())
    clicker = {"email": "ana@acme.example"}

    async def email(http, token, slack_user):
        assert token == "xoxb" and slack_user == "U1"
        return clicker["email"]

    monkeypatch.setattr(chat, "slack_email", email)
    app = FastAPI()
    app.include_router(integrations_api.hooks_router)
    client = TestClient(app)

    def click(action="logforge_approve", ts=None, secret="s3cret", step="ok", tenant="t1"):
        payload = {"user": {"id": "U1"}, "actions": [{"action_id": action, "value": json.dumps(
            {"tenant": tenant, "run": r.id, "step": step})}]}
        body = urlencode({"payload": json.dumps(payload)}).encode()
        return client.post("/v1/hooks/t1/i1/slack", content=body,
                           headers={**sign(body, secret, ts or int(time.time())),
                                    "Content-Type": "application/x-www-form-urlencoded"})

    return click, clicker, r


def test_an_approver_approves_from_slack(slack_route):
    click, _, r = slack_route
    response = click()
    assert response.status_code == 200 and "approved by ana@acme.example" in response.json()["text"]
    decided = FakePlaybookStore.runs[r.id]
    assert decided.status == "succeeded"
    assert decided.steps[0]["decision"] == {**decided.steps[0]["decision"], "by": "ana@acme.example", "note": "via Slack"}
    assert "no longer waiting" in click().json()["text"]  # a second click decides nothing


def test_slack_clicks_are_checked_like_logforge_decisions(slack_route):
    click, clicker, r = slack_route
    assert click(secret="forged").status_code == 401
    assert click(tenant="t2").status_code == 403
    clicker["email"] = "eve@acme.example"
    text = click().json()["text"]
    assert "cannot decide" in text and FakePlaybookStore.runs[r.id].status == "waiting_approval"
    clicker["email"] = "stranger@elsewhere.example"
    assert "cannot decide" in click().json()["text"]
