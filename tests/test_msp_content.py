"""MSSP shared content: provider packs and staged rollouts (apps/api/msp/content.py)."""

import asyncio
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))

from msp import content as c  # noqa: E402


def provider_pack(version="1.0.0"):
    """Logforge's Linux pack, re-identified as a provider's own pack."""
    src = ROOT / "packages" / "packs" / "linux"
    files = {str(p.relative_to(src)): p.read_text().replace("linux-", "guardian-linux-")
             for p in src.rglob("*") if p.is_file()}
    files["pack.yml"] = files["pack.yml"].replace("id: linux", "id: guardian-linux", 1).replace(
        "version: 1.1.0", f"version: {version}", 1)
    return files


def test_load_validates_like_builtin_packs():
    pack = c.load("guardian-linux", provider_pack())
    assert pack.id == "guardian-linux" and pack.version == "1.0.0" and pack.rules
    with pytest.raises(c.ContentError, match="Logforge's own"):
        c.load("linux", provider_pack())
    bad = provider_pack()
    bad["pack.yml"] = bad["pack.yml"].replace("version: 1.0.0", "version: one")
    with pytest.raises(c.ContentError, match="doesn't validate"):
        c.load("guardian-linux", bad)
    with pytest.raises(c.ContentError, match="outside the pack"):
        c.load("guardian-linux", {**provider_pack(), "../../evil.yml": "x"})


def test_stages():
    targets = [f"t{i}" for i in range(10)]
    assert c.stage_tenants({"tenants": ["t3", "t99"]}, targets, []) == ["t3"]
    quarter = c.stage_tenants({"percent": 25}, targets, ["t3"])
    assert len(quarter) == 2 and "t3" not in quarter
    assert quarter == c.stage_tenants({"percent": 25}, targets, ["t3"])  # stable
    assert sorted(c.stage_tenants({"all": True}, targets, ["t3"] + quarter)) == sorted(set(targets) - {"t3", *quarter})
    for bad in ([], [{"nothing": 1}], [{"tenants": ["outsider"]}], [{"percent": 150}]):
        with pytest.raises(c.ContentError):
            c.validate_stages(bad, targets)


def test_rollout_runs_stage_by_stage_and_respects_pins():
    pack = c.load("guardian-linux", provider_pack())
    installed = []

    async def install(tenant, pack_, force):
        if tenant == "broken":
            raise RuntimeError("database down")
        installed.append(tenant)
        return {"counts": {"create": 12, "conflict": 1 if tenant == "acme-eu" else 0}}

    targets = ["acme", "acme-eu", "broken", "globex", "pinned"]
    pins = {"pinned": {"guardian-linux": "0.9.0"}}
    r = c.new_rollout("mssp", "guardian-linux", "1.0.0", [{"tenants": ["acme"]}, {"all": True}], False, "u1")
    r = asyncio.run(c.run_stage(r, pack, targets, lambda t: pins.get(t, {}), install))
    assert installed == ["acme"] and r.stage == 1 and r.status == "running"
    r = asyncio.run(c.run_stage(r, pack, targets, lambda t: pins.get(t, {}), install))
    assert r.status == "done" and r.results["pinned"] == {"outcome": "pinned", "detail": "pinned to 0.9.0"}
    assert r.results["broken"]["outcome"] == "failed" and r.results["acme-eu"]["outcome"] == "conflict"
    assert r.public()["summary"] == {"installed": 2, "conflict": 1, "failed": 1, "pinned": 1}
    with pytest.raises(c.ContentError, match="paused"):
        r.status = "paused"
        asyncio.run(c.run_stage(r, pack, targets, lambda t: {}, install))


def test_install_into_keeps_local_changes():
    """Through the real pack manager, with in-memory adapters: a tenant's own edit survives an upgrade."""
    import pack_manager

    class Mem:
        def __init__(self):
            self.objects = {}

        async def prepare(self, t, p):
            return None

        async def current(self, t, key, ref):
            return self.objects.get((t, key))

        async def write(self, t, key, definition, ref, pack):
            self.objects[(t, key)] = definition
            return key

        async def delete(self, t, key, ref):
            self.objects.pop((t, key), None)

        async def finish(self, t):
            return None

    class Store:
        def __init__(self):
            self.m = {}

        async def get(self, t, pid):
            return self.m.get((t, pid))

        async def save(self, t, manifest, removed=False):
            self.m[(t, manifest.pack_id)] = manifest

    kinds = {"pipeline", "rule", "search", "dashboard", "lookup"}
    adapters, store = {k: Mem() for k in kinds}, Store()
    v1 = c.load("guardian-linux", provider_pack("1.0.0"))
    first = asyncio.run(c.install_into("acme", v1, False, adapters, store))
    assert first["counts"]["create"] > 0
    rule_key = next(k for (t, k) in adapters["rule"].objects)
    adapters["rule"].objects[("acme", rule_key)] = {**adapters["rule"].objects[("acme", rule_key)], "level": "low"}
    v2 = c.load("guardian-linux", provider_pack("1.1.0"))
    second = asyncio.run(c.install_into("acme", v2, False, adapters, store))
    assert second["counts"]["keep_local"] == 1
    assert adapters["rule"].objects[("acme", rule_key)]["level"] == "low"  # the customer's tuning kept
    assert pack_manager  # the same manager the Packs page uses
