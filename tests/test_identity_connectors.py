"""Entra ID and Google Workspace connectors (enterprise plan 2.2) against
fakes of Microsoft Graph and the Google Reports API, and the time-window
reading they share."""

import asyncio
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

from connectors import window  # noqa: E402
from connectors.base import ConnectorError, Context  # noqa: E402
from connectors.identity import EntraId, GoogleWorkspace  # noqa: E402

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def run(coro):
    return asyncio.run(coro)


def ctx(handler, config, secrets):
    return Context(config=config, secrets=secrets, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), now=NOW)


# -- the window -------------------------------------------------------------

def test_timestamps_compare_as_times_not_text():
    assert window.parse_ts("2026-11-28T10:00:00Z") < window.parse_ts("2026-11-28T10:00:00.1234567Z")
    assert "2026-11-28T10:00:00Z" > "2026-11-28T10:00:00.123Z"  # why: as text it's the other way round


def test_window_follows_pages_then_moves_and_skips_the_boundary():
    ts = lambda i: i["t"]  # noqa: E731
    key = lambda i: i["id"]  # noqa: E731
    start = {"since": "2026-11-28T10:00:00Z"}
    page1 = [{"id": "a", "t": "2026-11-28T10:05:00Z"}, {"id": "b", "t": "2026-11-28T10:01:00Z"}]
    fresh, state = window.step(start, page1, ts, key, "tok2")
    assert [i["id"] for i in fresh] == ["a", "b"] and state["next"] == "tok2" and state["since"].startswith("2026-11-28T10:00:00")
    page2 = [{"id": "c", "t": "2026-11-28T10:05:00.000Z"}]
    fresh, state = window.step(state, page2, ts, key, None)
    assert [i["id"] for i in fresh] == ["c"] and "next" not in state
    assert window.parse_ts(state["since"]) == window.parse_ts("2026-11-28T10:05:00Z") and state["seen"] == ["a", "c"]
    again = [{"id": "a", "t": "2026-11-28T10:05:00Z"}, {"id": "c", "t": "2026-11-28T10:05:00Z"},
             {"id": "d", "t": "2026-11-28T10:06:00Z"}]
    fresh, state = window.step(state, again, ts, key, None)
    assert [i["id"] for i in fresh] == ["d"]


# -- Entra ID ------------------------------------------------------------------

SIGN_INS = [
    {"id": "s1", "createdDateTime": "2026-11-28T11:00:00Z", "userPrincipalName": "dana@acme.example",
     "appDisplayName": "Office 365", "ipAddress": "198.51.100.4", "status": {"errorCode": 0},
     "location": {"countryOrRegion": "DE"}, "clientAppUsed": "Browser"},
    {"id": "s2", "createdDateTime": "2026-11-28T11:01:00.1234567Z", "userPrincipalName": "dana@acme.example",
     "appDisplayName": "Azure Portal", "ipAddress": "203.0.113.9",
     "status": {"errorCode": 50126, "failureReason": "Invalid username or password."}, "location": {"countryOrRegion": "RU"}},
]
AUDITS = [{"id": "d1", "activityDateTime": "2026-11-28T11:30:00Z", "activityDisplayName": "Add member to role",
           "category": "RoleManagement", "result": "success",
           "initiatedBy": {"user": {"userPrincipalName": "admin@acme.example", "ipAddress": "198.51.100.1"}},
           "targetResources": [{"userPrincipalName": "eve@acme.example"}]}]


def graph(calls):
    def handler(request):
        calls.append(request)
        if request.url.host == "login.microsoftonline.com":
            form = parse_qs(request.content.decode())
            assert request.url.path == "/dir-1/oauth2/v2.0/token"
            assert form["client_secret"] == ["s3cret"] and form["scope"] == ["https://graph.microsoft.com/.default"]
            return httpx.Response(200, json={"access_token": "graph-token", "expires_in": 3599})
        assert request.headers["Authorization"] == "Bearer graph-token"
        if request.url.path.endswith("/signIns"):
            if "skiptoken" in str(request.url):
                return httpx.Response(200, json={"value": [SIGN_INS[1]]})
            assert request.url.params["$filter"].startswith("createdDateTime ge 2026-11-27T12:00:00")
            return httpx.Response(200, json={"value": [SIGN_INS[0]], "@odata.nextLink":
                                             "https://graph.microsoft.com/v1.0/auditLogs/signIns?$skiptoken=x"})
        return httpx.Response(200, json={"value": AUDITS})
    return handler


