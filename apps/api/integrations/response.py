"""
Response actions (enterprise plan Phase 4, migration 054, docs/response.md).

Containment acts on systems outside Logforge: suspend a user, isolate a host,
block an address. Every such action, from a playbook or from the API, goes
through execute() here:

1. **Kill switch.** A tenant can stop every response action at once
   (`enabled: false` in its response settings).
2. **Protected targets.** Hosts, users and addresses matching the tenant's
   protected patterns (domain controllers, break-glass accounts, the
   firewall's own address ...) are never acted on.
3. **Rate limit.** At most N actions of each operation per hour per tenant
   (defaults in RATE_LIMITS), so a looping playbook or a noisy rule cannot
   isolate the fleet.
4. **Dry run.** `dry_run: true` checks the target exists and the credentials
   work, through read-only calls, and changes nothing.
5. **Audit.** Every request is recorded (response_actions_mt) with who asked,
   who approved, the target, the outcome and, for reversible operations, the
   state needed to undo it.
6. **Undo.** A reversible operation (suspend user, isolate host, block IP)
   can be undone from its audit entry; an irreversible one (revoke
   sessions, purge a message) says so, before it runs and in the audit.

Approval: a playbook may run a containment step only after an approval step
(playbooks/engine). An action requested through the API runs only when a
second person approves it (approve(): the requester cannot approve their own
request); a dry run needs no approval.

Providers (integrations/response_*.py) declare their operations; each
becomes an integration kind (`okta`, `crowdstrike`, ...) with containment
set, so the playbook engine's approval rule applies to them too.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx

UTC = timezone.utc
TARGET_TYPES = ("user", "host", "ip", "url", "domain", "access_key", "instance", "message", "process", "file", "trail",
                "bucket", "threat")
RATE_LIMITS = {"default": 20, "isolate_host": 10, "contain_host": 10, "disconnect_host": 10, "suspend_user": 20,
               "disable_user": 20, "purge_message": 5, "quarantine_instance": 5}
DEFAULT_PROTECTED = {"host": ["dc*", "*-dc-*", "*domaincontroller*", "*domain-controller*"],
                     "user": ["administrator", "krbtgt", "break-glass*", "breakglass*", "emergency-admin*"],
                     "ip": [], "url": [], "domain": []}
FINAL = ("done", "dry_run", "failed", "refused", "rejected", "undone", "undo_failed")


class ResponseError(ValueError):
    """The action cannot run (refused by a guardrail, bad input); the message says why."""


@dataclass
class OpResult:
    ok: bool
    output: Dict[str, Any] = field(default_factory=dict)
    error: str = ""
    undo_state: Dict[str, Any] = field(default_factory=dict)  # what undo needs (previous groups, a rule id ...)


OpRun = Callable[[Dict[str, Any], Dict[str, str], str, Dict[str, Any], httpx.AsyncClient, bool, Dict[str, Any]],
                 Awaitable[OpResult]]


@dataclass(frozen=True)
class Operation:
    name: str
    target: str
    label: str
    run: OpRun                      # (config, secrets, target, params, http, dry_run, undo_state) -> OpResult
    undo: Optional[str] = None      # the operation that reverses this one; None: irreversible
    note: str = ""                  # what it does, shown before it runs

    @property
    def reversible(self) -> bool:
        return self.undo is not None


@dataclass(frozen=True)
class Provider:
    name: str
    label: str
    config: Tuple[str, ...]
    secrets: Tuple[str, ...]
    operations: Dict[str, Operation]


PROVIDERS: Dict[str, Provider] = {}


def register(provider: Provider) -> Provider:
    """A provider is also an integration kind (containment), so playbooks can use it."""
    from . import actions

    async def runner(config, secrets, inputs, http):
        op = provider.operations.get(str(inputs.get("operation") or inputs.get("action") or ""))
        if op is None:
            return actions.ActionResult(False, error=f"{provider.label}: operation must be one of "
                                                     f"{', '.join(provider.operations)}")
        result = await op.run(config, secrets, str(inputs.get("target") or ""), dict(inputs.get("params") or {}),
                              http, bool(inputs.get("dry_run")), dict(inputs.get("undo_state") or {}))
        return actions.ActionResult(result.ok, output={**result.output, "_undo_state": result.undo_state},
                                    error=result.error)

    PROVIDERS[provider.name] = provider
    actions.KINDS[provider.name] = actions.Kind(provider.name, provider.label, provider.config, provider.secrets,
                                                ("operation", "target", "reason", "params"), runner,
                                                containment=True)
    return provider


def describe() -> List[Dict[str, Any]]:
    return [{"kind": p.name, "label": p.label, "config": list(p.config), "secrets": list(p.secrets),
             "operations": [{"name": o.name, "label": o.label, "target": o.target, "reversible": o.reversible,
                             "undo": o.undo, "note": o.note} for o in p.operations.values()]}
            for p in PROVIDERS.values()]


# -- helpers for providers -----------------------------------------------------------------

_TOKENS: Dict[Tuple[str, str, str], Tuple[float, str]] = {}


async def client_credentials(http: httpx.AsyncClient, token_url: str, client_id: str, client_secret: str,
                             scope: str = "", extra: Optional[Dict[str, str]] = None) -> str:
    """An OAuth2 client-credentials token, cached until a minute before it expires."""
    from .actions import check_url

    key = (token_url, client_id, scope)
    cached = _TOKENS.get(key)
    if cached and cached[0] > time.time() + 60:
        return cached[1]
    check_url(token_url)
    data = {"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret,
            **({"scope": scope} if scope else {}), **(extra or {})}
    response = await http.post(token_url, data=data, timeout=15)
    if response.status_code >= 300:
        raise ResponseError(f"token request failed: HTTP {response.status_code}")
    body = response.json()
    token = body.get("access_token")
    if not token:
        raise ResponseError("the token endpoint returned no access_token")
    _TOKENS[key] = (time.time() + float(body.get("expires_in") or 3600), token)
    return token


async def call(http: httpx.AsyncClient, method: str, url: str, **kw) -> httpx.Response:
    """A request to a provider; HTTP errors become ResponseError with the provider's message."""
    from .actions import TIMEOUT, check_url

    check_url(url)
    try:
        response = await http.request(method, url, timeout=TIMEOUT, **kw)
    except httpx.HTTPError as e:
        raise ResponseError(f"{type(e).__name__}: {e}") from None
    if response.status_code >= 300:
        raise ResponseError(f"HTTP {response.status_code}: {response.text[:300]}")
    return response


