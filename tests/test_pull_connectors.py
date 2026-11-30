"""Pull connectors (enterprise plan 2.1): Okta and GitHub against fakes of
their APIs, the generic JSON connector, the runner's checkpoint, back-off
and health, and the SSRF guard."""

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

from connectors import runner as runner_mod  # noqa: E402
from connectors.base import Context, ConnectorError, next_link  # noqa: E402
from connectors.runner import ConnectorRunner, backoff  # noqa: E402
from connectors.sources import CONNECTORS, GitHubAudit, HttpJson, OktaSystemLog  # noqa: E402

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def run(coro):
    return asyncio.run(coro)


def ctx(handler, config, secrets=None):
    return Context(config=config, secrets=secrets or {}, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                   now=NOW)


def okta_event(i, ts="2026-11-28T11:00:00.000Z"):
    return {"uuid": f"u{i}", "published": ts, "eventType": "user.session.start", "severity": "INFO",
            "displayMessage": "User login to Okta", "actor": {"alternateId": f"user{i}@acme.example"},
            "client": {"ipAddress": "198.51.100.7", "userAgent": {"rawUserAgent": "Mozilla"},
                       "geographicalContext": {"country": "Germany"}},
            "outcome": {"result": "FAILURE", "reason": "INVALID_CREDENTIALS"}}


def test_okta_first_run_then_follows_its_cursor():
    calls = []

    def handler(request):
        calls.append(request)
        assert request.headers["Authorization"] == "SSWS tok"
        if "after=" not in str(request.url):
            assert request.url.params["sortOrder"] == "ASCENDING"
            assert request.url.params["since"].startswith("2026-11-27T12:00")
            return httpx.Response(200, json=[okta_event(1), okta_event(2)],
                                  headers={"Link": '<https://acme.okta.com/api/v1/logs?after=c2>; rel="next"'})
        return httpx.Response(200, json=[], headers={"Link": '<https://acme.okta.com/api/v1/logs?after=c2>; rel="next"'})

    c = ctx(handler, {"domain": "acme.okta.com"}, {"api_token": "tok"})
    page = run(OktaSystemLog().fetch(c, {}))
    assert len(page.events) == 2 and page.more is False
    e = page.events[0]
    assert (e["service"], e["user_id"], e["src_ip"]) == ("okta", "user1@acme.example", "198.51.100.7")
    assert e["attrs"]["outcome"] == "failure" and e["attrs"]["country"] == "Germany"
    assert page.checkpoint == {"next": "https://acme.okta.com/api/v1/logs?after=c2"}
    again = run(OktaSystemLog().fetch(c, page.checkpoint))
    assert again.events == [] and "after=c2" in str(calls[-1].url)


def test_okta_does_not_follow_a_cursor_to_another_host():
    def handler(request):
        assert request.url.host == "new.okta.com"
        return httpx.Response(200, json=[])

    c = ctx(handler, {"domain": "new.okta.com"}, {"api_token": "t"})
    run(OktaSystemLog().fetch(c, {"next": "https://old.okta.com/api/v1/logs?after=x"}))


def test_github_dedups_the_boundary_second_and_paginates():
    t0 = int((NOW - timedelta(hours=1)).timestamp() * 1000)
    events = [{"_document_id": "a", "@timestamp": t0, "action": "repo.create", "actor": "dana", "repo": "acme/x"},
              {"_document_id": "b", "@timestamp": t0 + 1000, "action": "org.add_member", "actor": "dana"}]

    def handler(request):
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[events[1]])
        assert request.url.params["phrase"].startswith("created:>=")
        return httpx.Response(200, json=[events[0]],
                              headers={"Link": '<https://api.github.com/orgs/acme/audit-log?page=2>; rel="next"'})

    c = ctx(handler, {"org": "acme"}, {"token": "t"})
    p1 = run(GitHubAudit().fetch(c, {}))
    assert [e["attrs"]["action"] for e in p1.events] == ["repo.create"] and p1.more
    p2 = run(GitHubAudit().fetch(c, p1.checkpoint))
    assert [e["attrs"]["action"] for e in p2.events] == ["org.add_member"]
    assert p2.checkpoint == {"after_ms": t0 + 1000, "seen": ["b"]}

    def same_second(request):  # the next search starts at that second: "b" comes back
        return httpx.Response(200, json=[events[1]])

    p3 = run(GitHubAudit().fetch(ctx(same_second, {"org": "acme"}, {"token": "t"}), p2.checkpoint))
    assert p3.events == []


def test_http_json_reads_a_nested_list_and_keeps_its_place():
    items = [{"time": "2026-11-28T10:00:00Z", "message": "one"}, {"time": "2026-11-28T11:00:00Z", "message": "two"}]

    def handler(request):
        since = request.url.params["after"]
        return httpx.Response(200, json={"data": {"events": [i for i in items if i["time"] >= since]}})

    config = {"url": "https://api.example.com/events", "items_path": "data.events", "time_field": "time",
              "since_param": "after", "service": "vendor"}
    c = ctx(handler, config)
    p1 = run(HttpJson().fetch(c, {}))
    assert [e["msg"] for e in p1.events] == ["one", "two"] and p1.checkpoint["since"] == "2026-11-28T11:00:00Z"
    assert run(HttpJson().fetch(c, p1.checkpoint)).events == []  # the boundary event isn't stored twice


