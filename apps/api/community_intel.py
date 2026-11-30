"""
Opt-in community intel (enterprise plan 3.4, migration 053, docs/threat-intel.md#community-intel).

Tenants that opt in share the indicators their analysts added by hand (feed
indicators are public already) and receive what at least MIN_CONTRIBUTORS
different members shared, as the built-in feed "Logforge community".

What leaves a tenant, and what doesn't:

- shared: the indicator's type and value, and its threat type reduced to a
  short lower-case word (`phishing`, `c2`; anything else becomes
  `malicious`);
- never shared: the tenant id (a contributor is HMAC-SHA256 of the tenant
  under LOGFORGE_COMMUNITY_KEY, so contributions can be counted and
  withdrawn but not traced), who added it, tags, descriptions, confidence;
- never shared at all: email indicators (they name people) and indicators
  of confidence below MIN_CONFIDENCE.

An indicator is published only when MIN_CONTRIBUTORS members shared it
within WINDOW_DAYS: one tenant's mistake, or its private knowledge, is
never published alone. Its confidence is 40 plus 15 per contributor, at
most 90. Opting out withdraws every contribution at once and stops the
feed. Without LOGFORGE_COMMUNITY_KEY, community intel is off.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from threat_intel import Indicator

MIN_CONTRIBUTORS = 3
MIN_CONFIDENCE = 50
WINDOW_DAYS = 90
SHARED_TYPES = ("ip", "domain", "url", "hash")
FEED_NAME = "Logforge community"
_THREAT_TYPE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
UTC = timezone.utc


class CommunityDisabled(RuntimeError):
    """LOGFORGE_COMMUNITY_KEY is not set, or the tenant has not opted in."""


def _key() -> bytes:
    key = os.getenv("LOGFORGE_COMMUNITY_KEY", "")
    if len(key) < 16:
        raise CommunityDisabled("community intel is off: set LOGFORGE_COMMUNITY_KEY (at least 16 characters)")
    return key.encode()


def contributor(tenant_id: str) -> str:
    return hmac.new(_key(), tenant_id.encode(), hashlib.sha256).hexdigest()


def shared_threat_type(value: str) -> str:
    text = (value or "").strip().lower().replace("-", "_").replace(" ", "_")
    return text if _THREAT_TYPE.match(text) else "malicious"


def confidence_for(contributors: int) -> int:
    return min(90, 40 + 15 * contributors)


class CommunityIntel:
    def __init__(self, client):
        self.client = client

    # -- membership ----------------------------------------------------------
    def is_member(self, tenant_id: str) -> bool:
        rows = self.client.query("SELECT argMax(opted_in, updated_at) FROM community_intel_members_mt "
                                 "WHERE tenant_id = {t:String}", parameters={"t": tenant_id}).result_rows
        return bool(rows and rows[0][0])

    def set_membership(self, tenant_id: str, opted_in: bool, actor: str, now: Optional[datetime] = None) -> None:
        now = now or datetime.now(UTC)
        if opted_in:
            _key()  # refuse to opt in while community intel is off
        self.client.insert("community_intel_members_mt", [[tenant_id, 1 if opted_in else 0, actor, now]],
                           column_names=["tenant_id", "opted_in", "changed_by", "updated_at"])
        if not opted_in:
            self.withdraw(tenant_id, None, now)

    # -- contributing ------------------------------------------------------------
    def _own(self, tenant_id: str, now: datetime) -> Dict[Tuple[str, str], str]:
        rows = self.client.query(
            "SELECT indicator_type, value, threat_type FROM threat_indicators_mt FINAL "
            "WHERE tenant_id = {t:String} AND feed_id = 'manual' AND deleted = 0 AND confidence >= {c:UInt8} "
            "AND indicator_type IN {types:Array(String)} AND (expires_at IS NULL OR expires_at > {now:DateTime64(3)})",
            parameters={"t": tenant_id, "c": MIN_CONFIDENCE, "types": list(SHARED_TYPES), "now": now}).result_rows
        return {(kind, value): shared_threat_type(threat) for kind, value, threat in rows}

    def _contributed(self, who: str) -> Set[Tuple[str, str]]:
        rows = self.client.query(
            "SELECT indicator_type, value FROM community_intel_contrib_mt FINAL "
            "WHERE contributor = {c:FixedString(64)} AND withdrawn = 0", parameters={"c": who}).result_rows
        return {(k, v) for k, v in rows}

    def contribute(self, tenant_id: str, now: Optional[datetime] = None) -> Dict[str, int]:
        """Share the tenant's own indicators; withdraw the ones it no longer has. Members only."""
        now = now or datetime.now(UTC)
        if not self.is_member(tenant_id):
            raise CommunityDisabled("this tenant has not opted in to community intel")
        who = contributor(tenant_id)
        own = self._own(tenant_id, now)
        rows = [[kind, value, who, threat, now, 0] for (kind, value), threat in own.items()]
        if rows:
            self.client.insert("community_intel_contrib_mt", rows, column_names=[
                "indicator_type", "value", "contributor", "threat_type", "contributed_at", "withdrawn"])
        gone = self._contributed(who) - set(own)
        self.withdraw(tenant_id, gone, now)
        return {"shared": len(rows), "withdrawn": len(gone)}

    def withdraw(self, tenant_id: str, keys: Optional[Set[Tuple[str, str]]], now: datetime) -> None:
        who = contributor(tenant_id) if os.getenv("LOGFORGE_COMMUNITY_KEY") else None
        if who is None:
            return
        keys = self._contributed(who) if keys is None else keys
        rows = [[kind, value, who, "", now, 1] for kind, value in keys]
        if rows:
            self.client.insert("community_intel_contrib_mt", rows, column_names=[
                "indicator_type", "value", "contributor", "threat_type", "contributed_at", "withdrawn"])

    # -- receiving -----------------------------------------------------------------
    def published(self, now: Optional[datetime] = None, min_contributors: int = MIN_CONTRIBUTORS) -> List[Indicator]:
        now = now or datetime.now(UTC)
        rows = self.client.query(
            "SELECT indicator_type, value, uniqExact(contributor) AS n, topK(1)(threat_type)[1] "
            "FROM community_intel_contrib_mt FINAL WHERE withdrawn = 0 AND contributed_at > {since:DateTime64(3)} "
            "GROUP BY indicator_type, value HAVING n >= {k:UInt32}",
            parameters={"since": now - timedelta(days=WINDOW_DAYS), "k": min_contributors}).result_rows
        return [Indicator(value=value, indicator_type=kind, threat_type=threat or "malicious",
                          confidence=confidence_for(int(n)), source=FEED_NAME, tags=[f"community:{int(n)}"])
                for kind, value, n, threat in rows]

    def feed(self, tenant_id: str, now: Optional[datetime] = None) -> List[Indicator]:
        """One run of the community feed for a member: share, then receive."""
        self.contribute(tenant_id, now)
        return self.published(now)


def get_community(client=None) -> CommunityIntel:
    if client is None:
        from dependencies import get_clickhouse_client

        client = get_clickhouse_client()
    return CommunityIntel(client)
