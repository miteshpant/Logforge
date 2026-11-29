"""Microsoft 365 unified audit log connector (enterprise plan 2.2) against a
fake Office 365 Management Activity API: subscriptions, content listing with
NextPageUri, blobs, and the checkpoint that ingests each blob once."""

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

from connectors import m365, window  # noqa: E402
from connectors.base import ConnectorError, Context  # noqa: E402
from connectors.m365 import Microsoft365, _ip  # noqa: E402

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
API = "https://manage.office.com"
FEED = f"{API}/api/v1.0/dir-1/activity/feed"
CONFIG = {"directory_id": "dir-1", "client_id": "app-1", "content_types": "Audit.AzureActiveDirectory,Audit.Exchange"}
SECRETS = {"client_secret": "s3cret"}


@pytest.fixture(autouse=True)
def public_urls(monkeypatch):
    import integrations.actions as actions

    monkeypatch.setattr(actions, "check_url", lambda url: url)


def record(i, op="UserLoggedIn", workload="AzureActiveDirectory", status="Succeeded", **extra):
    return {"Id": f"r{i}", "CreationTime": "2026-11-28T11:00:0%d" % (i % 10), "Operation": op, "Workload": workload,
            "RecordType": 15, "UserId": "dana@acme.example", "ClientIP": "198.51.100.4:51000",
            "ResultStatus": status, "OrganizationId": "org-1", **extra}


class FakeApi:
    """Blobs per content type, each with a creation time and its records."""

    def __init__(self, blobs, page_size=2):
        self.blobs, self.page_size = blobs, page_size
        self.subscribed, self.listings, self.reads, self.tokens = set(), [], [], []

    def handler(self, request):
        url = request.url
        if url.host == "login.microsoftonline.com":
            form = parse_qs(request.content.decode())
            assert url.path == "/dir-1/oauth2/v2.0/token" and form["scope"] == [f"{API}/.default"]
            assert form["client_secret"] == ["s3cret"]
            self.tokens.append(1)
            return httpx.Response(200, json={"access_token": "tok"})
        assert request.headers["Authorization"] == "Bearer tok"
        ctype = url.params.get("contentType")
        if url.path.endswith("/subscriptions/start"):
            if ctype in self.subscribed:
                return httpx.Response(400, json={"error": {"code": "AF20024",
                                                           "message": "The subscription is already enabled."}})
            self.subscribed.add(ctype)
            return httpx.Response(200, json={"contentType": ctype, "status": "enabled"})
        if url.path.endswith("/subscriptions/content"):
            start = window.parse_ts(url.params.get("startTime") or url.params["s"])
            end = window.parse_ts(url.params.get("endTime") or url.params["e"])
            assert end - start <= timedelta(hours=24) and start >= NOW - timedelta(days=7)
            self.listings.append((ctype, start, end))
            offset = int(url.params.get("page", 0))
            matching = [b for b in self.blobs.get(ctype, []) if start <= window.parse_ts(b["created"]) < end]
            chunk = matching[offset:offset + self.page_size]
            headers = {}
            if offset + self.page_size < len(matching):
                headers["NextPageUri"] = (f"{FEED}/subscriptions/content?contentType={ctype}&s={url.params.get('startTime') or url.params['s']}"
                                          f"&e={url.params.get('endTime') or url.params['e']}&page={offset + self.page_size}")
            return httpx.Response(200, headers=headers, json=[
                {"contentType": ctype, "contentId": b["id"], "contentCreated": b["created"],
                 "contentUri": f"{FEED}/audit/{b['id']}"} for b in chunk])
        if "/audit/" in url.path:
            blob_id = url.path.rsplit("/", 1)[1]
            self.reads.append(blob_id)
            for blobs in self.blobs.values():
                for b in blobs:
                    if b["id"] == blob_id:
                        return httpx.Response(200, json=b["records"])
        return httpx.Response(404)


