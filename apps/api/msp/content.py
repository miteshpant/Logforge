"""
Shared content for MSSPs (enterprise plan Phase 7, docs/msp.md#shared-content).

A provider publishes its own content as a **provider pack**: the same format as Logforge's packs
(pack.yml, pipelines, Sigma rules with their fixtures, saved searches, dashboards, lookups),
validated the same way, with a version. It then **rolls it out** to the tenants below it, in
stages: a canary list, then a share of the rest, then everyone, or any order of those.

Each tenant gets it through the pack manager (pack_manager.plan/apply), so per-tenant tuning
survives: an object a customer changed is kept ("keep_local"), not overwritten, unless the rollout
is forced, and objects dropped from a version are removed only where nobody changed them.

A tenant can **pin** a pack to a version (its own admins or the provider): rollouts of other
versions skip it, and say so, until the pin is changed.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

MAX_FILES = 500
MAX_BYTES = 5 * 1024 * 1024


class ContentError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def load(pack_id: str, files: Dict[str, str]):
    """A provider pack from its files ({relative path: text}), validated like a built-in pack."""
    from source_packs import PackError, load_catalogue, load_pack

    if not files or len(files) > MAX_FILES or sum(len(v) for v in files.values()) > MAX_BYTES:
        raise ContentError(f"a pack is 1 to {MAX_FILES} files and at most {MAX_BYTES // 1024 // 1024} MB")
    builtin, _ = load_catalogue()
    if pack_id in {p.id for p in builtin}:
        raise ContentError(f"{pack_id} is one of Logforge's own packs: give yours another id")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / pack_id
        for rel, text in files.items():
            path = (root / rel).resolve()
            if root.resolve() not in path.parents or rel.startswith("/") or "\\" in rel:
                raise ContentError(f"{rel!r} is outside the pack")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        try:
            return load_pack(root)
        except PackError as e:
            raise ContentError(f"the pack doesn't validate: {e}") from None


def digest(files: Dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


@dataclass
class Rollout:
    provider_id: str
    id: str
    pack_id: str
    version: str
    stages: List[Dict[str, Any]]  # {"tenants": [...]} | {"percent": 25} | {"all": true}
    force: bool = False
    stage: int = 0  # stages done
    status: str = "running"  # running | paused | done
    results: Dict[str, Dict[str, Any]] = field(default_factory=dict)  # tenant -> outcome
    created_by: str = ""

    def public(self) -> Dict[str, Any]:
        out = asdict(self)
        out["summary"] = summarise(self.results)
        return out


def summarise(results: Dict[str, Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in results.values():
        out[r["outcome"]] = out.get(r["outcome"], 0) + 1
    return out


def stage_tenants(stage: Dict[str, Any], targets: List[str], done: List[str]) -> List[str]:
    """The tenants a stage adds: listed ones, a share of those left (stable order), or all those left."""
    left = [t for t in targets if t not in done]
    if stage.get("tenants"):
        return [t for t in stage["tenants"] if t in left]
    if stage.get("percent"):
        ordered = sorted(left, key=lambda t: hashlib.sha256(t.encode()).hexdigest())
        share = max(1, round(len(targets) * float(stage["percent"]) / 100))
        return ordered[:share]
    if stage.get("all"):
        return left
    raise ContentError("a stage is {tenants: [...]}, {percent: N} or {all: true}")


def validate_stages(stages: List[Dict[str, Any]], targets: List[str]) -> None:
    if not stages or len(stages) > 10:
        raise ContentError("1 to 10 stages")
    for s in stages:
        stage_tenants(s, targets, [])
        bad = [t for t in s.get("tenants") or [] if t not in targets]
        if bad:
            raise ContentError(f"not below this provider: {', '.join(bad[:5])}")
        if s.get("percent") is not None and not 0 < float(s["percent"]) <= 100:
            raise ContentError("percent is between 0 and 100")


class ContentStore:
    def __init__(self, client):
        self.client = client

    # versions
    def publish(self, provider_id: str, pack, files: Dict[str, str], user_id: str) -> Dict[str, Any]:
        if self.version(provider_id, pack.id, pack.version):
            raise ContentError(f"{pack.id} {pack.version} is already published: raise the version", 409)
        self.client.insert("msp_content_mt", [[provider_id, pack.id, pack.version, json.dumps(files), digest(files),
                                               user_id or ""]],
                           column_names=["provider_id", "pack_id", "version", "files", "sha256", "published_by"])
        return {"pack_id": pack.id, "version": pack.version, "sha256": digest(files), **pack.summary()}

    def version(self, provider_id: str, pack_id: str, version: str) -> Optional[Dict[str, str]]:
        rows = self.client.query("SELECT files FROM msp_content_mt WHERE provider_id = {p:String} AND "
                                 "pack_id = {k:String} AND version = {v:String} LIMIT 1",
                                 parameters={"p": provider_id, "k": pack_id, "v": version}).result_rows
        return json.loads(rows[0][0]) if rows else None

    def versions(self, provider_id: str) -> List[Dict[str, Any]]:
        rows = self.client.query("SELECT pack_id, version, sha256, published_by, published_at FROM msp_content_mt "
                                 "WHERE provider_id = {p:String} ORDER BY pack_id, published_at",
                                 parameters={"p": provider_id}).result_rows
        return [dict(zip(["pack_id", "version", "sha256", "published_by", "published_at"], r)) for r in rows]

    # pins
    def pins(self, tenant_id: str) -> Dict[str, str]:
        rows = self.client.query("SELECT pack_id, argMax(version, updated_at) FROM msp_pins_mt "
                                 "WHERE tenant_id = {t:String} GROUP BY pack_id", parameters={"t": tenant_id}).result_rows
        return {r[0]: r[1] for r in rows if r[1]}

    def pin(self, tenant_id: str, pack_id: str, version: str, user_id: str) -> None:
        self.client.insert("msp_pins_mt", [[tenant_id, pack_id, version or "", user_id or ""]],
                           column_names=["tenant_id", "pack_id", "version", "updated_by"])

    # rollouts
    def save_rollout(self, r: Rollout) -> None:
        self.client.insert("msp_rollouts_mt", [[r.provider_id, r.id, json.dumps(asdict(r), default=str)]],
                           column_names=["provider_id", "id", "state"])

    def rollout(self, provider_id: str, rollout_id: str) -> Optional[Rollout]:
        rows = self.client.query("SELECT argMax(state, updated_at) FROM msp_rollouts_mt WHERE provider_id = {p:String} "
                                 "AND id = {i:String} GROUP BY id", parameters={"p": provider_id, "i": rollout_id}).result_rows
        return Rollout(**json.loads(rows[0][0])) if rows else None

    def rollouts(self, provider_id: str) -> List[Rollout]:
        rows = self.client.query("SELECT argMax(state, updated_at) FROM msp_rollouts_mt WHERE provider_id = {p:String} "
                                 "GROUP BY id ORDER BY max(updated_at) DESC LIMIT 100",
                                 parameters={"p": provider_id}).result_rows
        return [Rollout(**json.loads(r[0])) for r in rows]


Installer = Callable[[str, Any, bool], Any]  # (tenant, pack, force) -> awaitable plan.to_public()-like dict


async def install_into(tenant_id: str, pack, force: bool, adapters=None, store=None) -> Dict[str, Any]:
    """Plan and apply the pack in one tenant, keeping that tenant's local changes."""
    import pack_manager
    from pack_adapters import PackStore, default_adapters

    adapters = adapters or default_adapters()
    store = store or PackStore()
    manifest = await store.get(tenant_id, pack.id)
    plan = await pack_manager.plan(pack, manifest, adapters, tenant_id, force=force)
    installed = await pack_manager.apply(plan, adapters, tenant_id, actor=f"pack:{pack.id}@{pack.version}")
    await store.save(tenant_id, installed)
    return plan.to_public()


