"""
Query isolation against the real stack (enterprise plan 1.2): ClickHouse
enforces the memory limit and cancels by query id; Redis shares the slots
between processes.

    LOGFORGE_TEST_CLICKHOUSE=localhost:8124 pytest tests/test_query_isolation_live.py
"""

import asyncio
import os
import sys
import threading
import time

import pytest

sys.path[:0] = [os.path.join(os.path.dirname(__file__), "..", "apps", "api"), os.path.dirname(__file__)]

import query_isolation as qi  # noqa: E402
from test_logql_pipeline_live import _client  # noqa: E402

TENANT = "d1aad1f4-7def-4dbd-8d89-56b19d01ec98"


@pytest.fixture(scope="module")
def ch():
    client = _client()
    if client is None:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse is required")
        pytest.skip("ClickHouse is not reachable")
    return client


def test_clickhouse_enforces_the_memory_limit(ch):
    settings = {"query_id": qi.query_id_for(TENANT), "max_memory_usage": 20 * 1024 ** 2}
    with pytest.raises(Exception) as e:
        ch.query("SELECT count() FROM (SELECT number % 5000000 AS k, groupArray(number) AS a "
                 "FROM numbers(20000000) GROUP BY k)", settings=settings)
    assert qi.matches(e.value, qi.MEMORY)


def test_a_running_query_is_cancelled_by_its_id(ch):
    import clickhouse_connect

    qid = qi.query_id_for(TENANT)
    # Its own connection: clickhouse-connect clients aren't shared across threads.
    runner = clickhouse_connect.get_client(host=ch.url.split("//")[1].split(":")[0], port=int(ch.url.rsplit(":", 1)[1]),
                                           username=os.getenv("CLICKHOUSE_USER", "logforge"),
                                           password=os.getenv("CLICKHOUSE_PASSWORD", "logforge123"))
    outcome = {}

    def slow():
        try:
            runner.query("SELECT sum(sleepEachRow(0.5)) FROM numbers(30)",
                         settings={"query_id": qid, "max_block_size": 1})
            outcome["result"] = "finished"
        except Exception as e:  # noqa: BLE001
            outcome["result"] = e

    thread = threading.Thread(target=slow)
    began = time.monotonic()
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if ch.query("SELECT count() FROM system.processes WHERE query_id = {q:String}",
                    parameters={"q": qid}).result_rows[0][0]:
            break
        time.sleep(0.1)
    assert not qi.kill(ch, "another-tenant", qid)
    assert qi.kill(ch, TENANT, qid)
    thread.join(20)
    assert not thread.is_alive() and time.monotonic() - began < 15
    assert isinstance(outcome["result"], Exception) and qi.matches(outcome["result"], qi.CANCELLED)


def test_redis_shares_slots_between_processes(monkeypatch):
    redis = pytest.importorskip("redis.asyncio")
    host = os.getenv("LOGFORGE_TEST_REDIS", "localhost:6379")

    monkeypatch.setenv("LOGFORGE_QUERY_MAX_CONCURRENT", "2")
    monkeypatch.setenv("LOGFORGE_QUERY_QUEUE_SECONDS", "0")

    async def go():
        client = redis.Redis(host=host.split(":")[0], port=int(host.split(":")[1]), socket_connect_timeout=2)
        try:
            await client.ping()
        except Exception:
            pytest.skip("Redis is not reachable")

        async def real():
            return client

        monkeypatch.setattr(qi, "_redis", real)
        tenant = f"isolation-test-{os.getpid()}"
        await client.delete(qi._key(tenant))
        try:
            async with qi.slot(tenant, kind="logql", tier="smb") as a:
                # Another replica: nothing in this process's fallback, only Redis.
                qi._local.clear()
                async with qi.slot(tenant, kind="logql", tier="smb", text="second"):
                    qi._local.clear()
                    listed = await qi.running(tenant)
                    assert len(listed) == 2 and {"logql"} == {q["kind"] for q in listed}
                    with pytest.raises(qi.QueryBusy):
                        async with qi.slot(tenant, kind="logql", tier="smb"):
                            pass
                assert [q["query_id"] for q in await qi.running(tenant)] == [a.query_id]
            assert await qi.running(tenant) == []
        finally:
            await client.delete(qi._key(tenant))
            await client.aclose()

    asyncio.run(go())