def ctx(api, now=NOW, config=None):
    return Context(config=config or CONFIG, secrets=SECRETS, now=now,
                   http=httpx.AsyncClient(transport=httpx.MockTransport(api.handler)))


def run(coro):
    return asyncio.run(coro)


def test_first_run_subscribes_reads_blobs_and_maps_records():
    api = FakeApi({
        "Audit.AzureActiveDirectory": [
            {"id": "b1", "created": "2026-11-28T11:10:00.000Z", "records": [record(1), record(2, status="Failed")]}],
        "Audit.Exchange": [
            {"id": "b2", "created": "2026-11-28T11:20:00.000Z", "records": [
                record(3, op="New-InboxRule", workload="Exchange", ObjectId="dana@acme.example\\Forward all",
                       ClientIP="[2001:db8::1]:443")]}],
    })
    page = run(Microsoft365().fetch(ctx(api), {}))
    assert api.subscribed == {"Audit.AzureActiveDirectory", "Audit.Exchange"}
    assert [e["attrs"]["record_id"] for e in page.events] == ["r1", "r2", "r3"]
    ok, failed, rule = page.events
    assert ok["service"] == "m365" and ok["ts"] == "2026-11-28T11:00:01Z" and ok["src_ip"] == "198.51.100.4"
    assert json.loads(ok["msg"])["Operation"] == "UserLoggedIn"  # the raw record, for the m365 pack
    assert failed["level"] == "warn" and failed["attrs"]["summary"].endswith("(Failed)")
    assert rule["host"] == "m365-exchange" and rule["src_ip"] == "2001:db8::1"
    assert rule["attrs"]["summary"] == "New-InboxRule by dana@acme.example on dana@acme.example\\Forward all"
    # One day of history on the first run, read as a 24-hour range ending now.
    assert {(s, e) for _, s, e in api.listings} == {(NOW - timedelta(days=1), NOW)}
    # Caught up: the range starts from the newest blob next time, keeping its id.
    state = page.checkpoint["Audit.AzureActiveDirectory"]
    assert window.parse_ts(state["since"]) == window.parse_ts("2026-11-28T11:10:00Z") and state["done"] == ["b1"]
    assert page.more is False


def test_each_blob_is_ingested_once_across_runs():
    blobs = {"Audit.AzureActiveDirectory": [
        {"id": "b1", "created": "2026-11-28T11:10:00.000Z", "records": [record(1)]}]}
    api = FakeApi(blobs)
    first = run(Microsoft365().fetch(ctx(api), {}))
    blobs["Audit.AzureActiveDirectory"].append(
        {"id": "b2", "created": "2026-11-28T11:50:00.000Z", "records": [record(2)]})
    second = run(Microsoft365().fetch(ctx(api, NOW + timedelta(minutes=5)), first.checkpoint))
    assert [e["attrs"]["record_id"] for e in second.events] == ["r2"]
    third = run(Microsoft365().fetch(ctx(api, NOW + timedelta(minutes=10)), second.checkpoint))
    assert third.events == [] and api.reads == ["b1", "b2"]
    assert len(api.subscribed) == 2 and len(api.tokens) == 3  # subscribed once; a token per run


def test_many_blobs_are_read_a_few_per_fetch_following_next_pages(monkeypatch):
    monkeypatch.setattr(m365, "BLOBS_PER_FETCH", 3)
    blobs = {"Audit.AzureActiveDirectory": [
        {"id": f"b{i:02d}", "created": f"2026-11-28T10:{i:02d}:00.000Z", "records": [record(i)]} for i in range(7)]}
    api = FakeApi(blobs, page_size=2)  # four listing pages
    config = {**CONFIG, "content_types": "Audit.AzureActiveDirectory"}
    seen, checkpoint, more, runs = [], {}, True, 0
    while more:
        page = run(Microsoft365().fetch(ctx(api, config=config), checkpoint))
        seen += [e["attrs"]["record_id"] for e in page.events]
        checkpoint, more, runs = page.checkpoint, page.more, runs + 1
    assert seen == [f"r{i}" for i in range(7)] and runs == 3  # oldest first, none twice
    assert sorted(api.reads) == sorted(set(api.reads))


