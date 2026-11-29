"""
Tenant hierarchy for MSSPs (enterprise plan Phase 7, docs/msp.md).

    provider  ->  customer  ->  business unit

Each tenant has at most one parent, one level below it (a business unit's parent is a customer,
a customer's a provider). A link carries the child's **consent**: delegated_roles, the tenant
roles the parent's staff may use in the child. Provider analysts then work in their customers'
tenants with no account there:

- a user with no role in tenant T, but with role R in an ancestor A, acts in T with R, if R is
  in the delegated roles of every link from A down to T (so a customer that delegates only
  security_analyst to its provider never gets provider admins as its own admins);
- platform roles are never delegated, and nothing flows upwards: a customer sees nothing of its
  provider or of other customers;
- requests made this way are marked (request.state.delegated_from) and audited as such.

Settings inherit downwards: effective(tenant, key) is the nearest value set on the tenant or
its ancestors, so a provider sets a default (a session policy, AI settings) once and a customer
or business unit overrides it.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

LEVELS = ("provider", "customer", "business_unit")
CACHE_SECONDS = 30
DELEGABLE = ("tenant_admin", "security_analyst", "devops_engineer", "compliance_officer", "viewer")


class HierarchyError(ValueError):
    pass


@dataclass
class Node:
    tenant_id: str
    level: str
    parent_id: str = ""
    delegated_roles: List[str] = field(default_factory=list)
    name: str = ""


class HierarchyStore:
    COLUMNS = ["customer_id", "level", "parent_id", "delegated_roles", "name", "deleted", "updated_by"]

    def __init__(self, client):
        self.client = client

    def all(self) -> Dict[str, Node]:
        latest = ", ".join(f"argMax({c}, updated_at)" for c in self.COLUMNS[1:])
        rows = self.client.query(f"SELECT customer_id, {latest} FROM tenant_hierarchy_mt GROUP BY customer_id").result_rows
        out = {}
        for r in rows:
            row = dict(zip(self.COLUMNS, r))
            if not row["deleted"]:
                out[row["customer_id"]] = Node(row["customer_id"], row["level"], row["parent_id"],
                                               list(row["delegated_roles"]), row["name"])
        return out

    def save(self, node: Node, user_id: str, deleted: bool = False) -> None:
        self.client.insert("tenant_hierarchy_mt", [[node.tenant_id, node.level, node.parent_id, node.delegated_roles,
                                                    node.name, int(deleted), user_id or ""]], column_names=self.COLUMNS)
        invalidate()


_cache: Dict[str, Any] = {}
_lock = threading.Lock()


def invalidate() -> None:
    with _lock:
        _cache.clear()


def tree(load: Callable[[], Dict[str, Node]], now: Optional[float] = None) -> Dict[str, Node]:
    """The whole hierarchy, cached CACHE_SECONDS (it is small: one row per tenant in it)."""
    now = now if now is not None else time.time()
    with _lock:
        if _cache.get("at") and now - _cache["at"] < CACHE_SECONDS:
            return _cache["nodes"]
    try:
        nodes = load()
    except Exception:  # noqa: BLE001 - table missing or database down: no hierarchy, no delegation
        nodes = _cache.get("nodes") or {}
    with _lock:
        _cache.update(at=now, nodes=nodes)
    return nodes


def ancestors(nodes: Dict[str, Node], tenant_id: str) -> List[str]:
    """Parent first, up to the provider."""
    out, seen = [], {tenant_id}
    node = nodes.get(tenant_id)
    while node and node.parent_id:
        if node.parent_id in seen:  # never loop, even on bad data
            break
        out.append(node.parent_id)
        seen.add(node.parent_id)
        node = nodes.get(node.parent_id)
    return out


def descendants(nodes: Dict[str, Node], tenant_id: str) -> List[str]:
    children: Dict[str, List[str]] = {}
    for n in nodes.values():
        if n.parent_id:
            children.setdefault(n.parent_id, []).append(n.tenant_id)
    out, stack = [], list(children.get(tenant_id, []))
    while stack:
        t = stack.pop()
        if t in out or t == tenant_id:
            continue
        out.append(t)
        stack.extend(children.get(t, []))
    return sorted(out)


def validate_link(nodes: Dict[str, Node], node: Node) -> Node:
    if node.level not in LEVELS:
        raise HierarchyError(f"level is one of {', '.join(LEVELS)}")
    bad = [r for r in node.delegated_roles if r not in DELEGABLE]
    if bad:
        raise HierarchyError(f"only tenant roles can be delegated, not {', '.join(bad)}")
    if node.level == "provider":
        if node.parent_id:
            raise HierarchyError("a provider has no parent")
        return node
    if not node.parent_id:
        raise HierarchyError(f"a {node.level} needs a parent")
    parent = nodes.get(node.parent_id)
    if parent is None:
        raise HierarchyError(f"{node.parent_id} isn't in the hierarchy")
    if LEVELS.index(parent.level) != LEVELS.index(node.level) - 1:
        raise HierarchyError(f"a {node.level}'s parent is a {LEVELS[LEVELS.index(node.level) - 1]}, "
                             f"not a {parent.level}")
    if node.tenant_id == node.parent_id or node.tenant_id in ancestors(nodes, node.parent_id):
        raise HierarchyError("that would make a loop")
    below = descendants(nodes, node.tenant_id)
    if below and any(LEVELS.index(nodes[d].level) <= LEVELS.index(node.level) for d in below if d in nodes):
        raise HierarchyError("its children would no longer be below it")
    return node


def delegated_roles(nodes: Dict[str, Node], ancestor: str, tenant_id: str) -> List[str]:
    """The roles ancestor's staff may use in tenant_id: what every link on the way down allows."""
    chain = [tenant_id] + ancestors(nodes, tenant_id)
    if ancestor not in chain[1:]:
        return []
    allowed = set(DELEGABLE)
    for t in chain[:chain.index(ancestor)]:
        allowed &= set(nodes[t].delegated_roles) if t in nodes else set()
    return [r for r in DELEGABLE if r in allowed]


def delegated(nodes: Dict[str, Node], tenant_id: str, roles_in: Callable[[str], List[Dict[str, Any]]]
              ) -> tuple:
    """(roles for tenant_id, ancestor they come from) for a user with no roles there, or ([], "")."""
    for ancestor in ancestors(nodes, tenant_id):
        held = [r for r in roles_in(ancestor) if r.get("tenant_id") == ancestor]
        allowed = set(delegated_roles(nodes, ancestor, tenant_id))
        usable = [{**r, "tenant_id": tenant_id, "delegated_from": ancestor} for r in held
                  if _role(r) in allowed]
        if usable:
            return usable, ancestor
    return [], ""


def _role(r: Dict[str, Any]) -> str:
    role = r.get("role")
    return getattr(role, "value", role)


def operable(nodes: Dict[str, Node], home: str, home_roles: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """Every tenant below home where the user's home roles may be used, with those roles."""
    held = {_role(r) for r in home_roles if r.get("tenant_id") == home}
    out = {}
    for t in descendants(nodes, home):
        roles = [r for r in delegated_roles(nodes, home, t) if r in held]
        if roles:
            out[t] = roles
    return out


def effective(nodes: Dict[str, Node], tenant_id: str, key: str, load: Callable[[str, str], Any]) -> tuple:
    """(value, tenant it came from) for a setting: the tenant's own, else the nearest ancestor's."""
    for t in [tenant_id] + ancestors(nodes, tenant_id):
        value = load(t, key)
        if value is not None:
            return value, t
    return None, ""
