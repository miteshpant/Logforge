"""
Session policies per tenant (enterprise plan Phase 6, docs/enterprise.md#session-policies).

A tenant admin sets, for every request made in the tenant:

- max_session_hours: a session older than this is refused (sign in again). 0 keeps the platform's
  SESSION_EXPIRY_HOURS.
- idle_minutes: a session unused for this long is refused. 0 turns it off.
- allowed_networks: CIDRs requests must come from (sessions and API keys alike). Empty allows any.
  The address is the connection's, or the one a trusted proxy forwards (uvicorn --proxy-headers
  with --forwarded-allow-ips): never a header a client could set itself.
- require_mfa: password sessions need two-step sign-in turned on (enrolment stays reachable:
  /v1/auth/* is exempt). Single sign-on sessions rely on the IdP's MFA.
- elevation: which roles can be requested just in time, for how long, and whether a second
  admin approves (access/elevation.py).

check() is pure: the middleware passes the token's claims, the address, whether MFA is on, and
the idle clock (IdleClock: Redis when configured, else this process).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

DEFAULT_POLICY: Dict[str, Any] = {
    "max_session_hours": 0, "idle_minutes": 0, "allowed_networks": [], "require_mfa": False,
    "elevation": {"enabled": True, "roles": ["tenant_admin"], "max_minutes": 60, "require_approval": True},
}
MAX_ELEVATION_MINUTES = 8 * 60
CACHE_SECONDS = 30


class PolicyError(ValueError):
    pass


def validate(policy: Dict[str, Any]) -> Dict[str, Any]:
    """A complete, checked policy from what an admin sent (missing keys take the defaults)."""
    from sso.oidc import TENANT_ROLES

    out = json.loads(json.dumps(DEFAULT_POLICY))
    for key in ("max_session_hours", "idle_minutes"):
        if key in policy:
            value = policy[key]
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 24 * 30 * (60 if key == "idle_minutes" else 1):
                raise PolicyError(f"{key} must be a whole number, 0 for off")
            out[key] = value
    if "allowed_networks" in policy:
        networks = policy["allowed_networks"]
        if not isinstance(networks, list) or len(networks) > 100:
            raise PolicyError("allowed_networks is a list of up to 100 CIDRs")
        parsed = []
        for n in networks:
            try:
                parsed.append(str(ipaddress.ip_network(str(n).strip(), strict=False)))
            except ValueError:
                raise PolicyError(f"{n!r} is not a network (e.g. 203.0.113.0/24)") from None
        out["allowed_networks"] = parsed
    if "require_mfa" in policy:
        out["require_mfa"] = bool(policy["require_mfa"])
    elevation = policy.get("elevation") or {}
    if not isinstance(elevation, dict):
        raise PolicyError("elevation is an object")
    for key in ("enabled", "require_approval"):
        if key in elevation:
            out["elevation"][key] = bool(elevation[key])
    if "roles" in elevation:
        roles = elevation["roles"]
        if not isinstance(roles, list) or any(r not in TENANT_ROLES for r in roles):
            raise PolicyError(f"elevation roles must be tenant roles ({', '.join(TENANT_ROLES)})")
        out["elevation"]["roles"] = list(dict.fromkeys(roles))
    if "max_minutes" in elevation:
        minutes = elevation["max_minutes"]
        if not isinstance(minutes, int) or isinstance(minutes, bool) or not 5 <= minutes <= MAX_ELEVATION_MINUTES:
            raise PolicyError(f"elevation max_minutes is between 5 and {MAX_ELEVATION_MINUTES}")
        out["elevation"]["max_minutes"] = minutes
    return out


def network_allowed(policy: Dict[str, Any], address: Optional[str]) -> bool:
    networks = policy.get("allowed_networks") or []
    if not networks:
        return True
    try:
        ip = ipaddress.ip_address((address or "").strip())
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return any(ip in ipaddress.ip_network(n, strict=False) for n in networks)


class IdleClock:
    """When each session was last used. Keys are hashes of the token, never the token."""

    def __init__(self):
        self._seen: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._redis = None
        if os.getenv("LOGFORGE_SESSION_IDLE_STORE", "").lower() == "redis":
            import redis

            self._redis = redis.Redis(host=os.getenv("REDIS_HOST", "localhost"), port=int(os.getenv("REDIS_PORT", "6379")),
                                      password=os.getenv("REDIS_PASSWORD") or None, socket_timeout=2,
                                      socket_connect_timeout=2)

    @staticmethod
    def key(token: str) -> str:
        return "session:last:" + hashlib.sha256(token.encode()).hexdigest()[:40]

    def touch(self, token: str, idle_seconds: int, now: float) -> Optional[float]:
        """The previous use (None if unknown), recording this one."""
        key = self.key(token)
        if self._redis is not None:
            previous = self._redis.getset(key, str(now))
            self._redis.expire(key, idle_seconds * 2)
            return float(previous) if previous else None
        with self._lock:
            if len(self._seen) > 100_000:
                self._seen = {k: v for k, v in self._seen.items() if now - v < idle_seconds * 2}
            previous = self._seen.get(key)
            self._seen[key] = now
            return previous


_IDLE: Optional[IdleClock] = None


def idle_clock() -> IdleClock:
    global _IDLE
    if _IDLE is None:
        _IDLE = IdleClock()
    return _IDLE


def check(policy: Dict[str, Any], *, claims: Optional[Dict[str, Any]], token: str, address: Optional[str],
          path: str, is_api_key: bool, mfa_on: Callable[[], bool], clock: Optional[IdleClock] = None,
          now: Optional[float] = None) -> Optional[str]:
    """Why the request is refused under the tenant's policy, or None."""
    now = now if now is not None else time.time()
    if not network_allowed(policy, address):
        return "this organisation only allows access from its own networks"
    if is_api_key or claims is None:
        return None
    issued = float(claims.get("auth_time") or claims.get("iat") or 0)  # refreshes keep the sign-in time
    hours = int(policy.get("max_session_hours") or 0)
    if hours and now - issued > hours * 3600:
        return f"sessions in this organisation last at most {hours} hour(s): sign in again"
    idle = int(policy.get("idle_minutes") or 0)
    if idle:
        previous = (clock or idle_clock()).touch(token, idle * 60, now)
        last = previous if previous is not None else float(claims.get("iat") or 0)
        if now - last > idle * 60:
            return f"signed out after {idle} minute(s) without activity: sign in again"
    if policy.get("require_mfa") and claims.get("amr") != "sso" and not path.startswith("/v1/auth/"):
        if not mfa_on():
            return "this organisation requires two-step sign-in: turn it on under your account settings"
    return None


