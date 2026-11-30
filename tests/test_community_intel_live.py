"""
Opt-in community intel (apps/api/community_intel.py, migration 053).

Against ClickHouse (LOGFORGE_TEST_CLICKHOUSE; skipped otherwise, unless
LOGFORGE_REQUIRE_CLICKHOUSE is set): members share their own indicators,
an indicator is published once three members shared it, nothing identifies a
tenant, opting out withdraws everything.
"""

import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests"))

import community_intel as ci  # noqa: E402
from threat_intel import Indicator  # noqa: E402

NOW = datetime.now(timezone.utc)
RUN = uuid.uuid4().hex[:8]
SHARED_BY_THREE = f"c2-{RUN}.example"
ONLY_ONE = f"private-{RUN}.example"
TENANTS = [f"ci-{RUN}-{i}" for i in range(4)]  # the last one never opts in


@pytest.fixture(scope="module")
def community():
    from test_logql_pipeline_live import _client

    client = _client()
    if client is None or not client.query("EXISTS TABLE community_intel_contrib_mt").result_rows[0][0]:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse with migration 053 is required")
        pytest.skip("ClickHouse with migration 053 not reachable")
    os.environ["LOGFORGE_COMMUNITY_KEY"] = "test-community-key-0123456789"
    from threat_intel_store import _IND_COLUMNS

    def own(tenant, value, kind="domain", confidence=80, threat="Command and Control", feed="manual"):
        return [tenant, kind, value, threat, confidence, "manual:analyst@acme.example", feed, ["case-17"], None, None,
                NOW + timedelta(days=30), "", "internal note", NOW, 0]

    rows = [own(t, SHARED_BY_THREE) for t in TENANTS]
    rows += [own(TENANTS[0], ONLY_ONE), own(TENANTS[0], f"ceo-{RUN}@acme.example", kind="email"),
             own(TENANTS[1], f"weak-{RUN}.example", confidence=20),
             own(TENANTS[2], f"feed-{RUN}.example", feed="feodo")]
    client.insert("threat_indicators_mt", rows, column_names=list(_IND_COLUMNS))
    yield ci.CommunityIntel(client), client
    client.command("ALTER TABLE threat_indicators_mt DELETE WHERE startsWith(tenant_id, {p:String})",
                   parameters={"p": f"ci-{RUN}-"}, settings={"mutations_sync": 1})
    del os.environ["LOGFORGE_COMMUNITY_KEY"]


def published_values(community):
    return {i.value: i for i in community.published(NOW) if RUN in i.value}


def test_only_what_three_members_shared_is_published(community):
    intel, client = community
    with pytest.raises(ci.CommunityDisabled, match="not opted in"):
        intel.contribute(TENANTS[3], NOW)
    for tenant in TENANTS[:2]:
        intel.set_membership(tenant, True, "admin", NOW)
        intel.contribute(tenant, NOW)
    assert published_values(intel) == {}  # two is not enough
    intel.set_membership(TENANTS[2], True, "admin", NOW)
    received = intel.feed(TENANTS[2], NOW)
    found = {i.value: i for i in received if RUN in i.value}
    assert set(found) == {SHARED_BY_THREE}  # not the one only one tenant knows, not the non-member's
    shared = found[SHARED_BY_THREE]
    assert shared.confidence == ci.confidence_for(3) == 85 and shared.tags == ["community:3"]
    assert shared.threat_type == "command_and_control"  # normalised to one short word
    assert shared.source == ci.FEED_NAME


def test_nothing_identifies_a_tenant_or_a_person(community):
    intel, client = community
    rows = client.query("SELECT * FROM community_intel_contrib_mt WHERE positionCaseInsensitive(value, {r:String}) > 0",
                        parameters={"r": RUN}).result_rows
    text = repr(rows)
    assert rows and not any(t in text for t in TENANTS)
    assert "analyst@acme.example" not in text and "case-17" not in text and "internal note" not in text
    assert f"ceo-{RUN}@acme.example" not in text  # emails are never shared
    assert f"weak-{RUN}" not in text and f"feed-{RUN}" not in text  # low confidence, feed indicators
    assert {(r[2].decode() if isinstance(r[2], bytes) else r[2]) for r in rows} <= {ci.contributor(t) for t in TENANTS}


def test_opting_out_withdraws_everything(community):
    intel, _ = community
    intel.set_membership(TENANTS[1], False, "admin", NOW)
    assert not intel.is_member(TENANTS[1])
    assert published_values(intel) == {}  # two members left: unpublished
    with pytest.raises(ci.CommunityDisabled):
        intel.feed(TENANTS[1], NOW)


def test_community_runs_as_a_feed(community):
    from threat_intel_store import BUILTIN_FEEDS, FeedConfig, run_feed

    intel, _ = community
    intel.set_membership(TENANTS[1], True, "admin", NOW)

    class Store:
        def __init__(self):
            self.community, self.saved = intel, []

        async def existing_keys(self, tenant_id, keys):
            return set()

        async def upsert_indicators(self, tenant_id, indicators, feed_id, now):
            self.saved += list(indicators)

        async def record_run(self, *args):
            pass

    template = next(t for t in BUILTIN_FEEDS if t["kind"] == "community")
    store = Store()
    result = asyncio.run(run_feed(TENANTS[1], FeedConfig.from_dict(template), store, now=NOW))
    assert result["status"] == "ok" and SHARED_BY_THREE in {i.value for i in store.saved}
    outsider = asyncio.run(run_feed(TENANTS[3], FeedConfig.from_dict(template), Store(), now=NOW))
    assert outsider["status"] == "error" and "opted in" in outsider["error"]


def test_off_without_a_key(monkeypatch):
    monkeypatch.delenv("LOGFORGE_COMMUNITY_KEY", raising=False)
    with pytest.raises(ci.CommunityDisabled, match="LOGFORGE_COMMUNITY_KEY"):
        ci.contributor("t1")
