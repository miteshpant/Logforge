"""
Indicator matching through a ClickHouse dictionary (enterprise plan 3.4,
docs/threat-intel.md#matching-at-ingest).

The in-memory IndicatorIndex keeps every tenant's indicators in every API and
ingest worker process, reloaded each minute: with ten workers and ten million
indicators, ten copies. With THREAT_INTEL_MATCHING=dictionary, indicators are
held once, in ClickHouse, as the dictionary `threat_indicators_dict`
(complex-key hashed on (tenant, type, value), reloaded from
threat_indicators_mt every 30 to 60 s), and workers ask it per batch:

- enrichment collects every candidate of a batch (IPs, domains and their
  parent domains, URLs and their hosts, hashes, emails), asks for all of them
  in one query, and matches against the hits;
- pipelines' `threat_intel` processor, which sees one event at a time, asks
  per value, with a per-batch cache.

The dictionary reads the table through the named collection
`logforge_local` (infra/docker/clickhouse/config.d/local_source.xml), so no
credentials are written in SQL. Indicator changes through the API reload it
at once (SYSTEM RELOAD DICTIONARY); feed runs show up within a minute, as
with the in-memory index.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlsplit

import structlog

from threat_intel import Indicator, normalize_indicator

logger = structlog.get_logger(__name__)

NAME = "threat_indicators_dict"
_ATTRS = ("threat_type", "confidence", "source", "tags", "expires_at")
Key = Tuple[str, str]


def create_sql(database: str) -> str:
    return (
        f"CREATE DICTIONARY IF NOT EXISTS {NAME} (tenant_id String, indicator_type String, value String, "
        "threat_type String, confidence UInt8, source String, tags Array(String), "
        "expires_at Nullable(DateTime64(3))) PRIMARY KEY tenant_id, indicator_type, value "
        "SOURCE(CLICKHOUSE(NAME logforge_local QUERY 'SELECT tenant_id, indicator_type, value, threat_type, "
        f"confidence, source, tags, expires_at FROM {database}.threat_indicators_mt FINAL WHERE deleted = 0 "
        "AND (expires_at IS NULL OR expires_at > now())')) LAYOUT(COMPLEX_KEY_HASHED()) LIFETIME(MIN 30 MAX 60)")


def candidates(events: Iterable[Dict[str, Any]]) -> Set[Key]:
    """Every (type, value) the matcher could look up for these events."""
    from ingest_enrichment import FIELDS, _values

    out: Set[Key] = set()

    def add(kind: str, value: Any) -> None:
        text = normalize_indicator(value)
        if not text:
            return
        if kind == "domain":
            labels = text.rstrip(".").split(".")
            out.update(("domain", ".".join(labels[i:])) for i in range(len(labels) - 1))
        else:
            out.add((kind, text))

    for event in events:
        for kind, names in FIELDS.items():
            for name in names:
                for value in _values(event, name):
                    add(kind, value)
        for name in FIELDS["url"]:
            for value in _values(event, name):
                host = urlsplit(str(value)).hostname
                if host:
                    add("domain", host)
    return out


class DictionaryIndex:
    """The IndicatorIndex interface, answered by the ClickHouse dictionary."""

    def __init__(self, client=None, database: Optional[str] = None):
        self._client = client
        self.database = database or os.getenv("CLICKHOUSE_DB", "logforge")
        self._ready = False

    def client(self):
        if self._client is None:
            from dependencies import get_clickhouse_client

            self._client = get_clickhouse_client()
        return self._client

    def ensure(self) -> None:
        if not self._ready:
            self.client().command(create_sql(self.database))
            self._ready = True

    def lookup_keys(self, tenant_id: str, keys: Iterable[Key]) -> Dict[str, Dict[str, Indicator]]:
        """The hits among `keys`, by type and normalised value (blocking)."""
        keys = sorted(set(keys))
        if not keys:
            return {}
        self.ensure()
        rows = self.client().query(
            f"SELECT k.2, k.3, dictGet('{NAME}', {_ATTRS!r}, k) FROM "
            "(SELECT arrayJoin({keys:Array(Tuple(String, String, String))}) AS k) "
            f"WHERE dictHas('{NAME}', k)",
            parameters={"keys": [(tenant_id, t, v) for t, v in keys]}).result_rows
        sets: Dict[str, Dict[str, Indicator]] = {}
        for kind, value, found in rows:
            if isinstance(found, dict):  # a named tuple comes back as a mapping
                found = [found[name] for name in _ATTRS]
            threat_type, confidence, source, tags, expires_at = found
            if isinstance(expires_at, str):  # inside a tuple, DateTime64 comes back as text
                expires_at = datetime.fromisoformat(expires_at.replace(" ", "T"))
            if expires_at is not None and expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            sets.setdefault(kind, {})[value] = Indicator(value=value, indicator_type=kind, threat_type=threat_type,
                                                          confidence=int(confidence), source=source,
                                                          tags=list(tags), expires_at=expires_at)
        return sets

    async def sets_for(self, tenant_id: str, events: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Indicator]]:
        return await asyncio.to_thread(self.lookup_keys, tenant_id, candidates(events))

    async def tenant_set(self, tenant_id: str, now: Optional[datetime] = None) -> "LazySets":
        """For callers that look values up one at a time (pipelines): each lookup asks the dictionary once."""
        return LazySets(self, tenant_id)

    async def lookup(self, tenant_id: str, indicator_type: str, value: Any,
                     now: Optional[datetime] = None) -> Optional[Indicator]:
        from threat_intel_store import IndicatorIndex

        sets = await asyncio.to_thread(self.lookup_keys, tenant_id, candidates(
            [{_first_field(indicator_type): value}]))
        return IndicatorIndex.find(sets, indicator_type, value, now or datetime.now(timezone.utc))

    async def size(self, tenant_id: str, now: Optional[datetime] = None) -> int:
        self.ensure()
        rows = self.client().query(f"SELECT count() FROM {NAME} WHERE tenant_id = {{t:String}}",
                                   parameters={"t": tenant_id}).result_rows
        return int(rows[0][0]) if rows else 0

    def invalidate(self, tenant_id: Optional[str] = None) -> None:
        try:
            self.ensure()
            self.client().command(f"SYSTEM RELOAD DICTIONARY {NAME}")
        except Exception as e:  # the dictionary reloads on its own within a minute
            logger.warning(f"Could not reload {NAME}: {e}")


def _first_field(indicator_type: str) -> str:
    from ingest_enrichment import FIELDS

    return FIELDS.get(indicator_type, ("ip",))[0]


class _LazyValues:
    def __init__(self, owner: "LazySets", kind: str):
        self.owner, self.kind = owner, kind

    def get(self, value: str, default=None):
        return self.owner._get(self.kind, value) or default


class LazySets:
    """Looks like IndicatorIndex's sets ({type: {value: Indicator}}) for one tenant; asks per value, cached."""

    def __init__(self, index: DictionaryIndex, tenant_id: str):
        self.index, self.tenant_id = index, tenant_id
        self._cache: Dict[Key, Optional[Indicator]] = {}

    def __bool__(self) -> bool:
        return True

    def __contains__(self, kind: str) -> bool:
        return True

    def get(self, kind: str, default=None):
        return _LazyValues(self, kind)

    def _get(self, kind: str, value: str) -> Optional[Indicator]:
        key = (kind, value)
        if key not in self._cache:
            try:
                self._cache[key] = self.index.lookup_keys(self.tenant_id, [key]).get(kind, {}).get(value)
            except Exception as e:  # intel is optional for pipelines
                logger.warning(f"Threat intel lookup failed: {e}")
                self._cache[key] = None
        return self._cache[key]
