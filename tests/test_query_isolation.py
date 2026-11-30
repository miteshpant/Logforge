"""Per-tenant query isolation (enterprise plan 1.2): slots, queue, memory
limit, query ids and cancellation."""

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import query_isolation as qi  # noqa: E402

TENANT = "d1aad1f4-7def-4dbd-8d89-56b19d01ec98"
OTHER = "0b6c2a5e-1111-4222-8333-944455556666"


@pytest.fixture(autouse=True)
def no_redis(monkeypatch):
    """Slots in this process (the Redis path runs in the live test)."""
    async def none():
        return None

    monkeypatch.setattr(qi, "_redis", none)
    qi._local.clear()
    qi._local_info.clear()
    for env in qi._ENV.values():
        monkeypatch.delenv(env, raising=False)


def run(coro):
    return asyncio.run(coro)


def test_limits_by_plan_with_defaults_and_overrides(monkeypatch):
    assert qi.limits_for("enterprise") == qi.Isolation(16, 16 * 1024 ** 3, 10.0, heavy_priority=10,
                                                       heavy_max_threads=2, heavy_max_concurrent=1)
    assert qi.limits_for("startup").max_concurrent == 2
    smb = qi.limits_for("smb")  # lists only max_rows_scanned: the rest from default
    assert (smb.max_concurrent, smb.max_memory_bytes) == (4, 4 * 1024 ** 3)
    assert qi.limits_for(None) == qi.limits_for("no-such-tier")
    monkeypatch.setenv("LOGFORGE_QUERY_MAX_CONCURRENT", "1")
    monkeypatch.setenv("LOGFORGE_QUERY_QUEUE_SECONDS", "0")
    assert (qi.limits_for("enterprise").max_concurrent, qi.limits_for("enterprise").queue_seconds) == (1, 0.0)


def test_limits_file_is_valid_for_every_tier():
    import yaml

    data = yaml.safe_load((Path(qi.__file__).parent / "config" / "query_limits.yml").read_text())
    for tier in data["tiers"]:
        limits = qi.limits_for(tier)
        assert limits.max_concurrent >= 1 and limits.max_memory_bytes >= 1024 ** 3


def test_query_ids_name_the_tenant_and_only_it_owns_them():
    qid = qi.query_id_for(TENANT)
    assert qid.startswith(f"lf-{TENANT}-") and qi.owns(TENANT, qid) and not qi.owns(OTHER, qid)
    chosen = qi.query_id_for(TENANT, "7F2C1B9E-6A3D-4C5B-9E8F-0A1B2C3D4E5F")
    assert chosen == f"lf-{TENANT}-7f2c1b9e6a3d4c5b9e8f0a1b2c3d4e5f"
    # Anything else a caller sends is replaced, so it can't inject or collide.
    for bad in ("x' OR 1=1", f"{OTHER}", "../../etc", ""):
        assert qi.owns(TENANT, qi.query_id_for(TENANT, bad))
    assert not qi.owns(TENANT, f"lf-{TENANT}-abc")
    assert not qi.owns(TENANT, f"lf-{TENANT}-{'a' * 32}x")


def test_slot_settings_carry_the_query_id_and_memory_limit():
    async def go():
        async with qi.slot(TENANT, kind="logql", text="error", tier="startup") as t:
            # interactive queries get priority 1, ahead of heavy ones (query_limits.yml heavy_priority)
            assert t.settings == {"query_id": t.query_id, "max_memory_usage": 2 * 1024 ** 3, "priority": 1}
            assert [q["query_id"] for q in await qi.running(TENANT)] == [t.query_id]
            assert await qi.running(OTHER) == []
        assert await qi.running(TENANT) == []

    run(go())


def test_over_the_limit_waits_for_a_slot_then_runs(monkeypatch):
    monkeypatch.setenv("LOGFORGE_QUERY_MAX_CONCURRENT", "2")
    monkeypatch.setenv("LOGFORGE_QUERY_QUEUE_SECONDS", "5")
    peak = {"now": 0, "max": 0}

    async def one(i):
        async with qi.slot(TENANT, kind="logql", tier="smb") as t:
            peak["now"] += 1
            peak["max"] = max(peak["max"], peak["now"])
            await asyncio.sleep(0.2)
            peak["now"] -= 1
            return t.waited_ms

    async def go():
        return await asyncio.gather(*(one(i) for i in range(5)))

    waited = run(go())
    assert peak["max"] == 2
    assert sum(1 for w in waited if w >= 150) >= 3  # three of five queued


