"""
Learned peer groups (enterprise plan 3.3, migration 052, docs/entities.md#peer-groups).

Behaviour baselines flag a user whose spread today (hosts touched) is far
above its peers'. Peers used to be every user of the tenant, so an
administrator always looked unusual next to sales. Each user now gets a peer
group, the first of these that has at least MIN_MEMBERS members:

1. **Directory: department.** `attrs.department` on the user's events (Zscaler
   NSS sends it; any pipeline can set it).
2. **Directory: group.** The smallest group the user is a member of, from
   Group Management events (OCSF class 3006: Windows 4728/4732/4756 and the
   like; a later removal takes the user out), with at most MAX_GROUP members
   (Domain Users says nothing).
3. **Activity.** Users clustered by the services their events come from over
   the last 30 days (entity_activity, migration 051): two users are linked when
   the Jaccard similarity of those sets is at least JACCARD, ignoring services
   most users have (they say nothing about a role); a cluster is a connected
   group of linked users.

Users with none of these keep being compared with everyone. Names are matched
case-insensitively, without a DOMAIN\\ prefix or an @domain suffix, so
"ACME\\dana", "dana" and "dana@acme.example" are one user.

A daily refresh (with the entity activity job) writes entity_peer_groups_mt.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

MIN_MEMBERS = 5
MAX_GROUP = 500
JACCARD = 0.5
COMMON_SHARE = 0.8      # a service nearly all users have (a VPN, SSO) is left out of the similarity
MAX_CLUSTER_USERS = 20_000
DIRECTORY_DAYS = 90
ACTIVITY_DAYS = 30
REFRESH = timedelta(hours=24)
UTC = timezone.utc


def norm(user: Optional[str]) -> str:
    u = (user or "").strip().lower()
    if "\\" in u:
        u = u.split("\\", 1)[1]
    if "@" in u:
        u = u.split("@", 1)[0]
    return u


# -- assignment (pure) -----------------------------------------------------------------

def cluster(services: Dict[str, Set[str]], threshold: float = JACCARD, common_share: float = COMMON_SHARE,
            population: Optional[Dict[str, Set[str]]] = None) -> Dict[str, Tuple[int, List[str]]]:
    """user -> (cluster number, the cluster's most shared services), by Jaccard similarity of service sets.
    A service is common (left out) when more than common_share of `population` (default: these users) has it."""
    users = [u for u, s in services.items() if s]
    if not users:
        return {}
    everyone = [s for s in (population or services).values() if s]
    counts: Dict[str, int] = defaultdict(int)
    for user_services in everyone:
        for s in user_services:
            counts[s] += 1
    common = {s for s, n in counts.items() if n > common_share * len(everyone) and len(everyone) >= 2 * MIN_MEMBERS}
    feats = {u: frozenset(services[u] - common) for u in users}
    parent = {u: u for u in users}

    def find(u: str) -> str:
        while parent[u] != u:
            parent[u] = parent[parent[u]]
            u = parent[u]
        return u

    by_service: Dict[str, List[str]] = defaultdict(list)
    for u in users:
        for s in feats[u]:
            by_service[s].append(u)
    seen: Set[Tuple[str, str]] = set()
    for members in by_service.values():
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                pair = (a, b) if a < b else (b, a)
                if pair in seen:
                    continue
                seen.add(pair)
                fa, fb = feats[a], feats[b]
                if len(fa & fb) / len(fa | fb) >= threshold and find(a) != find(b):
                    parent[find(a)] = find(b)
    roots: Dict[str, List[str]] = defaultdict(list)
    for u in users:
        roots[find(u)].append(u)
    out: Dict[str, Tuple[int, List[str]]] = {}
    for number, (_, members) in enumerate(sorted(roots.items(), key=lambda kv: (-len(kv[1]), kv[0]))):
        tally: Dict[str, int] = defaultdict(int)
        for m in members:
            for s in feats[m]:
                tally[s] += 1
        top = [s for s, _ in sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))[:3]]
        for m in members:
            out[m] = (number, top)
    return out


def assign(departments: Dict[str, str], groups: Dict[str, Set[str]], services: Dict[str, Set[str]],
           min_members: int = MIN_MEMBERS) -> Dict[str, Dict[str, Any]]:
    """user -> {peer_group, source, members}. Keys are normalised names."""
    out: Dict[str, Dict[str, Any]] = {}
    by_department: Dict[str, Set[str]] = defaultdict(set)
    for user, dept in departments.items():
        by_department[dept].add(user)
    by_group: Dict[str, Set[str]] = defaultdict(set)
    for user, names in groups.items():
        for g in names:
            by_group[g].add(user)
    for user, dept in departments.items():
        if len(by_department[dept]) >= min_members:
            out[user] = {"peer_group": f"department: {dept}", "source": "directory",
                         "members": len(by_department[dept])}
    for user, names in groups.items():
        if user in out:
            continue
        usable = [g for g in names if min_members <= len(by_group[g]) <= MAX_GROUP]
        if usable:
            g = min(usable, key=lambda name: (len(by_group[name]), name))
            out[user] = {"peer_group": f"group: {g}", "source": "directory", "members": len(by_group[g])}
    rest = {u: s for u, s in services.items() if u not in out}
    if len(rest) > MAX_CLUSTER_USERS:
        logger.warning("peer groups: %d users without a directory group, clustering the first %d",
                       len(rest), MAX_CLUSTER_USERS)
        rest = dict(list(rest.items())[:MAX_CLUSTER_USERS])
    clusters = cluster(rest, population=services)
    sizes: Dict[int, int] = defaultdict(int)
    for number, _ in clusters.values():
        sizes[number] += 1
    for user, (number, top) in clusters.items():
        if sizes[number] >= min_members:
            out[user] = {"peer_group": "activity: " + (", ".join(top) or f"cluster {number}"), "source": "activity",
                         "members": sizes[number]}
    return out


# -- reading the tenant's data -------------------------------------------------------------

class PeerGroupStore:
    def __init__(self, client):
        self.client = client

    def directory(self, tenant_id: str, since: datetime) -> Tuple[Dict[str, str], Dict[str, Set[str]]]:
        params = {"t": tenant_id, "s": since}
        departments: Dict[str, str] = {}
        for user, dept in self.client.query(
                "SELECT if(user_id != '', user_id, JSONExtractString(attrs, 'user')) AS u, "
                "argMax(JSONExtractString(attrs, 'department'), ts) FROM logs_raw_mt "
                "WHERE customer_id = {t:String} AND ts >= {s:DateTime64(3, 'UTC')} "
                "AND JSONExtractString(attrs, 'department') != '' AND u != '' GROUP BY u",
                parameters=params).result_rows:
            if norm(user):
                departments[norm(user)] = dept
        groups: Dict[str, Set[str]] = defaultdict(set)
        for user, group, last in self.client.query(
                "SELECT JSONExtractString(attrs, 'ocsf', 'user', 'name') AS u, "
                "JSONExtractString(attrs, 'ocsf', 'group', 'name') AS g, "
                "argMax(JSONExtractString(attrs, 'ocsf', 'activity_name'), ts) FROM logs_raw_mt "
                "WHERE customer_id = {t:String} AND ts >= {s:DateTime64(3, 'UTC')} "
                "AND JSONExtractInt(attrs, 'ocsf', 'class_uid') = 3006 AND u != '' AND g != '' GROUP BY u, g",
                parameters=params).result_rows:
            if last == "Add User" and norm(user):
                groups[norm(user)].add(group)
        return departments, dict(groups)

    def services(self, tenant_id: str, since: datetime) -> Dict[str, Set[str]]:
        out: Dict[str, Set[str]] = defaultdict(set)
        for user, services in self.client.query(
                "SELECT value, groupUniqArray(service) FROM entity_activity_hourly_mt "
                "WHERE customer_id = {t:String} AND entity_type = 'user' AND hour >= {s:DateTime('UTC')} "
                "GROUP BY value", parameters={"t": tenant_id, "s": since}).result_rows:
            if norm(user):
                out[norm(user)] |= set(services)
        return dict(out)

    def write(self, tenant_id: str, groups: Dict[str, Dict[str, Any]]) -> None:
        now = datetime.now(UTC)
        rows = [[tenant_id, "user", user, g["peer_group"], g["source"], int(g["members"]), now]
                for user, g in groups.items()]
        if rows:
            self.client.insert("entity_peer_groups_mt", rows,
                               column_names=["customer_id", "entity_type", "value", "peer_group", "source", "members",
                                             "computed_at"])

    def refresh(self, tenant_id: str, now: Optional[datetime] = None) -> Dict[str, Dict[str, Any]]:
        now = now or datetime.now(UTC)
        departments, groups = self.directory(tenant_id, now - timedelta(days=DIRECTORY_DAYS))
        assigned = assign(departments, groups, self.services(tenant_id, now - timedelta(days=ACTIVITY_DAYS)))
        self.write(tenant_id, assigned)
        return assigned


def refresh_due(client, now: Optional[datetime] = None) -> int:
    """Refresh every active tenant whose groups are older than REFRESH (blocking). Tenants refreshed."""
    now = now or datetime.now(UTC)
    store = PeerGroupStore(client)
    tenants = [r[0] for r in client.query(
        "SELECT DISTINCT customer_id FROM entity_activity_hourly_mt WHERE hour >= {s:DateTime('UTC')}",
        parameters={"s": now - timedelta(days=1)}).result_rows]
    last = dict(client.query("SELECT customer_id, max(computed_at) FROM entity_peer_groups_mt GROUP BY customer_id"
                             ).result_rows)
    done = 0
    for tenant in tenants:
        at = last.get(tenant)
        if at is not None and (at if at.tzinfo else at.replace(tzinfo=UTC)) > now - REFRESH:
            continue
        try:
            store.refresh(tenant, now)
            done += 1
        except Exception as e:  # one tenant's failure doesn't stop the others
            logger.warning("peer groups for %s failed: %s", tenant, e)
    return done


async def groups_for(db, tenant_id: str, etype: str) -> Dict[str, Tuple[str, int]]:
    """normalised value -> (peer group, members), for BaselineStore (empty when there are none)."""
    if etype != "user":
        return {}
    rows = await db.fetch_all(
        "SELECT value, argMax(peer_group, computed_at) AS g, argMax(members, computed_at) AS n "
        "FROM entity_peer_groups_mt WHERE customer_id = %(tenant)s AND entity_type = 'user' GROUP BY value",
        {"tenant": tenant_id})
    return {r["value"]: (r["g"], int(r["n"])) for r in rows}


def peers_of(value: str, groups: Dict[str, Tuple[str, int]], values: Iterable[str]) -> Optional[Tuple[str, List[str]]]:
    """(group name, the other values in `values` in the same group) for one value, or None."""
    mine = groups.get(norm(value))
    if not mine:
        return None
    return mine[0], [v for v in values if v != value and groups.get(norm(v), ("", 0))[0] == mine[0]]
