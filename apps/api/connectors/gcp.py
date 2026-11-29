"""
Google Cloud Pub/Sub (enterprise plan 2.1 receivers, 2.2 sources): GCP Cloud
Audit Logs and any other Cloud Logging entries routed to a topic by a log
sink, or any messages an application publishes.

Each fetch pulls up to MAX_MESSAGES from a subscription and returns their
events; the messages are acknowledged only once the broker holds them (the
page's `ack`). Until then Pub/Sub redelivers them after the subscription's
ack deadline (set it to 60 s or more), so a crash re-reads rather than
loses. No checkpoint: the subscription is the cursor.

A message that is a Cloud Logging LogEntry (a log sink's output) becomes one
event with its time, severity, resource and, for audit logs, the method,
principal and caller IP; the raw entry stays in msg for the gcp pack.
Anything else is read like a Kafka record (kafka_receiver.to_event):
log-shaped JSON keeps its fields, the rest is text.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any, Dict, List

from .base import Connector, ConnectorError, Context, Field_, Page, _get, _post

MAX_MESSAGES = 500
API = "https://pubsub.googleapis.com/v1"
SCOPE = "https://www.googleapis.com/auth/pubsub"
SEVERITY = {"DEFAULT": "info", "DEBUG": "debug", "INFO": "info", "NOTICE": "info", "WARNING": "warn",
            "ERROR": "error", "CRITICAL": "fatal", "ALERT": "fatal", "EMERGENCY": "fatal"}


async def google_token(ctx: Context, key_json: str, scope: str, subject: str = "") -> str:
    """An OAuth access token for a service account key (JWT bearer grant)."""
    import jwt

    from .base import post_form

    try:
        key = json.loads(key_json)
        assert key.get("client_email") and key.get("private_key")
    except (ValueError, AssertionError, AttributeError):
        raise ConnectorError("the service account key must be the JSON file Google gives you") from None
    token_uri = key.get("token_uri") or "https://oauth2.googleapis.com/token"
    now = int(time.time())
    claims = {"iss": key["client_email"], "scope": scope, "aud": token_uri, "iat": now, "exp": now + 3600}
    if subject:
        claims["sub"] = subject
    body = await post_form(ctx, token_uri, {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                            "assertion": jwt.encode(claims, key["private_key"], algorithm="RS256")})
    if not body.get("access_token"):
        raise ConnectorError("Google didn't return an access token")
    return body["access_token"]


def log_entry_event(entry: Dict[str, Any]) -> Dict[str, Any]:
    """A Cloud Logging LogEntry as an event (audit logs get who, what and from where)."""
    log_name = str(entry.get("logName") or "")
    audit = "cloudaudit.googleapis.com" in log_name
    proto = entry.get("protoPayload") if isinstance(entry.get("protoPayload"), dict) else {}
    method = proto.get("methodName")
    principal = _get(proto, "authenticationInfo.principalEmail") or ""
    status = _get(proto, "status.code")
    failed = bool(status) and status != 0
    level = SEVERITY.get(str(entry.get("severity") or "DEFAULT").upper(), "info")
    if failed and level == "info":
        level = "warn"
    resource_type = _get(entry, "resource.type")
    if audit:
        summary = f"{method or 'call'} on {proto.get('serviceName') or resource_type} by {principal or 'unknown'}" \
                  + (f" failed ({_get(proto, 'status.message') or status})" if failed else "")
    else:
        text = entry.get("textPayload") or _get(entry, "jsonPayload.message") or _get(entry, "jsonPayload.msg") or ""
        summary = str(text)[:300] or log_name.rsplit("/", 1)[-1]
    return {
        "ts": entry.get("timestamp") or entry.get("receiveTimestamp"),
        "service": "gcp_audit" if audit else "gcp_logging",
        "host": _get(entry, "resource.labels.instance_id") or _get(entry, "resource.labels.project_id") or "gcp",
        "level": level,
        "msg": json.dumps(entry, separators=(",", ":"), default=str),  # the raw entry, for the gcp pack
        "user_id": principal, "src_ip": _get(proto, "requestMetadata.callerIp") or "",
        "trace_id": str(entry.get("trace") or "").rsplit("/", 1)[-1],
        "attrs": {"source": "gcp_pubsub", "log_name": log_name, "resource_type": resource_type,
                  "project_id": _get(entry, "resource.labels.project_id"), "insert_id": entry.get("insertId"),
                  "method": method, "service_name": proto.get("serviceName"),
                  "resource_name": proto.get("resourceName"), "outcome": "failure" if failed else "success",
                  "summary": summary},
    }


class PubSub(Connector):
    kind, title, service = "gcp_pubsub", "Google Cloud Pub/Sub", "gcp_logging"
    description = ("GCP Cloud Audit Logs and other Cloud Logging entries sent to Pub/Sub by a log sink, or any "
                   "messages on a Pub/Sub subscription.")
    fields = [
        Field_("subscription", "Subscription", help="projects/PROJECT/subscriptions/NAME (a pull subscription)."),
        Field_("service_account_json", "Service account key (JSON)", secret=True,
               help="With roles/pubsub.subscriber on the subscription."),
        Field_("service", "Service", required=False, default="",
               help="For messages that aren't log entries. Default: the subscription's name."),
    ]

    def validate(self, config, secrets) -> None:
        super().validate(config, secrets)
        parts = str(config.get("subscription") or "").split("/")
        if len(parts) != 4 or parts[0] != "projects" or parts[2] != "subscriptions" or not all(parts):
            raise ValueError("Pub/Sub: subscription must look like projects/PROJECT/subscriptions/NAME")
        try:
            json.loads(secrets.get("service_account_json") or "")
        except ValueError:
            raise ValueError("Pub/Sub: the service account key must be the JSON file Google gives you") from None

    async def fetch(self, ctx: Context, checkpoint: Dict[str, Any]) -> Page:
        subscription = ctx.config["subscription"]
        headers = {"Authorization": f"Bearer {await google_token(ctx, ctx.secrets['service_account_json'], SCOPE)}"}
        response = await _post(ctx, f"{API}/{subscription}:pull", json={"maxMessages": MAX_MESSAGES}, headers=headers)
        if response.status_code >= 400:
            raise ConnectorError(f"Pub/Sub pull refused (HTTP {response.status_code}): {response.text[:200]}")
        received = (response.json() or {}).get("receivedMessages") or []
        name = subscription.rsplit("/", 1)[-1]
        events: List[Dict[str, Any]] = [self.event(m.get("message") or {}, name, ctx.config.get("service") or "")
                                        for m in received]
        ack_ids = [m["ackId"] for m in received if m.get("ackId")]

        async def ack() -> None:
            for i in range(0, len(ack_ids), 1000):
                r = await _post(ctx, f"{API}/{subscription}:acknowledge", json={"ackIds": ack_ids[i:i + 1000]},
                                headers=headers)
                if r.status_code >= 400:
                    raise ConnectorError(f"Pub/Sub acknowledge refused (HTTP {r.status_code})")

        return Page(events, {}, more=len(received) >= MAX_MESSAGES, ack=ack if ack_ids else None)

    @staticmethod
    def event(message: Dict[str, Any], subscription: str, service: str = "") -> Dict[str, Any]:
        from kafka_receiver import to_event

        try:
            data = base64.b64decode(message.get("data") or "")
        except ValueError:
            data = b""
        try:
            doc = json.loads(data)
        except ValueError:
            doc = None
        if isinstance(doc, dict) and doc.get("logName") and any(
                k in doc for k in ("protoPayload", "jsonPayload", "textPayload")):
            event = log_entry_event(doc)
        else:
            event = to_event(subscription, 0, 0, data, None, service=service or subscription)
            for k in ("kafka_topic", "kafka_partition", "kafka_offset"):
                event["attrs"].pop(k, None)
            event["ts"] = event.get("ts") or message.get("publishTime")
            event["host"] = "pubsub" if event.get("host") == "kafka" else event["host"]
            event["attrs"]["source"] = "gcp_pubsub"
            if message.get("attributes"):
                event["attrs"]["pubsub_attributes"] = message["attributes"]
        event["attrs"]["pubsub_message_id"] = message.get("messageId")
        return event
