"""
Approving playbook steps from Slack and Teams (enterprise plan Phase 4, docs/response.md#approving-from-chat).

An approval step with `notify: [<Slack or Teams integration>]` is posted
there when the run reaches it:

- **Slack**: the prompt with Approve and Reject buttons. A click comes back
  to POST /v1/hooks/{tenant}/{integration}/slack (the Slack app's
  Interactivity Request URL). The request must carry a valid Slack signature
  (the integration's signing_secret, less than 5 minutes old); the clicking
  Slack user is looked up (users.info with the bot_token) and their e-mail
  must belong to a Logforge user of the tenant holding one of the step's
  approver roles, the same check as in Logforge. The decision is recorded
  with that user's e-mail and "via Slack".
- **Teams**: an Adaptive Card whose buttons open the run in Logforge
  (?run=<id>), where the person signs in and decides. Teams incoming
  webhooks cannot call back with an identity Logforge could check, so the
  decision is always made in Logforge.

Posting a request never decides anything, and a failed post leaves the step
waiting (it can still be approved in Logforge).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs

import httpx

from integrations import actions

MAX_AGE_SECONDS = 300


def public_url() -> str:
    return os.getenv("LOGFORGE_PUBLIC_URL", "http://localhost:3000").rstrip("/")


def slack_blocks(run, step: Dict[str, Any]) -> List[Dict[str, Any]]:
    value = json.dumps({"tenant": run.tenant_id, "run": run.id, "step": step["id"]})
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*Approval needed* · {run.playbook_name}\n{step['prompt']}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": f"Approvers: {', '.join(step.get('approvers') or [])}"
                                                                     f" · expires {step.get('deadline', '')[:16]}"}]},
        {"type": "actions", "elements": [
            {"type": "button", "action_id": "logforge_approve", "style": "primary", "value": value,
             "text": {"type": "plain_text", "text": "Approve"}},
            {"type": "button", "action_id": "logforge_reject", "style": "danger", "value": value,
             "text": {"type": "plain_text", "text": "Reject"}},
            {"type": "button", "action_id": "logforge_open", "url": f"{public_url()}/security/playbooks?run={run.id}",
             "text": {"type": "plain_text", "text": "Open in Logforge"}}]},
    ]


def teams_card(run, step: Dict[str, Any]) -> Dict[str, Any]:
    link = f"{public_url()}/security/playbooks?run={run.id}"
    return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": {
        "type": "AdaptiveCard", "version": "1.4", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "body": [{"type": "TextBlock", "weight": "Bolder", "text": f"Approval needed · {run.playbook_name}"},
                 {"type": "TextBlock", "wrap": True, "text": step["prompt"]},
                 {"type": "TextBlock", "isSubtle": True, "wrap": True,
                  "text": f"Approvers: {', '.join(step.get('approvers') or [])}. Decide in Logforge (sign-in needed)."}],
        "actions": [{"type": "Action.OpenUrl", "title": "Review and decide", "url": link}]}}]}


async def notify(run, integrations: Dict[str, Dict[str, Any]], http: httpx.AsyncClient) -> List[str]:
    """Post the waiting step's approval request to its notify integrations, once. Returns where it was posted."""
    step = run.waiting_step()
    if step is None or not step.get("notify") or step.get("notified"):
        return []
    posted, errors = [], {}
    for name in step["notify"]:
        integration = integrations.get(name)
        if integration is None or integration["kind"] not in ("slack", "teams"):
            errors[name] = "not a Slack or Teams integration"
            continue
        webhook = (integration.get("secrets") or {}).get("webhook_url", "")
        body = ({"text": f"Approval needed: {step['prompt']}", "blocks": slack_blocks(run, step)}
                if integration["kind"] == "slack" else teams_card(run, step))
        try:
            response, error = await actions._send(http, "POST", webhook, json=body)
        except actions.ActionError as e:
            error = str(e)
        if error:
            errors[name] = error
        else:
            posted.append(name)
    step["notified"] = {"to": posted, "errors": errors, "at": time.time()}
    return posted


# -- the Slack callback ------------------------------------------------------------------------------

def verify_slack(headers: Dict[str, str], body: bytes, signing_secret: str, now: Optional[float] = None) -> bool:
    timestamp = headers.get("x-slack-request-timestamp", "")
    signature = headers.get("x-slack-signature", "")
    if not signing_secret or not timestamp.isdigit() or not signature.startswith("v0="):
        return False
    if abs((now or time.time()) - int(timestamp)) > MAX_AGE_SECONDS:
        return False
    expected = "v0=" + hmac.new(signing_secret.encode(), f"v0:{timestamp}:".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def parse_click(body: bytes) -> Tuple[str, Dict[str, Any], str]:
    """(decision, {tenant, run, step}, slack user id) from an interactivity payload."""
    payload = json.loads((parse_qs(body.decode()).get("payload") or ["{}"])[0])
    action = (payload.get("actions") or [{}])[0]
    decision = {"logforge_approve": "approve", "logforge_reject": "reject"}.get(action.get("action_id", ""))
    if decision is None:
        raise ValueError("not an approval button")
    return decision, json.loads(action.get("value") or "{}"), str((payload.get("user") or {}).get("id") or "")


async def slack_email(http: httpx.AsyncClient, bot_token: str, slack_user: str) -> str:
    response = await http.get("https://slack.com/api/users.info", params={"user": slack_user},
                              headers={"Authorization": f"Bearer {bot_token}"}, timeout=10)
    body = response.json() if response.status_code == 200 else {}
    email = ((body.get("user") or {}).get("profile") or {}).get("email") if body.get("ok") else None
    if not email:
        raise PermissionError("Slack did not give this user's e-mail (the bot needs users:read.email)")
    return str(email).lower()