def op_error(e: Exception) -> OpResult:
    return OpResult(False, error=str(e))


# -- guardrails ---------------------------------------------------------------------------------

@dataclass
class Settings:
    enabled: bool = True
    protected: Dict[str, List[str]] = field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_PROTECTED.items()})
    rate_limits: Dict[str, int] = field(default_factory=dict)
    updated_by: str = ""

    def limit(self, operation: str) -> int:
        return int(self.rate_limits.get(operation) or RATE_LIMITS.get(operation) or RATE_LIMITS["default"])

    def protected_match(self, target_type: str, target: str) -> Optional[str]:
        value = (target or "").strip().lower()
        if target_type == "host":
            value = value.split(".")[0]  # dc01.corp.example is dc01
        if target_type == "user":
            value = value.split("\\")[-1]
        for pattern in self.protected.get(target_type, []):
            pattern = str(pattern).strip().lower()
            if target_type == "ip" and "/" in pattern:
                try:
                    if ipaddress.ip_address(value) in ipaddress.ip_network(pattern, strict=False):
                        return pattern
                except ValueError:
                    continue
            elif fnmatch.fnmatchcase(value, pattern) or (target_type == "user" and "@" in value
                                                         and fnmatch.fnmatchcase(value.split("@")[0], pattern)):
                return pattern
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {"enabled": self.enabled, "protected": self.protected,
                "rate_limits": {**RATE_LIMITS, **self.rate_limits}, "updated_by": self.updated_by}


