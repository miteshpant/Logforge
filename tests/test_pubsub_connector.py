"""Google Cloud Pub/Sub connector (enterprise plan 2.1/2.2) against a fake
Pub/Sub API: Cloud Audit Log entries from a log sink, plain messages, and
acknowledging only after the events are queued."""

import asyncio
import base64
import json
import os
import sys
from datetime import datetime, timezone
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

from connectors.base import ConnectorError, Context  # noqa: E402
from connectors.gcp import PubSub  # noqa: E402
from connectors.runner import ConnectorRunner  # noqa: E402

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
SUB = "projects/acme-prod/subscriptions/logforge-audit"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
SA = json.dumps({"type": "service_account", "client_email": "lf@acme-prod.iam.gserviceaccount.com",
                 "private_key": KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                  serialization.NoEncryption()).decode(),
                 "token_uri": "https://oauth2.googleapis.com/token"})
AUDIT = {"logName": "projects/acme-prod/logs/cloudaudit.googleapis.com%2Factivity", "insertId": "i1",
         "timestamp": "2026-11-28T11:00:00.123456Z", "severity": "NOTICE",
         "resource": {"type": "gcs_bucket", "labels": {"project_id": "acme-prod", "bucket_name": "payroll"}},
         "protoPayload": {"@type": "type.googleapis.com/google.cloud.audit.AuditLog",
                          "serviceName": "storage.googleapis.com", "methodName": "storage.setIamPermissions",
                          "resourceName": "projects/_/buckets/payroll",
                          "authenticationInfo": {"principalEmail": "dana@acme.example"},
                          "requestMetadata": {"callerIp": "198.51.100.30"}}}
DENIED = {**AUDIT, "insertId": "i2", "severity": "ERROR",
          "protoPayload": {**AUDIT["protoPayload"], "methodName": "SetIamPolicy",
                           "status": {"code": 7, "message": "PERMISSION_DENIED"}}}


def b64(doc):
    return base64.b64encode(doc if isinstance(doc, bytes) else json.dumps(doc).encode()).decode()


@pytest.fixture(autouse=True)
def public_urls(monkeypatch):
    import integrations.actions as actions

    monkeypatch.setattr(actions, "check_url", lambda url: url)


class FakePubSub:
    def __init__(self, messages, refuse_pull=False):
        self.messages = [{"ackId": f"a{i}", "message": {"messageId": str(i), "publishTime": "2026-11-28T11:59:00Z", **m}}
                         for i, m in enumerate(messages)]
        self.acked, self.refuse_pull = [], refuse_pull

    def handler(self, request):
        if request.url.host == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            claims = jwt.decode(form["assertion"][0], KEY.public_key(), algorithms=["RS256"],
                                audience="https://oauth2.googleapis.com/token")
            assert claims["scope"] == "https://www.googleapis.com/auth/pubsub" and "sub" not in claims
            return httpx.Response(200, json={"access_token": "tok"})
        assert request.headers["Authorization"] == "Bearer tok"
        path = request.url.path
        assert path.startswith(f"/v1/{SUB}:")
        if path.endswith(":pull"):
            if self.refuse_pull:
                return httpx.Response(403, json={"error": {"message": "User not authorized to perform this action."}})
            assert json.loads(request.content)["maxMessages"] >= 1
            live = [m for m in self.messages if m["ackId"] not in self.acked]
            return httpx.Response(200, json={"receivedMessages": live} if live else {})
        if path.endswith(":acknowledge"):
            self.acked += json.loads(request.content)["ackIds"]
            return httpx.Response(200, json={})
        return httpx.Response(404)


def ctx(api, config=None):
    return Context(config={"subscription": SUB, **(config or {})}, secrets={"service_account_json": SA}, now=NOW,
                   http=httpx.AsyncClient(transport=httpx.MockTransport(api.handler)))


def run(coro):
    return asyncio.run(coro)


