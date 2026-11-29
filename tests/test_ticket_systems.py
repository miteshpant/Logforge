"""
ServiceNow, Linear and Jira Service Management (apps/api/integrations/ticket_systems.py):
created by a playbook step and kept in sync with the case, against fake APIs.
"""

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "api"))

from integrations import actions, sync  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class FakeSnow:
    def __init__(self):
        self.incident = None

    def __call__(self, request):
        assert request.headers["Authorization"].startswith("Basic ")
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["short_description"].startswith("Phish") and body["category"] == "security"
            self.incident = {"number": "INC0010001", "sys_id": "a" * 32, "state": "1"}
            return httpx.Response(201, json={"result": self.incident})
        if request.method == "GET":
            assert request.url.params["sysparm_query"] == "number=INC0010001"
            return httpx.Response(200, json={"result": [self.incident]})
        body = json.loads(request.content)
        self.incident["state"] = body["state"]
        self.incident["notes"] = body.get("work_notes")
        return httpx.Response(200, json={"result": self.incident})


SNOW = {"kind": "servicenow_incident", "config": {"instance_url": "https://acme.service-now.example",
                                                  "username": "logforge"}, "secrets": {"password": "p"}}


def test_servicenow_incident_created_and_synced():
    snow = FakeSnow()
    result = run(actions.run("servicenow_incident", SNOW["config"], SNOW["secrets"],
                             {"summary": "Phish reported", "description": "d"}, {}, http=client(snow)))
    assert result.ok and result.output["ticket"] == "INC0010001" and actions.KINDS["servicenow_incident"].ticket
    assert run(sync.remote_state(SNOW, "INC0010001", client(snow))) == "open"
    assert run(sync.set_remote(SNOW, "INC0010001", "closed", "Resolved in Logforge: case 7", client(snow)))
    assert snow.incident["state"] == "6" and "case 7" in snow.incident["notes"]
    assert run(sync.remote_state(SNOW, "INC0010001", client(snow))) == "closed"
    assert sync.from_webhook("servicenow_incident", {"number": "INC0010001", "state": "7"}) == ("INC0010001", "closed")


def test_servicenow_needs_credentials():
    result = run(actions.run("servicenow_incident", {"instance_url": "https://x.service-now.example"}, {},
                             {"summary": "s"}, {}, http=client(lambda r: httpx.Response(500))))
    assert not result.ok and "username and password" in result.error


def test_linear_issue_created_moved_to_done_and_commented():
    issue = {"id": "uuid-1", "identifier": "SEC-12", "state": {"type": "unstarted"}}
    states = [{"id": "s-todo", "type": "unstarted", "position": 1}, {"id": "s-done", "type": "completed", "position": 3},
              {"id": "s-cancel", "type": "canceled", "position": 4}]
    seen = []

    def linear(request):
        assert request.headers["Authorization"] == "lin_api_key"
        body = json.loads(request.content)
        seen.append(body["query"])
        if "issueCreate" in body["query"]:
            assert body["variables"]["input"]["teamId"] == "team-1"
            return httpx.Response(200, json={"data": {"issueCreate": {"success": True, "issue": {
                "id": "uuid-1", "identifier": "SEC-12", "url": "https://linear.app/acme/issue/SEC-12"}}}})
        if "issueUpdate" in body["query"]:
            issue["state"] = {"type": {s["id"]: s["type"] for s in states}[body["variables"]["input"]["stateId"]]}
            return httpx.Response(200, json={"data": {"issueUpdate": {"success": True}}})
        if "commentCreate" in body["query"]:
            return httpx.Response(200, json={"data": {"commentCreate": {"success": True}}})
        return httpx.Response(200, json={"data": {"issue": {**issue, "team": {"states": {"nodes": states}}}}})

    integration = {"kind": "linear_issue", "config": {"team_id": "team-1"}, "secrets": {"api_key": "lin_api_key"}}
    created = run(actions.run("linear_issue", integration["config"], integration["secrets"], {"title": "Phish"}, {},
                              http=client(linear)))
    assert created.ok and created.output["ticket"] == "SEC-12"
    assert run(sync.set_remote(integration, "SEC-12", "closed", "done in Logforge", client(linear)))
    assert issue["state"]["type"] == "completed" and any("commentCreate" in q for q in seen)
    assert run(sync.remote_state(integration, "SEC-12", client(linear))) == "closed"
    hook = {"type": "Issue", "action": "update", "data": {"identifier": "SEC-12", "state": {"type": "started"}}}
    assert sync.from_webhook("linear_issue", hook) == ("SEC-12", "open")
    assert sync.from_webhook("linear_issue", {"type": "Comment", "data": {}}) is None


def test_jsm_request_then_jira_issue_sync():
    calls = []

    def jira(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/rest/servicedeskapi/request":
            body = json.loads(request.content)
            assert body["serviceDeskId"] == "4" and body["requestTypeId"] == "29"
            return httpx.Response(201, json={"issueKey": "SD-31"})
        return httpx.Response(200, json={"fields": {"status": {"statusCategory": {"key": "done"}}}})

    integration = {"kind": "jsm_request", "secrets": {"api_token": "t"},
                   "config": {"base_url": "https://acme.atlassian.example", "email": "bot@acme.example",
                              "service_desk_id": 4, "request_type_id": 29}}
    created = run(actions.run("jsm_request", integration["config"], integration["secrets"], {"summary": "Phish"}, {},
                              http=client(jira)))
    assert created.ok and created.output["ticket"] == "SD-31"
    assert run(sync.remote_state(integration, "SD-31", client(jira))) == "closed"
    assert ("GET", "/rest/api/2/issue/SD-31") in calls