class ResponseStore:
    """response_actions_mt and response_settings_mt."""

    COLUMNS = ["tenant_id", "id", "provider", "integration", "operation", "target_type", "target", "reason",
               "params", "status", "reversible", "undo_of", "undo_state", "requested_by", "approved_by", "run_id",
               "output", "error", "dry_run", "created_at", "updated_at"]

    def __init__(self, client):
        self.client = client

    def settings(self, tenant_id: str) -> Settings:
        rows = self.client.query(
            "SELECT argMax(enabled, updated_at), argMax(protected, updated_at), argMax(rate_limits, updated_at), "
            "argMax(updated_by, updated_at) FROM response_settings_mt WHERE tenant_id = {t:String} "
            "GROUP BY tenant_id", parameters={"t": tenant_id}).result_rows
        if not rows:
            return Settings()
        enabled, protected, limits, by = rows[0]
        return Settings(enabled=bool(enabled), protected=json.loads(protected or "{}") or Settings().protected,
                        rate_limits={k: int(v) for k, v in (json.loads(limits or "{}") or {}).items()},
                        updated_by=by)

    def save_settings(self, tenant_id: str, settings: Settings, user: str) -> None:
        for kind, patterns in settings.protected.items():
            if kind not in TARGET_TYPES or not isinstance(patterns, list):
                raise ResponseError(f"protected targets are lists per type ({', '.join(TARGET_TYPES)})")
        if any(not isinstance(v, int) or v < 0 for v in settings.rate_limits.values()):
            raise ResponseError("rate limits are whole numbers of actions per hour")
        self.client.insert("response_settings_mt", [[tenant_id, int(settings.enabled), json.dumps(settings.protected),
                                                     json.dumps(settings.rate_limits), user, datetime.now(UTC)]],
                           column_names=["tenant_id", "enabled", "protected", "rate_limits", "updated_by",
                                         "updated_at"])

    def write(self, row: Dict[str, Any]) -> None:
        row = {**row, "updated_at": datetime.now(UTC)}
        values = []
        for c in self.COLUMNS:
            v = row.get(c)
            if c in ("params", "undo_state", "output"):
                v = json.dumps(v or {}, default=str)
            elif c in ("reversible", "dry_run"):
                v = int(bool(v))
            elif v is None:
                v = "" if c not in ("created_at", "updated_at") else datetime.now(UTC)
            values.append(v)
        self.client.insert("response_actions_mt", [values], column_names=self.COLUMNS)

    def get(self, tenant_id: str, action_id: str) -> Optional[Dict[str, Any]]:
        rows = self.list(tenant_id, action_id=action_id)
        return rows[0] if rows else None

    def list(self, tenant_id: str, limit: int = 100, action_id: Optional[str] = None) -> List[Dict[str, Any]]:
        where = " AND id = {id:String}" if action_id else ""
        cols = ", ".join(f"argMax({c}, updated_at) AS {c}" for c in self.COLUMNS if c not in ("tenant_id", "id"))
        rows = self.client.query(
            f"SELECT id, {cols} FROM response_actions_mt WHERE tenant_id = {{t:String}}{where} GROUP BY id "
            "ORDER BY created_at DESC LIMIT {n:UInt32}",
            parameters={"t": tenant_id, "n": limit, **({"id": action_id} if action_id else {})})
        out = []
        for r in rows.named_results():
            for c in ("params", "undo_state", "output"):
                r[c] = json.loads(r[c] or "{}")
            r["reversible"], r["dry_run"] = bool(r["reversible"]), bool(r["dry_run"])
            out.append(r)
        return out

    def done_last_hour(self, tenant_id: str, operation: str, now: datetime) -> int:
        rows = self.client.query(
            "SELECT count() FROM (SELECT id, argMax(status, updated_at) AS s, argMax(dry_run, updated_at) AS d, "
            "min(created_at) AS c FROM response_actions_mt WHERE tenant_id = {t:String} AND operation = {o:String} "
            "GROUP BY id) WHERE s IN ('done', 'running', 'undone') AND d = 0 AND c > {since:DateTime64(3)}",
            parameters={"t": tenant_id, "o": operation, "since": now - timedelta(hours=1)}).result_rows
        return int(rows[0][0]) if rows else 0


