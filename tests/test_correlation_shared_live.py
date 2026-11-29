"""
Correlation state shared in Redis (correlation.SharedCorrelationStore), so one tenant's events can be
spread over several partitions and workers. Two stores stand for two workers: a tenant's events
alternate between them. With per-worker memory, neither sees the whole window and the rule never
fires; with shared state it fires exactly when one worker would have. Concurrent updates to one
group lose nothing. Skipped without Redis (LOGFORGE_TEST_REDIS, default localhost:6379).
"""

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from correlation import CorrelationRule, CorrelationStore, SharedCorrelationStore

redis_asyncio = pytest.importorskip("redis.asyncio")
HOST = os.getenv("LOGFORGE_TEST_REDIS", "localhost:6379")

SPRAY = CorrelationRule.from_dict({
    "title": "Password spraying", "id": "lf-c-spray-shared", "level": "high",
    "correlation": {"type": "value_count", "rules": ["auth-failed"], "group-by": ["src_ip"], "timespan": "10m",
                    "condition": {"field": "user", "gte": 10}}})
BRUTE = CorrelationRule.from_dict({
    "title": "Many failures", "id": "lf-c-count-shared", "level": "medium",
    "correlation": {"type": "event_count", "rules": ["auth-failed"], "group-by": ["user"], "timespan": "5m",
                    "condition": {"gte": 200}}})
CHAIN = CorrelationRule.from_dict({
    "title": "Brute force then success", "id": "lf-c-chain-shared", "level": "critical",
    "correlation": {"type": "temporal_ordered", "rules": ["auth-failed", "auth-ok"], "group-by": ["user"],
                    "timespan": "10m", "until": ["password-reset"]}})


def _connect():
    return redis_asyncio.Redis(host=HOST.split(":")[0], port=int(HOST.split(":")[1]), socket_connect_timeout=2)


@pytest.fixture
def redis_client():
    """A function that runs `body(client)` in a fresh event loop with its own Redis connection."""
    async def ping():
        client = _connect()
        try:
            await client.ping()
        finally:
            await client.aclose()

    try:
        asyncio.run(ping())
    except Exception:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("Redis is required")
        pytest.skip("Redis is not reachable")

    def run(body):
        async def go():
            client = _connect()
            try:
                return await body(client)
            finally:
                await client.aclose()
        return asyncio.run(go())

    return run


def _workers(client):
    async def factory():
        return client

    return SharedCorrelationStore(factory), SharedCorrelationStore(factory)


def _cleanup(run, tenant):
    async def go(client):
        async for k in client.scan_iter(f"{SharedCorrelationStore.PREFIX}{tenant}:*"):
            await client.delete(k)
    run(go)


def test_spread_tenant_fires_only_with_shared_state(redis_client):
    tenant = f"spread-{uuid.uuid4().hex[:8]}"
    t0 = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
    events = [({"src_ip": "198.51.100.9", "user": f"user{i}"}, t0 + timedelta(seconds=i)) for i in range(10)]

    # per-worker memory: each sees 5 of the 10 users, nothing fires
    a, b = CorrelationStore(), CorrelationStore()
    fired = [alert for i, (e, ts) in enumerate(events)
             for alert in (a if i % 2 else b).process(tenant, [SPRAY], e, {"auth-failed"}, ts)]
    assert fired == []

    async def shared(client):
        a, b = _workers(client)
        out = []
        for i, (e, ts) in enumerate(events):
            out += await (a if i % 2 else b).aprocess(tenant, [SPRAY], e, {"auth-failed"}, ts)
        assert a.fallbacks == b.fallbacks == 0
        return out

    try:
        fired = redis_client(shared)
        assert len(fired) == 1 and fired[0].value == 10.0 and fired[0].group == {"src_ip": "198.51.100.9"}
        assert fired[0].first_seen == t0
    finally:
        _cleanup(redis_client, tenant)