def test_a_full_queue_is_refused_and_other_tenants_are_unaffected(monkeypatch):
    monkeypatch.setenv("LOGFORGE_QUERY_MAX_CONCURRENT", "1")
    monkeypatch.setenv("LOGFORGE_QUERY_QUEUE_SECONDS", "0.3")

    async def go():
        async with qi.slot(TENANT, kind="logql", tier="smb"):
            began = time.monotonic()
            with pytest.raises(qi.QueryBusy) as busy:
                async with qi.slot(TENANT, kind="logql", tier="smb"):
                    pass
            assert 0.25 <= time.monotonic() - began < 2
            assert "1 queries" in str(busy.value) and busy.value.retry_after >= 1
            async with qi.slot(OTHER, kind="logql", tier="smb") as other:  # its own slots
                assert other.waited_ms < 100

    run(go())


def test_a_crashed_holder_frees_its_slot_when_the_lease_ends(monkeypatch):
    monkeypatch.setenv("LOGFORGE_QUERY_MAX_CONCURRENT", "1")
    monkeypatch.setenv("LOGFORGE_QUERY_QUEUE_SECONDS", "0")
    qi._local[TENANT] = {f"lf-{TENANT}-{'0' * 32}": time.time() - 1}  # expired

    async def go():
        async with qi.slot(TENANT, kind="logql", tier="smb"):
            pass

    run(go())


def test_slot_is_released_when_the_query_fails():
    async def go():
        with pytest.raises(RuntimeError):
            async with qi.slot(TENANT, kind="logql", tier="smb"):
                raise RuntimeError("boom")
        assert await qi.running(TENANT) == []

    run(go())


def test_kill_refuses_another_tenants_query():
    class Client:
        commands = []

        def command(self, sql, parameters=None):
            self.commands.append((sql, parameters))

    client = Client()
    assert not qi.kill(client, OTHER, qi.query_id_for(TENANT))
    qid = qi.query_id_for(TENANT)
    assert qi.kill(client, TENANT, qid)
    assert client.commands == [("KILL QUERY WHERE query_id = {qid:String} ASYNC", {"qid": qid})]


def test_router_maps_busy_cancelled_and_memory_errors(monkeypatch):
    from routers import query as q

    monkeypatch.setenv("LOGFORGE_QUERY_MAX_CONCURRENT", "1")
    monkeypatch.setenv("LOGFORGE_QUERY_QUEUE_SECONDS", "0")

    async def tier(_):
        return "smb"

    import query_cost

    monkeypatch.setattr(query_cost, "tier_for", tier)

    async def go():
        async with q.query_slot(TENANT, "logql"):
            with pytest.raises(HTTPException) as e:
                async with q.query_slot(TENANT, "logql"):
                    pass
            assert e.value.status_code == 429 and e.value.headers["Retry-After"]

    run(go())
    with pytest.raises(HTTPException) as e:
        q.raise_for_isolation(Exception("Code: 394. DB::Exception: Query was cancelled. (QUERY_WAS_CANCELLED)"))
    assert e.value.status_code == 409
    with pytest.raises(HTTPException) as e:
        q.raise_for_isolation(Exception("Code: 241. DB::Exception: Memory limit (for query) exceeded"))
    assert e.value.status_code == 400 and "memory" in e.value.detail
    q.raise_for_isolation(Exception("Code: 60. Unknown table"))  # not ours: no exception


def test_cancel_endpoint_hides_other_tenants_queries(monkeypatch):
    from routers import query as q

    monkeypatch.setattr(q, "query_engine", object())
    with pytest.raises(HTTPException) as e:
        run(q.cancel_query(qi.query_id_for(OTHER), customer_id=TENANT))
    assert e.value.status_code == 404


def test_cancel_takes_the_callers_own_uuid(monkeypatch):
    from routers import query as q

    killed = []

    async def cancel(client, tenant, qid):
        killed.append((tenant, qid))
        return True

    monkeypatch.setattr(q, "query_engine", type("E", (), {"client": None})())
    monkeypatch.setattr(qi, "cancel", cancel)
    out = run(q.cancel_query("7f2c1b9e-6a3d-4c5b-9e8f-0a1b2c3d4e5f", customer_id=TENANT))
    assert out["query_id"] == f"lf-{TENANT}-7f2c1b9e6a3d4c5b9e8f0a1b2c3d4e5f"
    assert killed == [(TENANT, out["query_id"])]
    with pytest.raises(HTTPException):
        run(q.cancel_query("not-a-uuid", customer_id=TENANT))