CONFIG = {"directory_id": "dir-1", "client_id": "app-1"}


def test_entra_reads_both_streams_and_pages():
    calls = []
    c = ctx(graph(calls), CONFIG, {"client_secret": "s3cret"})
    p1 = run(EntraId().fetch(c, {}))
    assert p1.more and len(p1.events) == 2
    signin, audit = p1.events
    assert (signin["user_id"], signin["attrs"]["outcome"], signin["attrs"]["country"]) == ("dana@acme.example", "success", "DE")
    assert audit["attrs"]["summary"] == "Add member to role by admin@acme.example on eve@acme.example"
    assert p1.checkpoint["signIns"]["next"].endswith("$skiptoken=x")
    p2 = run(EntraId().fetch(c, p1.checkpoint))
    failed = [e for e in p2.events if e["attrs"]["event_type"] == "signIn"]
    assert len(failed) == 1 and failed[0]["attrs"]["outcome"] == "failure" and failed[0]["level"] == "warn"
    assert "Invalid username or password" in failed[0]["attrs"]["summary"]
    assert "next" not in p2.checkpoint["signIns"]
    # The audit stream already had its one event: not again.
    assert [e for e in p2.events if e["attrs"]["event_type"] == "directoryAudit"] == []


def test_entra_refused_credentials_say_why():
    def handler(request):
        return httpx.Response(401, json={"error": "invalid_client", "error_description": "AADSTS7000215: Invalid client secret"})

    with pytest.raises(ConnectorError, match="AADSTS7000215"):
        run(EntraId().fetch(ctx(handler, CONFIG, {"client_secret": "bad"}), {}))


def test_entra_does_not_follow_next_links_off_graph():
    calls = []
    c = ctx(graph(calls), {**CONFIG, "streams": "signIns"}, {"client_secret": "s3cret"})
    with pytest.raises(ConnectorError, match="another host"):
        run(EntraId().fetch(c, {"signIns": {"since": "2026-11-28T00:00:00Z", "next": "https://evil.example/x"}}))


# -- Google Workspace ------------------------------------------------------------

@pytest.fixture(scope="module")
def service_account():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return {"client_email": "logforge@acme.iam.gserviceaccount.com", "private_key": pem,
            "token_uri": "https://oauth2.googleapis.com/token"}, key.public_key()


def test_google_signs_its_own_token_and_reads_login_activity(service_account):
    sa, public = service_account
    seen = {}

    def handler(request):
        if request.url.host == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            claims = jwt.decode(form["assertion"][0], public, algorithms=["RS256"], audience=sa["token_uri"])
            seen["claims"] = claims
            return httpx.Response(200, json={"access_token": "g-token"})
        assert request.headers["Authorization"] == "Bearer g-token"
        app = request.url.path.rsplit("/", 1)[-1]
        if app == "login":
            return httpx.Response(200, json={"items": [
                {"id": {"time": "2026-11-28T11:00:00.000Z", "uniqueQualifier": "1"}, "actor": {"email": "dana@acme.example"},
                 "ipAddress": "203.0.113.5", "events": [{"name": "login_failure",
                                                          "parameters": [{"name": "login_type", "value": "google_password"}]}]},
                {"id": {"time": "2026-11-28T11:02:00.000Z", "uniqueQualifier": "2"}, "actor": {"email": "dana@acme.example"},
                 "ipAddress": "203.0.113.5", "events": [{"name": "login_success"}]}]})
        return httpx.Response(200, json={})  # admin: nothing

    c = ctx(handler, {"admin_email": "admin@acme.example"}, {"service_account_json": json.dumps(sa)})
    page = run(GoogleWorkspace().fetch(c, {}))
    assert seen["claims"]["sub"] == "admin@acme.example" and seen["claims"]["iss"] == sa["client_email"]
    assert seen["claims"]["scope"].endswith("admin.reports.audit.readonly")
    assert [e["attrs"]["outcome"] for e in page.events] == ["failure", "success"]
    assert page.events[0]["attrs"]["parameters"] == {"login_type": "google_password"}
    assert window.parse_ts(page.checkpoint["login"]["since"]) == window.parse_ts("2026-11-28T11:02:00Z")
    assert set(page.checkpoint) == {"login", "admin"}


def test_google_key_must_be_the_json_file():
    with pytest.raises(ValueError, match="JSON file"):
        GoogleWorkspace().validate({"admin_email": "a@b"}, {"service_account_json": "not json"})