# -- running --------------------------------------------------------------------------------------

def _lookup(integration: Dict[str, Any], operation: str) -> Tuple[Provider, Operation]:
    provider = PROVIDERS.get(integration.get("kind", ""))
    if provider is None:
        raise ResponseError(f"{integration.get('name') or integration.get('kind')} is not a response integration")
    op = provider.operations.get(operation)
    if op is None:
        raise ResponseError(f"{provider.label} has no operation {operation!r} ({', '.join(provider.operations)})")
    return provider, op


def check(store: ResponseStore, tenant_id: str, op: Operation, target: str, dry_run: bool,
          now: datetime) -> None:
    """The guardrails; raises ResponseError (refused) with the reason."""
    settings = store.settings(tenant_id)
    if not target:
        raise ResponseError("no target")
    if not settings.enabled:
        raise ResponseError("response actions are switched off for this tenant (kill switch)")
    pattern = settings.protected_match(op.target, target)
    if pattern:
        raise ResponseError(f"{target} is protected (matches {pattern!r}): Logforge never acts on it")
    if not dry_run and store.done_last_hour(tenant_id, op.name, now) >= settings.limit(op.name):
        raise ResponseError(f"rate limit: at most {settings.limit(op.name)} {op.name} actions per hour")


async def execute(store: ResponseStore, tenant_id: str, integration: Dict[str, Any], operation: str, target: str,
                  *, reason: str = "", params: Optional[Dict[str, Any]] = None, dry_run: bool = False,
                  requested_by: str = "", approved_by: str = "", run_id: str = "", undo_of: str = "",
                  undo_state: Optional[Dict[str, Any]] = None, action_id: Optional[str] = None,
                  http: Optional[httpx.AsyncClient] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Run one operation through the guardrails and record it. Returns the audit entry."""
    from . import actions

    now = now or datetime.now(UTC)
    provider, op = _lookup(integration, operation)
    row = {"tenant_id": tenant_id, "id": action_id or uuid.uuid4().hex, "provider": provider.name,
           "integration": integration.get("name", ""), "operation": op.name, "target_type": op.target,
           "target": target, "reason": reason, "params": params or {}, "reversible": op.reversible,
           "undo_of": undo_of, "requested_by": requested_by, "approved_by": approved_by, "run_id": run_id,
           "dry_run": dry_run, "created_at": now, "status": "running"}
    try:
        check(store, tenant_id, op, target, dry_run, now)
    except ResponseError as e:
        store.write({**row, "status": "refused", "error": str(e)})
        return {**row, "status": "refused", "error": str(e)}
    store.write(row)
    inputs = {"operation": op.name, "target": target, "params": params or {}, "dry_run": dry_run,
              "undo_state": undo_state or {}}
    result = await actions.run(provider.name, integration.get("config") or {}, integration.get("secrets") or {},
                               inputs, {}, http=http, render=False)
    output = dict(result.output)
    state = output.pop("_undo_state", {}) or {}
    status = ("dry_run" if dry_run else "done") if result.ok else "failed"
    final = {**row, "status": status, "output": output, "undo_state": state, "error": result.error}
    store.write(final)
    return final


async def undo(store: ResponseStore, tenant_id: str, action_id: str, integration: Dict[str, Any], user: str,
               http: Optional[httpx.AsyncClient] = None) -> Dict[str, Any]:
    """Reverse a done, reversible action; recorded as its own entry (undo_of), the original marked undone."""
    original = store.get(tenant_id, action_id)
    if original is None:
        raise ResponseError("no such action")
    if original["status"] != "done" or original["dry_run"]:
        raise ResponseError(f"only a done action can be undone (this one is {original['status']})")
    _, op = _lookup(integration, original["operation"])
    if not op.reversible:
        raise ResponseError(f"{op.label} is irreversible: it cannot be undone")
    entry = await execute(store, tenant_id, integration, op.undo, original["target"],
                          reason=f"undo of {action_id}", params=original["params"], requested_by=user,
                          approved_by=user, undo_of=action_id, undo_state=original["undo_state"], http=http)
    store.write({**original, "tenant_id": tenant_id, "status": "undone" if entry["status"] == "done" else "undo_failed",
                 "error": entry.get("error", "")})
    return entry


def request(store: ResponseStore, tenant_id: str, integration: Dict[str, Any], operation: str, target: str,
            reason: str, params: Optional[Dict[str, Any]], user: str) -> Dict[str, Any]:
    """An API-requested action waiting for a second person's approval."""
    provider, op = _lookup(integration, operation)
    now = datetime.now(UTC)
    check(store, tenant_id, op, target, True, now)  # refuse protected targets and the kill switch up front
    row = {"tenant_id": tenant_id, "id": uuid.uuid4().hex, "provider": provider.name,
           "integration": integration.get("name", ""), "operation": op.name, "target_type": op.target,
           "target": target, "reason": reason, "params": params or {}, "reversible": op.reversible,
           "requested_by": user, "status": "requested", "created_at": now}
    store.write(row)
    return row


async def decide(store: ResponseStore, tenant_id: str, action_id: str, integration: Dict[str, Any], user: str,
                 approve: bool, http: Optional[httpx.AsyncClient] = None) -> Dict[str, Any]:
    pending = store.get(tenant_id, action_id)
    if pending is None or pending["status"] != "requested":
        raise ResponseError("no such request waiting for approval")
    if pending["requested_by"] == user:
        raise ResponseError("a request is approved by someone other than the person who made it")
    if not approve:
        store.write({**pending, "tenant_id": tenant_id, "status": "rejected", "approved_by": user})
        return {**pending, "status": "rejected", "approved_by": user}
    return await execute(store, tenant_id, integration, pending["operation"], pending["target"],
                         reason=pending["reason"], params=pending["params"], requested_by=pending["requested_by"],
                         approved_by=user, action_id=action_id, http=http,
                         now=pending["created_at"] if isinstance(pending["created_at"], datetime) else None)


def load_providers() -> None:
    """Import every provider module (each registers itself)."""
    import importlib

    _register_webhook()
    for name in ("response_identity", "response_cloud", "response_endpoint", "response_network", "response_email",
                 "response_velociraptor"):
        try:
            importlib.import_module(f"integrations.{name}")
        except ModuleNotFoundError as e:
            if e.name != f"integrations.{name}":
                raise


def _register_webhook() -> None:
    """The customer's own automation (containment_webhook) through the same guardrails and audit; what it
    does is the customer's, so nothing is assumed reversible."""
    from . import actions

    if "containment_webhook" in PROVIDERS:
        return
    original = actions.KINDS["containment_webhook"]

    def operation(name: str, target: str, label: str) -> Operation:
        async def run(config, secrets, target_value, params, http, dry_run, undo_state):
            result = await original.run(config, secrets, {"action": name, "target": target_value,
                                                          "reason": params.get("reason", ""), "dry_run": dry_run},
                                        http)
            return OpResult(result.ok, result.output, result.error)
        return Operation(name, target, label, run, note="Sent to your automation; Logforge cannot undo it.")

    register(Provider("containment_webhook", original.label, original.config, original.secrets, {o.name: o for o in [
        operation("disable_user", "user", "Disable a user"), operation("block_ip", "ip", "Block an address"),
        operation("isolate_host", "host", "Isolate a host")]}))
