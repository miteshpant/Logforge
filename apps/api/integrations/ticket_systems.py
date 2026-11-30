"""
More ticket systems (enterprise plan Phase 4, docs/response.md#tickets): ServiceNow, Linear and
Jira Service Management, created by a playbook step and synced with the case like Jira and GitHub
(integrations/sync.py asks SYSTEMS for their state, close/reopen and webhooks).

| Kind | Creates | Closed when | Webhook body |
|---|---|---|---|
| servicenow_incident | an incident (number INC..., sys_id) | state Resolved (6), Closed (7) or Canceled (8) | {"number", "state"} from a business rule |
| linear_issue | an issue in a team (identifier SEC-12) | its state type is completed or canceled | Linear's Issue webhook |
| jsm_request | a customer request (issue key) | its status category is done | Jira's issue webhook |
"""

from __future__ import annotations

import base64
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Tuple

import httpx

from . import actions

CLOSED_SNOW = {"6", "7", "8"}


# -- ServiceNow ----------------------------------------------------------------------------------

def _snow(config, secrets) -> Tuple[str, Dict[str, str]]:
    base = str(config["instance_url"]).rstrip("/")
    if not secrets.get("oauth_token") and not (config.get("username") and secrets.get("password")):
        raise actions.ActionError("ServiceNow needs username and password, or an oauth_token")
    if secrets.get("oauth_token"):
        auth = f"Bearer {secrets['oauth_token']}"
    else:
        auth = "Basic " + base64.b64encode(f"{config['username']}:{secrets['password']}".encode()).decode()
    return base, {"Authorization": auth, "Accept": "application/json", "Content-Type": "application/json"}


async def _snow_create(config, secrets, inputs, http):
    base, headers = _snow(config, secrets)
    body = {"short_description": str(inputs.get("summary", ""))[:160], "description": inputs.get("description", ""),
            "urgency": str(inputs.get("urgency") or config.get("urgency") or "2"),
            "impact": str(inputs.get("impact") or config.get("impact") or "2"),
            "category": config.get("category") or "security"}
    if config.get("assignment_group"):
        body["assignment_group"] = config["assignment_group"]
    response, error = await actions._send(http, "POST", f"{base}/api/now/table/incident", json=body, headers=headers)
    output = {}
    if response is not None and not error:
        result = response.json().get("result") or {}
        output = {"ticket": result.get("number"), "sys_id": result.get("sys_id"), "system": "servicenow",
                  "url": f"{base}/nav_to.do?uri=incident.do?sys_id={result.get('sys_id')}"}
    return actions._result(response, error, output)


async def _snow_record(integration, ticket: str, http) -> Optional[Dict[str, Any]]:
    base, headers = _snow(integration["config"], integration.get("secrets") or {})
    response, error = await actions._send(http, "GET", f"{base}/api/now/table/incident", headers=headers,
                                          params={"sysparm_query": f"number={ticket}", "sysparm_fields": "sys_id,state",
                                                  "sysparm_limit": "1"})
    rows = [] if error else (response.json().get("result") or [])
    return rows[0] if rows else None


async def _snow_state(integration, ticket, http) -> Optional[str]:
    record = await _snow_record(integration, ticket, http)
    return None if record is None else ("closed" if str(record.get("state")) in CLOSED_SNOW else "open")


async def _snow_set(integration, ticket, state, comment, http) -> bool:
    record = await _snow_record(integration, ticket, http)
    if record is None:
        return False
    base, headers = _snow(integration["config"], integration.get("secrets") or {})
    body: Dict[str, Any] = ({"state": "6", "close_code": "Solved (Permanently)", "close_notes": comment or "Resolved in Logforge"}
                            if state == "closed" else {"state": "2"})
    if comment:
        body["work_notes"] = comment
    _, error = await actions._send(http, "PATCH", f"{base}/api/now/table/incident/{record['sys_id']}", json=body,
                                   headers=headers)
    return not error


def _snow_webhook(payload: Mapping[str, Any]) -> Optional[Tuple[str, str]]:
    number = payload.get("number")
    if not number:
        return None
    return str(number), ("closed" if str(payload.get("state")) in CLOSED_SNOW else "open")


# -- Linear (GraphQL, API key) ----------------------------------------------------------------------

LINEAR = "https://api.linear.app/graphql"


