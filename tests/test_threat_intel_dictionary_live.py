"""
Indicator matching through the ClickHouse dictionary (apps/api/threat_intel_dictionary.py).

Against ClickHouse (LOGFORGE_TEST_CLICKHOUSE, with the logforge_local named
collection from infra/docker/clickhouse/config.d/local_source.xml); skipped
otherwise, unless LOGFORGE_REQUIRE_CLICKHOUSE is set. The same events are
enriched with the in-memory index and with the dictionary: the stamps must be
the same.
"""

import asyncio
import copy
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests"))

import threat_intel_dictionary as tid  # noqa: E402
from ingest_enrichment import enrich_events  # noqa: E402
from threat_intel import Indicator  # noqa: E402
from threat_intel_store import IndicatorIndex  # noqa: E402

NOW = datetime.now(timezone.utc)
TENANT = f"tid-{uuid.uuid4().hex[:8]}"
INDICATORS = [
    Indicator(value="203.0.113.66", indicator_type="ip", threat_type="botnet_cc", confidence=90, source="feodo",
              tags=["QakBot"], expires_at=NOW + timedelta(days=7)),
    Indicator(value="c2.badactor.example", indicator_type="domain", threat_type="c2", confidence=80, source="otx"),
    Indicator(value="https://dl.bad.example/x.exe", indicator_type="url", threat_type="malware_download",
              confidence=70, source="urlhaus"),
    Indicator(value="d41d8cd98f00b204e9800998ecf8427e", indicator_type="hash", confidence=60, source="misp"),
    Indicator(value="198.51.100.99", indicator_type="ip", confidence=50, source="old",
              expires_at=NOW - timedelta(days=1)),  # expired: never matches
]
EVENTS = [
    {"service": "fw", "dst_ip": "203.0.113.66", "attrs": {}},
    {"service": "dns", "attrs": {"query": "api.c2.badactor.example"}},  # a subdomain
    {"service": "proxy", "attrs": {"url": "https://dl.bad.example/x.exe"}},
    {"service": "proxy", "attrs": {"url": "https://www.c2.badactor.example/login"}},  # the URL's host
    {"service": "edr", "attrs": {"md5": "D41D8CD98F00B204E9800998ECF8427E"}},
    {"service": "fw", "dst_ip": "198.51.100.99", "attrs": {}},
    {"service": "fw", "dst_ip": "192.0.2.1", "attrs": {"query": "example.org"}},
]


@pytest.fixture(scope="module")
def index():
    from test_logql_pipeline_live import _client

    client = _client()
    if client is None:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse is required")
        pytest.skip("ClickHouse not reachable")
    from threat_intel_store import _IND_COLUMNS, _ms

    rows = [[TENANT, i.indicator_type, i.normalized(), i.threat_type, i.confidence, i.source, "f1", list(i.tags),
             None, None, i.expires_at, "", "", NOW, 0] for i in INDICATORS]
    client.insert("threat_indicators_mt", rows, column_names=list(_IND_COLUMNS))
    index = tid.DictionaryIndex(client=client, database=client.database or "logforge")
    try:
        index.ensure()
        index.invalidate()
    except Exception as e:
        if "logforge_local" in str(e) and not os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.skip(f"ClickHouse without the logforge_local named collection: {e}")
        raise
    yield index
    client.command("ALTER TABLE threat_indicators_mt DELETE WHERE tenant_id = {t:String}", parameters={"t": TENANT},
                   settings={"mutations_sync": 1})


def stamps(events):
    return [sorted((m["field"], m["type"], m["value"], m["threat_type"], m["confidence"], m["source"])
                   for m in (e["attrs"].get("threat") or {}).get("indicators", [])) for e in events]


def test_the_dictionary_matches_what_the_in_memory_index_matches(index):
    async def loader(tenant_id, now):
        return [i for i in INDICATORS if i.expires_at is None or i.expires_at > now]

    in_memory = copy.deepcopy(EVENTS)
    asyncio.run(enrich_events(TENANT, in_memory, index=IndicatorIndex(loader=loader), now=NOW, enrichers=False))
    dictionary = copy.deepcopy(EVENTS)
    stats = asyncio.run(enrich_events(TENANT, dictionary, index=index, now=NOW, enrichers=False))
    assert stamps(dictionary) == stamps(in_memory)
    assert stats["matched"] == 5
    assert [bool(s) for s in stamps(dictionary)] == [True, True, True, True, True, False, False]
    assert stamps(dictionary)[0] == [("dst_ip", "ip", "203.0.113.66", "botnet_cc", 90, "feodo")]


def test_other_tenants_see_nothing(index):
    events = copy.deepcopy(EVENTS)
    asyncio.run(enrich_events("someone-else", events, index=index, now=NOW, enrichers=False))
    assert not any(stamps(events))


def test_pipelines_look_values_up_one_at_a_time(index):
    from ingest_enrichment import _matches

    sets = asyncio.run(index.tenant_set(TENANT, NOW))
    hits = _matches(sets, {"attrs": {"query": "x.c2.badactor.example", "dst_ip": "203.0.113.66"}}, NOW)
    assert {h["value"] for h in hits} == {"c2.badactor.example", "203.0.113.66"}
    assert asyncio.run(index.size(TENANT)) == 4  # the expired one is not loaded


def test_candidates_cover_parent_domains_and_url_hosts():
    keys = tid.candidates([{"attrs": {"url": "https://a.b.example/x", "query": "q.c.example"}}])
    assert {("domain", "a.b.example"), ("domain", "b.example"), ("domain", "c.example")} <= keys
    assert ("url", "https://a.b.example/x") in keys