async def run_stage(r: Rollout, pack, targets: List[str], pins_of: Callable[[str], Dict[str, str]],
                    install: Callable = install_into) -> Rollout:
    """The next stage: install into its tenants; record each outcome."""
    if r.status != "running":
        raise ContentError(f"this rollout is {r.status}", 409)
    if r.stage >= len(r.stages):
        r.status = "done"
        return r
    for tenant in stage_tenants(r.stages[r.stage], targets, list(r.results)):
        pinned = pins_of(tenant).get(r.pack_id)
        if pinned and pinned != r.version:
            r.results[tenant] = {"outcome": "pinned", "detail": f"pinned to {pinned}"}
            continue
        try:
            plan = await install(tenant, pack, r.force)
            counts = plan.get("counts") or {}
            outcome = "conflict" if counts.get("conflict") else "installed"
            r.results[tenant] = {"outcome": outcome, "counts": counts}
        except Exception as e:  # noqa: BLE001 - one customer's failure doesn't stop the others
            r.results[tenant] = {"outcome": "failed", "detail": f"{type(e).__name__}: {str(e)[:200]}"}
    r.stage += 1
    if r.stage >= len(r.stages):
        r.status = "done"
    return r


def new_rollout(provider_id: str, pack_id: str, version: str, stages, force: bool, user_id: str) -> Rollout:
    return Rollout(provider_id, uuid.uuid4().hex, pack_id, version, list(stages), force, created_by=user_id)