async def _linear(http, secrets, query: str, variables: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    response, error = await actions._send(http, "POST", LINEAR, json={"query": query, "variables": variables},
                                          headers={"Authorization": secrets["api_key"], "Content-Type": "application/json"})
    if error:
        return None, error
    body = response.json()
    if body.get("errors"):
        return None, f"Linear: {body['errors'][0].get('message')}"
    return body.get("data") or {}, ""


async def _linear_create(config, secrets, inputs, http):
    data, error = await _linear(http, secrets, "mutation($input: IssueCreateInput!) { issueCreate(input: $input) "
                                "{ success issue { id identifier url } } }",
                                {"input": {"teamId": config["team_id"], "title": str(inputs.get("title", ""))[:250],
                                           "description": inputs.get("description", ""),
                                           "priority": int(inputs.get("priority") or 2)}})
    issue = ((data or {}).get("issueCreate") or {}).get("issue") or {}
    output = {"ticket": issue.get("identifier"), "id": issue.get("id"), "url": issue.get("url"), "system": "linear"}
    return actions.ActionResult(not error and bool(issue), output=output if issue else {},
                                error=error or ("" if issue else "Linear created no issue"))


async def _linear_issue(integration, ticket, http) -> Optional[Dict[str, Any]]:
    data, error = await _linear(http, integration.get("secrets") or {},
                                "query($id: String!) { issue(id: $id) { id state { type } team { states { nodes "
                                "{ id type position } } } } }", {"id": ticket})
    return None if error else (data or {}).get("issue")


async def _linear_state(integration, ticket, http) -> Optional[str]:
    issue = await _linear_issue(integration, ticket, http)
    if issue is None:
        return None
    return "closed" if (issue.get("state") or {}).get("type") in ("completed", "canceled") else "open"


async def _linear_set(integration, ticket, state, comment, http) -> bool:
    issue = await _linear_issue(integration, ticket, http)
    if issue is None:
        return False
    wanted = ("completed",) if state == "closed" else ("unstarted", "started", "backlog")
    states = sorted((s for s in ((issue.get("team") or {}).get("states") or {}).get("nodes", [])
                     if s.get("type") in wanted), key=lambda s: (wanted.index(s["type"]), s.get("position", 0)))
    if not states:
        return False
    secrets = integration.get("secrets") or {}
    _, error = await _linear(http, secrets, "mutation($id: String!, $input: IssueUpdateInput!) { issueUpdate(id: $id, "
                             "input: $input) { success } }", {"id": issue["id"], "input": {"stateId": states[0]["id"]}})
    if not error and comment:
        await _linear(http, secrets, "mutation($input: CommentCreateInput!) { commentCreate(input: $input) { success } }",
                      {"input": {"issueId": issue["id"], "body": comment}})
    return not error


def _linear_webhook(payload: Mapping[str, Any]) -> Optional[Tuple[str, str]]:
    if payload.get("type") != "Issue":
        return None
    data = payload.get("data") or {}
    if not data.get("identifier"):
        return None
    return data["identifier"], ("closed" if (data.get("state") or {}).get("type") in ("completed", "canceled") else "open")


# -- Jira Service Management (a request is a Jira issue) ------------------------------------------------

async def _jsm_create(config, secrets, inputs, http):
    base = config["base_url"].rstrip("/")
    body = {"serviceDeskId": str(config["service_desk_id"]), "requestTypeId": str(config["request_type_id"]),
            "requestFieldValues": {"summary": str(inputs.get("summary", ""))[:250],
                                   "description": inputs.get("description", "")}}
    if config.get("raise_on_behalf_of"):
        body["raiseOnBehalfOf"] = config["raise_on_behalf_of"]
    response, error = await actions._send(http, "POST", f"{base}/rest/servicedeskapi/request", json=body,
                                          headers={**actions._jira_auth(config, secrets), "Content-Type": "application/json"})
    output = {}
    if response is not None and not error:
        key = response.json().get("issueKey")
        output = {"ticket": key, "url": f"{base}/browse/{key}", "system": "jsm"}
    return actions._result(response, error, output)


def _as_jira(integration):
    return {**integration, "kind": "jira_issue"}


async def _jsm_state(integration, ticket, http):
    from . import sync

    return await sync.remote_state(_as_jira(integration), ticket, http)


async def _jsm_set(integration, ticket, state, comment, http):
    from . import sync

    return await sync.set_remote(_as_jira(integration), ticket, state, comment, http)


def _jsm_webhook(payload):
    from . import sync

    return sync.from_webhook("jira_issue", payload)


StateFn = Callable[[Dict[str, Any], str, httpx.AsyncClient], Awaitable[Optional[str]]]
SetFn = Callable[[Dict[str, Any], str, str, str, httpx.AsyncClient], Awaitable[bool]]
SYSTEMS: Dict[str, Tuple[StateFn, SetFn, Callable[[Mapping[str, Any]], Optional[Tuple[str, str]]]]] = {
    "servicenow_incident": (_snow_state, _snow_set, _snow_webhook),
    "linear_issue": (_linear_state, _linear_set, _linear_webhook),
    "jsm_request": (_jsm_state, _jsm_set, _jsm_webhook),
}

for kind in (
    actions.Kind("servicenow_incident", "ServiceNow", ("instance_url",), (),
                 ("summary", "description", "urgency", "impact"), _snow_create, ticket=True),
    actions.Kind("linear_issue", "Linear", ("team_id",), ("api_key",), ("title", "description", "priority"),
                 _linear_create, ticket=True),
    actions.Kind("jsm_request", "Jira Service Management", ("base_url", "email", "service_desk_id", "request_type_id"),
                 ("api_token",), ("summary", "description"), _jsm_create, ticket=True),
):
    actions.KINDS[kind.name] = kind
actions.SECRET_KEYS |= {"oauth_token"}