def test_catching_up_moves_a_day_at_a_time_within_the_seven_days():
    api = FakeApi({"Audit.Exchange": [
        {"id": "old", "created": "2026-11-23T08:00:00.000Z", "records": [record(1, workload="Exchange")]},
        {"id": "new", "created": "2026-11-28T09:00:00.000Z", "records": [record(2, workload="Exchange")]}]})
    config = {**CONFIG, "content_types": "Audit.Exchange", "start_days": 30}  # more than the API keeps
    checkpoint, ids, runs = {}, [], 0
    while True:
        page = run(Microsoft365().fetch(ctx(api, config=config), checkpoint))
        ids += [e["attrs"]["record_id"] for e in page.events]
        checkpoint, runs = page.checkpoint, runs + 1
        if not page.more:
            break
    assert ids == ["r1", "r2"] and runs == 7
    assert all(s >= NOW - timedelta(days=7) for _, s, _ in api.listings)


def test_failures_are_reported():
    def refused(request):
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(401, json={"error": "invalid_client", "error_description": "AADSTS7000215: bad secret"})
        return httpx.Response(500)

    c = Context(config=CONFIG, secrets=SECRETS, now=NOW, http=httpx.AsyncClient(transport=httpx.MockTransport(refused)))
    with pytest.raises(ConnectorError, match="AADSTS7000215"):
        run(Microsoft365().fetch(c, {}))

    def no_permission(request):
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "tok"})
        return httpx.Response(403, json={"error": {"code": "AF10001", "message": "permission set doesn't contain ActivityFeed.Read"}})

    c = Context(config=CONFIG, secrets=SECRETS, now=NOW, http=httpx.AsyncClient(transport=httpx.MockTransport(no_permission)))
    with pytest.raises(ConnectorError, match="ActivityFeed.Read"):
        run(Microsoft365().fetch(c, {}))

    def throttled(request):
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "tok"})
        return httpx.Response(429, headers={"Retry-After": "60"})

    c = Context(config=CONFIG, secrets=SECRETS, now=NOW, http=httpx.AsyncClient(transport=httpx.MockTransport(throttled)))
    with pytest.raises(ConnectorError) as e:
        run(Microsoft365().fetch(c, {}))
    assert e.value.retry_after == 60


def test_blobs_and_pages_must_stay_on_the_api_host():
    class Evil(FakeApi):
        def handler(self, request):
            response = super().handler(request)
            if request.url.path.endswith("/subscriptions/content"):
                body = json.loads(response.content)
                for b in body:
                    b["contentUri"] = "https://attacker.example/blob"
                return httpx.Response(200, json=body)
            return response

    api = Evil({"Audit.Exchange": [{"id": "b", "created": "2026-11-28T11:00:00Z", "records": []}]})
    with pytest.raises(ConnectorError, match="another host"):
        run(Microsoft365().fetch(ctx(api, config={**CONFIG, "content_types": "Audit.Exchange"}), {}))


def test_validation_and_clouds():
    c = Microsoft365()
    with pytest.raises(ValueError, match="Client secret"):
        c.validate(CONFIG, {})
    with pytest.raises(ConnectorError, match="unknown content type"):
        c.validate({**CONFIG, "content_types": "Audit.Everything"}, SECRETS)
    with pytest.raises(ValueError, match="cloud"):
        c.validate({**CONFIG, "cloud": "mars"}, SECRETS)
    assert m365._hosts({"cloud": "gcc_high"})["api"] == "https://manage.office365.us"
    assert _ip("203.0.113.7") == "203.0.113.7" and _ip("2001:db8::2") == "2001:db8::2" and _ip(None) == ""
    from connectors.sources import _all

    assert "m365_audit" in _all() and _all()["m365_audit"].describe()["service"] == "m365"
