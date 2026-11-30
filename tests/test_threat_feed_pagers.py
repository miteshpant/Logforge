"""
Paged threat feeds (apps/api/threat_feed_pagers.py): TAXII 2.1, OpenCTI and
MISP read incrementally, against fake servers that page.
"""

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "api"))

import threat_feed_pagers as tp  # noqa: E402
from threat_intel_store import BUILTIN_FEEDS, FeedConfig, run_feed  # noqa: E402

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def stix_indicator(value, kind="ipv4-addr", **extra):
    return {"type": "indicator", "id": f"indicator--{value}", "pattern": f"[{kind}:value = '{value}']",
            "pattern_type": "stix", **extra}


class Recorder:
    def __init__(self, responder):
        self.requests = []
        self.responder = responder

    async def __call__(self, request):
        self.requests.append(request)
        status, body = self.responder(request, len(self.requests))
        return status, json.dumps(body)


class FakeStore:
    def __init__(self):
        self.indicators, self.runs = [], []

    async def existing_keys(self, tenant_id, keys):
        return set()

    async def upsert_indicators(self, tenant_id, indicators, feed_id, now):
        self.indicators += list(indicators)

    async def record_run(self, tenant_id, feed, now, status, count, error):
        self.runs.append((status, count, error, dict(feed.options)))


def feed(kind, url, **extra):
    return FeedConfig.from_dict({"name": kind, "kind": kind, "url": url, **extra})


# -- TAXII ---------------------------------------------------------------------------

def taxii_server(request, n):
    q = parse_qs(urlsplit(request["url"]).query)
    assert request["headers"]["Accept"] == tp.TAXII_MEDIA and q["limit"] == [str(tp.PAGE_SIZE)]
    if "next" not in q:
        return 200, {"more": True, "next": "page-2", "objects": [stix_indicator("198.51.100.7"),
                                                                 {"type": "malware", "id": "malware--x"}]}
    assert q["next"] == ["page-2"]
    return 200, {"more": False, "objects": [stix_indicator("evil.example", "domain-name", valid_until="2027-01-01T00:00:00Z")]}


def test_taxii_reads_every_page_and_then_only_what_is_new():
    server = Recorder(taxii_server)
    f = feed("taxii", "https://taxii.example/api/collections/c1/objects/")
    found = asyncio.run(tp.collect(f, {}, server, NOW))
    assert sorted((i.indicator_type, i.value) for i in found) == [("domain", "evil.example"), ("ip", "198.51.100.7")]
    assert len(server.requests) == 2 and "added_after" not in server.requests[0]["url"]
    assert f.options["cursor"] == "2026-11-29T11:55:00.000Z"  # now, less the overlap

    second = Recorder(lambda r, n: (200, {"more": False, "objects": []}))
    asyncio.run(tp.collect(f, {}, second, NOW + timedelta(hours=1)))
    assert parse_qs(urlsplit(second.requests[0]["url"]).query)["added_after"] == ["2026-11-29T11:55:00.000Z"]


def test_an_unfinished_read_keeps_the_cursor(monkeypatch):
    monkeypatch.setattr(tp, "MAX_PAGES", 1)
    f = feed("taxii", "https://taxii.example/api/collections/c1/objects/", options={"cursor": "2026-11-01T00:00:00Z"})
    asyncio.run(tp.collect(f, {}, Recorder(taxii_server), NOW))
    assert f.options["cursor"] == "2026-11-01T00:00:00Z" and f.options["last_pages_complete"] is False


# -- OpenCTI ---------------------------------------------------------------------------

