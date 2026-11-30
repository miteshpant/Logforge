"""Heavy queries (MSSP hunts, archive, exports) run at a lower priority on fewer threads (query_isolation)."""

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import query_isolation as qi  # noqa: E402


def test_defaults_give_heavy_queries_lower_priority():
    limits = qi.limits_for(None)
    assert (limits.heavy_priority, limits.heavy_max_threads, limits.heavy_max_concurrent) == (10, 2, 1)
    assert qi.clickhouse_settings(limits, "t", heavy=True) == {"max_memory_usage": limits.max_memory_bytes,
                                                                "max_threads": 2, "priority": 10}
    interactive = qi.clickhouse_settings(limits, "t")
    assert interactive["priority"] == 1 and "max_threads" not in interactive


def test_env_turns_it_off(monkeypatch):
    monkeypatch.setenv("LOGFORGE_QUERY_HEAVY_PRIORITY", "0")
    monkeypatch.setenv("LOGFORGE_QUERY_HEAVY_MAX_THREADS", "0")
    assert "priority" not in qi.clickhouse_settings(qi.limits_for(None), "t", heavy=True)


def test_heavy_queries_have_their_own_slots(monkeypatch):
    async def no_redis():
        return None

    monkeypatch.setattr(qi, "_redis", no_redis)

    async def tier(t):
        return None

    import query_cost

    monkeypatch.setattr(query_cost, "tier_for", tier)

    async def scenario():
        async with qi.slot("acme", kind="msp-hunt") as hunt:
            assert hunt.settings["priority"] == 10
            # interactive queries still get their slots while a hunt runs
            async with qi.slot("acme", kind="logql") as q:
                assert q.settings["priority"] == 1
            assert [r["query_id"] for r in await qi.running("acme")] == [hunt.query_id]
            try:
                async with qi.slot("acme", kind="export"):
                    raise AssertionError("a second heavy query should wait for the first")
            except qi.QueryBusy:
                pass

    monkeypatch.setenv("LOGFORGE_QUERY_QUEUE_SECONDS", "0.2")
    asyncio.run(scenario())