def test_rate_limits_and_server_errors_carry_the_retry_hint():
    def handler(request):
        return httpx.Response(429, headers={"Retry-After": "120"})

    with pytest.raises(ConnectorError) as e:
        run(OktaSystemLog().fetch(ctx(handler, {"domain": "acme.okta.com"}, {"api_token": "t"}), {}))
    assert e.value.retry_after == 120
    assert backoff(1, None) == timedelta(minutes=1) and backoff(4, None) == timedelta(minutes=8)
    assert backoff(10, None) == timedelta(minutes=60) and backoff(1, 300) == timedelta(minutes=5)


@pytest.mark.parametrize("url", ["http://127.0.0.1:8123/", "http://169.254.169.254/latest/meta-data/",
                                 "http://10.0.0.5/x", "http://localhost/x"])
def test_connectors_may_not_reach_internal_addresses(url, monkeypatch):
    monkeypatch.delenv("LOGFORGE_ALLOW_PRIVATE_INTEGRATIONS", raising=False)

    def handler(request):  # never reached
        raise AssertionError("request sent")

    config = {"url": url, "time_field": "t", "since_param": "since"}
    with pytest.raises(ConnectorError, match="private or local|local"):
        run(HttpJson().fetch(ctx(handler, config), {}))


def test_kinds_describe_their_fields_and_secrets():
    kinds = {k: c.describe() for k, c in CONNECTORS.items()}
    assert set(kinds) == {"okta", "entra_id", "google_workspace", "m365_audit", "aws_cloudtrail", "aws_s3_sqs", "gcp_pubsub", "github_audit", "http_json"}
    okta = {f["name"]: f for f in kinds["okta"]["fields"]}
    assert okta["api_token"]["secret"] and not okta["domain"]["secret"]
    with pytest.raises(ValueError, match="API token"):
        OktaSystemLog().validate({"domain": "x.okta.com"}, {})


class MemoryStore:
    def __init__(self, rows):
        self.rows, self.state = rows, {}

    def all_enabled(self):
        return [r for r in self.rows if r["enabled"]]

    def states(self, tenant_id=None):
        return {k: {**v, "next_run_at": v["next_run_at"].isoformat()} for k, v in self.state.items()}

    def write_state(self, tenant_id, connector_id, state):
        self.state[(tenant_id, connector_id)] = state


def okta_row():
    return {"tenant_id": "t1", "id": "c1", "kind": "okta", "enabled": True, "interval_seconds": 300,
            "config": {"domain": "acme.okta.com"}, "secrets": {"api_token": "tok"}}


def okta_api(fail_status=None):
    def handler(request):
        if fail_status:
            return httpx.Response(fail_status, headers={"Retry-After": "600"} if fail_status == 429 else {})
        return httpx.Response(200, json=[okta_event(1), okta_event(2)],
                              headers={"Link": '<https://acme.okta.com/api/v1/logs?after=c2>; rel="next"'})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_runner_publishes_then_saves_the_checkpoint_and_schedules_the_next_run():
    published = []

    async def publish(tenant, events):
        published.append((tenant, len(events)))
        return True

    store = MemoryStore([okta_row()])
    out = run(ConnectorRunner(store, publish, okta_api()).run_due(NOW))
    assert out[0]["events"] == 2 and out[0]["error"] is None and published == [("t1", 2)]
    state = store.state[("t1", "c1")]
    assert state["checkpoint"] == {"next": "https://acme.okta.com/api/v1/logs?after=c2"}
    assert state["next_run_at"] == NOW + timedelta(seconds=300) and state["events_total"] == 2
    assert run(ConnectorRunner(store, publish, okta_api()).run_due(NOW + timedelta(seconds=10))) == []  # not due


def test_a_failed_publish_keeps_the_old_checkpoint():
    async def publish(tenant, events):
        return False

    store = MemoryStore([okta_row()])
    out = run(ConnectorRunner(store, publish, okta_api()).run_due(NOW))
    state = store.state[("t1", "c1")]
    assert "could not be queued" in out[0]["error"] and state["checkpoint"] == {}
    assert state["consecutive_failures"] == 1 and state["next_run_at"] == NOW + timedelta(minutes=1)


def test_a_rate_limited_source_is_left_alone_as_long_as_it_asked():
    async def publish(tenant, events):
        return True

    store = MemoryStore([okta_row()])
    run(ConnectorRunner(store, publish, okta_api(429)).run_due(NOW))
    state = store.state[("t1", "c1")]
    assert state["next_run_at"] == NOW + timedelta(minutes=10) and "HTTP 429" in state["last_error"]
    assert state["last_success_at"] is None


def test_next_link_parsing():
    r = httpx.Response(200, headers={"Link": '<https://x/a?p=1>; rel="prev", <https://x/a?p=3>; rel="next"'})
    assert next_link(r) == "https://x/a?p=3"
    assert next_link(httpx.Response(200)) is None