def opencti_server(request, n):
    body = request["json"]
    assert "indicators(" in body["query"] and request["headers"]["Authorization"] == "Bearer token-1"
    if body["variables"]["after"] is None:
        nodes = [{"pattern": "[url:value = 'https://bad.example/x']", "pattern_type": "stix", "x_opencti_score": 85,
                  "updated_at": "2026-11-28T10:00:00Z", "objectLabel": [{"value": "phishing"}], "name": "phish"}]
        return 200, {"data": {"indicators": {"edges": [{"node": n} for n in nodes],
                                             "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}}}
    nodes = [{"pattern": "[file:hashes.'SHA-256' = '" + "a" * 64 + "']", "pattern_type": "stix",
              "updated_at": "2026-11-28T11:00:00Z"},
             {"pattern": "rule yara {}", "pattern_type": "yara", "updated_at": "2026-11-28T11:30:00Z"}]
    return 200, {"data": {"indicators": {"edges": [{"node": n} for n in nodes],
                                         "pageInfo": {"hasNextPage": False, "endCursor": "c2"}}}}


def test_opencti_pages_by_cursor_and_resumes_after_the_latest_update():
    store = FakeStore()
    template = next(t for t in BUILTIN_FEEDS if t["kind"] == "opencti")
    f = FeedConfig.from_dict({k: v for k, v in template.items() if k != "url_required"}
                             | {"url": "https://cti.example/graphql"})
    import os
    os.environ["OPENCTI_TOKEN"] = "token-1"
    try:
        result = asyncio.run(run_feed("t1", f, store, fetch=Recorder(opencti_server), now=NOW))
    finally:
        del os.environ["OPENCTI_TOKEN"]
    assert result["status"] == "ok" and result["count"] == 2  # the yara pattern is not an IOC
    url = next(i for i in store.indicators if i.indicator_type == "url")
    assert url.confidence == 85 and "phishing" in url.tags
    assert store.runs[-1][3]["cursor"] == "2026-11-28T11:25:00.000Z"  # latest update, less the overlap


def test_opencti_errors_fail_the_run():
    f = feed("opencti", "https://cti.example/graphql")
    with pytest.raises(Exception, match="not allowed"):
        asyncio.run(tp.collect(f, {}, Recorder(lambda r, n: (200, {"errors": [{"message": "not allowed"}]})), NOW))


# -- MISP -------------------------------------------------------------------------------

def test_misp_sync_pages_until_a_short_page_and_merges_event_tags(monkeypatch):
    monkeypatch.setattr(tp, "PAGE_SIZE", 2)
    pages = {1: [{"type": "ip-dst", "value": "203.0.113.9", "to_ids": True, "Tag": [{"name": "tlp:amber"}],
                  "Event": {"Tag": [{"name": "apt29"}]}},
                 {"type": "domain", "value": "c2.example", "to_ids": True}],
             2: [{"type": "md5", "value": "d41d8cd98f00b204e9800998ecf8427e", "to_ids": False}]}

    def server(request, n):
        body = request["json"]
        assert body["to_ids"] is True and body["enforceWarninglist"] is True
        assert body.get("timestamp") == int((NOW - timedelta(days=1)).timestamp())
        return 200, {"response": {"Attribute": pages.get(body["page"], [])}}

    f = feed("misp_sync", "https://misp.example/attributes/restSearch",
             options={"cursor": (NOW - timedelta(days=1)).isoformat()})
    server_calls = Recorder(server)
    found = asyncio.run(tp.collect(f, {"Authorization": "k"}, server_calls, NOW))
    assert len(server_calls.requests) == 2
    assert sorted(i.value for i in found) == ["203.0.113.9", "c2.example"]  # to_ids false is not an IOC
    ip = next(i for i in found if i.value == "203.0.113.9")
    assert {"tlp:amber", "apt29"} <= set(ip.tags)


def test_templates_for_your_own_servers_need_a_url():
    from fastapi import HTTPException

    from routers import threat_intel_api as api

    for name in ("MISP (attributes, incremental)", "OpenCTI (indicators, incremental)", "TAXII 2.1 collection"):
        with pytest.raises(HTTPException, match="give its url"):
            asyncio.run(api.create_feed(api.FeedCreate(template=name), customer_id="t1", current_user=None))


def test_auth_prefix_is_a_scheme():
    with pytest.raises(ValueError, match="auth_prefix"):
        feed("taxii", "https://x.example/objects/", options={"auth_prefix": "Bearer\nX-Evil: 1 "})