def test_audit_log_entries_and_plain_messages():
    api = FakePubSub([{"data": b64(AUDIT)}, {"data": b64(DENIED)},
                      {"data": b64({"ts": "2026-11-28T11:30:00Z", "message": "job done", "level": "INFO"}),
                       "attributes": {"env": "prod"}},
                      {"data": b64(b"plain text line")}])
    page = run(PubSub().fetch(ctx(api, {"service": "batch-jobs"}), {}))
    audit, denied, app, text = page.events
    assert (audit["service"], audit["user_id"], audit["src_ip"], audit["ts"], audit["level"]) == (
        "gcp_audit", "dana@acme.example", "198.51.100.30", "2026-11-28T11:00:00.123456Z", "info")
    assert audit["attrs"]["summary"] == "storage.setIamPermissions on storage.googleapis.com by dana@acme.example"
    assert json.loads(audit["msg"])["insertId"] == "i1"  # the raw entry, for the gcp pack
    assert audit["attrs"]["project_id"] == "acme-prod" and audit["attrs"]["pubsub_message_id"] == "0"
    assert denied["level"] == "error" and denied["attrs"]["outcome"] == "failure"
    assert denied["attrs"]["summary"].endswith("failed (PERMISSION_DENIED)")
    assert (app["service"], app["msg"], app["ts"]) == ("batch-jobs", "job done", "2026-11-28T11:30:00Z")
    assert app["attrs"]["pubsub_attributes"] == {"env": "prod"} and "kafka_topic" not in app["attrs"]
    assert text["msg"] == "plain text line" and text["ts"] == "2026-11-28T11:59:00Z"  # publish time
    assert api.acked == [] and page.more is False
    run(page.ack())
    assert api.acked == ["a0", "a1", "a2", "a3"]


def test_non_audit_log_entries():
    entry = {"logName": "projects/acme-prod/logs/stdout", "timestamp": "2026-11-28T11:00:00Z", "severity": "WARNING",
             "textPayload": "connection pool exhausted", "resource": {"type": "k8s_container", "labels": {"project_id": "acme-prod"}},
             "trace": "projects/acme-prod/traces/abc123"}
    e = PubSub.event({"data": b64(entry), "messageId": "9"}, "sub")
    assert (e["service"], e["level"], e["trace_id"]) == ("gcp_logging", "warn", "abc123")
    assert e["attrs"]["summary"] == "connection pool exhausted"


def test_the_runner_acknowledges_only_after_publishing():
    api = FakePubSub([{"data": b64(AUDIT)}])

    class Store:
        def write_state(self, *a):
            pass

    async def refuse(tenant, events):
        return False

    row = {"id": "c", "tenant_id": "t", "kind": "gcp_pubsub", "config": {"subscription": SUB},
           "secrets": {"service_account_json": SA}}
    http = httpx.AsyncClient(transport=httpx.MockTransport(api.handler))
    result = run(ConnectorRunner(Store(), publish=refuse, http=http).run(row, None, NOW))
    assert "could not be queued" in result["error"] and api.acked == []

    async def accept(tenant, events):
        return True

    result = run(ConnectorRunner(Store(), publish=accept, http=http).run(row, None, NOW))
    assert result["error"] is None and result["events"] == 1 and api.acked == ["a0"]


def test_errors_and_validation():
    with pytest.raises(ConnectorError, match="not authorized"):
        run(PubSub().fetch(ctx(FakePubSub([], refuse_pull=True)), {}))
    c = PubSub()
    with pytest.raises(ValueError, match="projects/PROJECT/subscriptions/NAME"):
        c.validate({"subscription": "logforge-audit"}, {"service_account_json": SA})
    with pytest.raises(ValueError, match="JSON file"):
        c.validate({"subscription": SUB}, {"service_account_json": "not json"})
    c.validate({"subscription": SUB}, {"service_account_json": SA})