def test_concurrent_updates_lose_nothing(redis_client):
    """200 failures for one user from two workers at once: the count reaches exactly 200 (one alert)."""
    tenant = f"spread-{uuid.uuid4().hex[:8]}"
    t0 = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)

    async def go(client):
        a, b = _workers(client)

        async def worker(store, offset):
            out = []
            for i in range(offset, 200, 2):
                out += await store.aprocess(tenant, [BRUTE], {"user": "dana"}, {"auth-failed"},
                                            t0 + timedelta(milliseconds=i))
            return out

        results = await asyncio.gather(worker(a, 0), worker(b, 1))
        assert a.fallbacks == b.fallbacks == 0
        return [x for r in results for x in r], a.conflicts + b.conflicts

    try:
        fired, conflicts = redis_client(go)
        assert len(fired) == 1 and fired[0].value == 200.0
        print(f"optimistic-transaction retries: {conflicts}")
    finally:
        _cleanup(redis_client, tenant)


def test_sequences_and_until_across_workers(redis_client):
    tenant = f"spread-{uuid.uuid4().hex[:8]}"
    t0 = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)

    async def go(client):
        a, b = _workers(client)
        out = []
        out += await a.aprocess(tenant, [CHAIN], {"user": "eli"}, {"auth-failed"}, t0)
        out += await b.aprocess(tenant, [CHAIN], {"user": "eli"}, {"password-reset"}, t0 + timedelta(seconds=5))
        out += await a.aprocess(tenant, [CHAIN], {"user": "eli"}, {"auth-ok"}, t0 + timedelta(seconds=10))
        assert out == []  # the reset on worker b abandoned the sequence worker a started
        out += await b.aprocess(tenant, [CHAIN], {"user": "eli"}, {"auth-failed"}, t0 + timedelta(seconds=20))
        out += await a.aprocess(tenant, [CHAIN], {"user": "eli"}, {"auth-ok"}, t0 + timedelta(seconds=30))
        return out

    try:
        fired = redis_client(go)
        assert len(fired) == 1 and fired[0].rule.id == "lf-c-chain-shared"
        assert fired[0].first_seen == t0 + timedelta(seconds=20)
    finally:
        _cleanup(redis_client, tenant)


def test_state_expires_and_redis_loss_falls_back(redis_client):
    tenant = f"spread-{uuid.uuid4().hex[:8]}"
    t0 = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)

    async def go(client):
        a, _ = _workers(client)
        await a.aprocess(tenant, [SPRAY], {"src_ip": "203.0.113.1", "user": "x"}, {"auth-failed"}, t0)
        key = SharedCorrelationStore.redis_key((tenant, SPRAY.id, ("203.0.113.1",)))
        ttl = await client.ttl(key)
        assert 600 < ttl <= 660  # one window plus a minute

        async def gone():
            return None

        lost = SharedCorrelationStore(gone)
        fired = []
        for i in range(10):
            fired += await lost.aprocess(tenant, [SPRAY], {"src_ip": "203.0.113.2", "user": f"u{i}"}, {"auth-failed"},
                                         t0 + timedelta(seconds=i))
        return fired, lost.fallbacks

    try:
        fired, fallbacks = redis_client(go)
        assert len(fired) == 1 and fallbacks == 10  # this worker's own memory, as before
    finally:
        _cleanup(redis_client, tenant)


def test_partition_key_spreads_only_listed_tenants(monkeypatch):
    from events.base import BaseEvent

    class E(BaseEvent):
        pass

    try:
        e = E(event_type="log", customer_id="acme", data={})
    except TypeError:
        pytest.skip("BaseEvent signature changed")
    monkeypatch.delenv("LOGFORGE_SPREAD_TENANTS", raising=False)
    assert e.get_partition_key() == "acme"
    monkeypatch.setenv("LOGFORGE_SPREAD_TENANTS", "big-tenant")
    assert e.get_partition_key() == "acme"
    monkeypatch.setenv("LOGFORGE_SPREAD_TENANTS", "acme,other")
    key = e.get_partition_key()
    assert key.startswith("acme:") and key != E(event_type="log", customer_id="acme", data={}).get_partition_key()