class PolicyStore:
    def __init__(self, client):
        self.client = client

    def own(self, tenant_id: str) -> Optional[Dict[str, Any]]:
        rows = self.client.query("SELECT argMax(policy, updated_at) FROM access_policies_mt "
                                 "WHERE customer_id = {t:String} GROUP BY customer_id",
                                 parameters={"t": tenant_id}).result_rows
        return validate(json.loads(rows[0][0])) if rows else None

    def get(self, tenant_id: str) -> Dict[str, Any]:
        """The tenant's policy; without one, the nearest ancestor's in an MSSP hierarchy (msp/hierarchy.py)."""
        return self.resolve(tenant_id)[0]

    def resolve(self, tenant_id: str) -> tuple:
        """(policy, the tenant it was set on, or "" for the defaults)."""
        own = self.own(tenant_id)
        if own is not None:
            return own, tenant_id
        try:
            from msp import hierarchy

            nodes = hierarchy.tree(lambda: hierarchy.HierarchyStore(self.client).all())
            value, source = hierarchy.effective(nodes, tenant_id, "session_policy",
                                                lambda t, _k: self.own(t) if t != tenant_id else None)
        except Exception:  # noqa: BLE001 - no hierarchy table: the tenant's own or the defaults
            value, source = None, ""
        return (value, source) if value is not None else (validate({}), "")

    def save(self, tenant_id: str, policy: Dict[str, Any], user_id: str) -> Dict[str, Any]:
        checked = validate(policy)
        self.client.insert("access_policies_mt", [[tenant_id, json.dumps(checked), user_id or ""]],
                           column_names=["customer_id", "policy", "updated_by"])
        _CACHE.pop(tenant_id, None)
        return checked


_CACHE: Dict[str, tuple] = {}


def cached_policy(tenant_id: str, load: Callable[[str], Dict[str, Any]], now: Optional[float] = None) -> Dict[str, Any]:
    """The tenant's policy, re-read every CACHE_SECONDS. Unreadable means the defaults (nothing extra
    enforced) and is logged: the platform's own session rules still apply."""
    now = now if now is not None else time.time()
    hit = _CACHE.get(tenant_id)
    if hit and now - hit[0] < CACHE_SECONDS:
        return hit[1]
    try:
        policy = load(tenant_id)
    except Exception as e:  # noqa: BLE001 - table missing (migration 056 not applied) or ClickHouse down
        import logging

        logging.getLogger(__name__).warning("access policy for %s unreadable: %s", tenant_id, type(e).__name__)
        policy = hit[1] if hit else validate({})
    _CACHE[tenant_id] = (now, policy)
    return policy


def list_unexpired(roles: List[Dict[str, Any]], now: Optional[float] = None) -> List[Dict[str, Any]]:
    """Role rows whose expires_at has not passed (a just-in-time grant stops at once, cache or not)."""
    from datetime import datetime, timezone

    now_dt = datetime.fromtimestamp(now if now is not None else time.time(), tz=timezone.utc)
    out = []
    for r in roles:
        expires = r.get("expires_at") if isinstance(r, dict) else None
        if expires:
            if isinstance(expires, str):
                try:
                    expires = datetime.fromisoformat(expires.replace("Z", "+00:00"))
                except ValueError:
                    continue
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if expires <= now_dt:
                continue
        out.append(r)
    return out
