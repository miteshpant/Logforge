"""
Just-in-time elevated access (enterprise plan Phase 6, docs/enterprise.md#just-in-time-admin-access).

Nobody needs to hold tenant_admin all the time. A member asks for a role (one the tenant's
policy lists) for some minutes (up to the policy's maximum), with a reason:

- With approval required (the default), another person holding tenant_admin in the tenant
  approves or denies it. Nobody approves their own request.
- Approved, it is a role assignment with expires_at: the permission check stops honouring it
  at that moment (access/policy.list_unexpired filters every request's roles, cache or not).
- Its holder or an admin can end it early (revoke). Every step is a new row in
  access_elevations_mt, so who asked, why, who approved and when it ended stays on record.

Requests for a role the member already holds are refused (there is nothing to elevate), as
are platform roles (not grantable by a tenant).
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

COLUMNS = ["customer_id", "id", "user_id", "user_email", "role", "reason", "minutes", "status", "requested_at",
           "decided_by", "decided_at", "expires_at", "note"]
APPROVER_ROLE = "tenant_admin"


class ElevationError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class Elevation:
    customer_id: str
    id: str
    user_id: str
    user_email: str
    role: str
    reason: str
    minutes: int
    status: str
    requested_at: datetime
    decided_by: str = ""
    decided_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    note: str = ""
    history: List[Dict[str, Any]] = field(default_factory=list)

    def effective_status(self, now: datetime) -> str:
        if self.status == "active" and self.expires_at and _utc(self.expires_at) <= now:
            return "expired"
        if self.status == "pending" and now - _utc(self.requested_at) > timedelta(hours=24):
            return "expired"  # unanswered for a day
        return self.status

    def to_dict(self, now: datetime) -> Dict[str, Any]:
        out = asdict(self)
        out["status"] = self.effective_status(now)
        for key in ("requested_at", "decided_at", "expires_at"):
            out[key] = _utc(out[key]).isoformat() if out[key] else None
        for h in out["history"]:
            h.update({k: _utc(v).isoformat() if isinstance(v, datetime) else v for k, v in h.items()})
        return out


def _utc(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


class ElevationStore:
    def __init__(self, client):
        self.client = client

    def append(self, e: Elevation) -> None:
        row = [getattr(e, c) for c in COLUMNS]
        self.client.insert("access_elevations_mt", [row], column_names=COLUMNS)

    def _load(self, where: str, params: Dict[str, Any]) -> List[Elevation]:
        rows = self.client.query(f"SELECT {', '.join(COLUMNS)}, updated_at FROM access_elevations_mt {where} "
                                 "ORDER BY id, updated_at", parameters=params).result_rows
        by_id: Dict[str, Elevation] = {}
        for r in rows:
            data = dict(zip(COLUMNS, r[:-1]))
            history = by_id[data["id"]].history if data["id"] in by_id else []
            history.append({"status": data["status"], "by": data["decided_by"] or data["user_id"], "at": r[-1],
                            "note": data["note"]})
            by_id[data["id"]] = Elevation(**data, history=history)
        return sorted(by_id.values(), key=lambda e: e.requested_at, reverse=True)

    def get(self, tenant_id: str, elevation_id: str) -> Optional[Elevation]:
        found = self._load("WHERE customer_id = {t:String} AND id = {id:String}", {"t": tenant_id, "id": elevation_id})
        return found[0] if found else None

    def list(self, tenant_id: str, user_id: Optional[str] = None, days: int = 30) -> List[Elevation]:
        where = "WHERE customer_id = {t:String} AND requested_at > now() - INTERVAL {d:UInt32} DAY"
        params: Dict[str, Any] = {"t": tenant_id, "d": days}
        if user_id:
            where += " AND user_id = {u:String}"
            params["u"] = user_id
        return self._load(where, params)


def _role_names(roles) -> set:
    out = set()
    for r in roles or []:
        role = r.get("role") if isinstance(r, dict) else getattr(r, "role", None)
        out.add(getattr(role, "value", role))
    return out


class Elevations:
    """The rules, over a store, the role service and the tenant's policy (all injectable)."""

    def __init__(self, store: ElevationStore, roles, policy: Dict[str, Any],
                 invalidate: Optional[Callable[[str, str], Any]] = None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.store, self.roles, self.policy, self.now = store, roles, policy.get("elevation") or {}, now
        self.invalidate = invalidate

    async def _refresh(self, user_id: str, tenant_id: str) -> None:
        if self.invalidate:
            await self.invalidate(user_id, tenant_id)

    def _require(self, tenant_id: str, elevation_id: str) -> Elevation:
        e = self.store.get(tenant_id, elevation_id)
        if not e:
            raise ElevationError("No such request", 404)
        return e

    async def request(self, tenant_id: str, user_id: str, email: str, held_roles, role: str, minutes: int,
                      reason: str) -> Elevation:
        if not self.policy.get("enabled", True):
            raise ElevationError("just-in-time access is turned off in this organisation", 403)
        if role not in (self.policy.get("roles") or []):
            raise ElevationError(f"{role} can't be requested here (allowed: {', '.join(self.policy.get('roles') or [])})")
        limit = int(self.policy.get("max_minutes") or 60)
        if not 5 <= minutes <= limit:
            raise ElevationError(f"ask for between 5 and {limit} minutes")
        if len((reason or "").strip()) < 10:
            raise ElevationError("say why (at least 10 characters): it is kept with the request")
        if role in _role_names(held_roles):
            raise ElevationError(f"you already hold {role}")
        if any(e.user_id == user_id and e.role == role and e.effective_status(self.now()) in ("pending", "active")
               for e in self.store.list(tenant_id, user_id, days=2)):
            raise ElevationError(f"you already have an open request for {role}", 409)
        e = Elevation(tenant_id, uuid.uuid4().hex, user_id, email, role, reason.strip()[:1000], minutes, "pending",
                      self.now())
        self.store.append(e)
        if not self.policy.get("require_approval", True):
            return await self._grant(e, "policy: no approval required", "")
        return e

    async def _grant(self, e: Elevation, approver: str, note: str) -> Elevation:
        from models import UserRole

        now = self.now()
        e.status, e.decided_by, e.decided_at, e.note = "active", approver, now, note[:500]
        e.expires_at = now + timedelta(minutes=e.minutes)
        await self.roles.assign_role(user_id=e.user_id, tenant_id=e.customer_id, role=UserRole(e.role),
                                     granted_by=f"jit:{e.id}", expires_at=e.expires_at)
        self.store.append(e)
        await self._refresh(e.user_id, e.customer_id)
        return e

    async def approve(self, tenant_id: str, elevation_id: str, approver_id: str, approver_roles, note: str = ""
                      ) -> Elevation:
        e = self._require(tenant_id, elevation_id)
        if APPROVER_ROLE not in _role_names(approver_roles):
            raise ElevationError(f"only a {APPROVER_ROLE} approves elevated access", 403)
        if approver_id == e.user_id:
            raise ElevationError("nobody approves their own request", 403)
        if e.effective_status(self.now()) != "pending":
            raise ElevationError(f"this request is {e.effective_status(self.now())}", 409)
        return await self._grant(e, approver_id, note)

    async def deny(self, tenant_id: str, elevation_id: str, approver_id: str, approver_roles, note: str = ""
                   ) -> Elevation:
        e = self._require(tenant_id, elevation_id)
        if APPROVER_ROLE not in _role_names(approver_roles) or approver_id == e.user_id:
            raise ElevationError(f"only another {APPROVER_ROLE} can deny this request", 403)
        if e.effective_status(self.now()) != "pending":
            raise ElevationError(f"this request is {e.effective_status(self.now())}", 409)
        e.status, e.decided_by, e.decided_at, e.note = "denied", approver_id, self.now(), note[:500]
        self.store.append(e)
        return e

    async def revoke(self, tenant_id: str, elevation_id: str, by_id: str, by_roles, note: str = "") -> Elevation:
        """End it early: its holder, or a tenant_admin (a pending request is withdrawn the same way)."""
        from models import UserRole

        e = self._require(tenant_id, elevation_id)
        if by_id != e.user_id and APPROVER_ROLE not in _role_names(by_roles):
            raise ElevationError("only its holder or a tenant_admin ends elevated access", 403)
        status = e.effective_status(self.now())
        if status not in ("pending", "active"):
            raise ElevationError(f"this request is {status}", 409)
        if status == "active":
            await self.roles.remove_role(e.user_id, tenant_id, UserRole(e.role))
        e.status, e.decided_by, e.decided_at, e.note = "revoked", by_id, self.now(), note[:500]
        e.expires_at = self.now() if status == "active" else e.expires_at
        self.store.append(e)
        await self._refresh(e.user_id, tenant_id)
        return e
