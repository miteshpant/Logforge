"""
Data residency (enterprise plan Phase 6, docs/enterprise.md#data-residency).

Each Logforge deployment serves one region and keeps its data there: its own ClickHouse,
Redpanda and buckets. It declares the region with LOGFORGE_REGION, and lists the regions it
knows with LOGFORGE_REGIONS ("eu=https://eu.logforge.example,us=https://us.logforge.example").

A tenant pinned to a region (tenant_regions_mt, set by a platform admin) is served only by that
region's deployment: here, any request for it, ingest included, is refused with 421 Misdirected
Request and the URL of its region. So its events are never accepted, stored or queried anywhere
else. A tenant with no pin is served where it is (single-region deployments need nothing).

Changing a tenant's region is a migration (export, import, re-pin), not a setting: the API refuses
to re-pin a tenant that already has data here.
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Callable, Dict, Optional

CACHE_SECONDS = 60
_REGION = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}$")


class ResidencyError(ValueError):
    pass


def here() -> str:
    return os.getenv("LOGFORGE_REGION", "").strip().lower()


def regions() -> Dict[str, str]:
    out: Dict[str, str] = {}
    for part in os.getenv("LOGFORGE_REGIONS", "").split(","):
        if "=" in part:
            name, url = part.split("=", 1)
            out[name.strip().lower()] = url.strip().rstrip("/")
    if here() and here() not in out:
        out[here()] = os.getenv("LOGFORGE_API_PUBLIC_URL", "").rstrip("/")
    return out


def validate_region(region: str) -> str:
    region = (region or "").strip().lower()
    if not _REGION.match(region):
        raise ResidencyError("a region is a short name like eu-west or us-east")
    known = regions()
    if known and region not in known:
        raise ResidencyError(f"{region} isn't one of this platform's regions ({', '.join(sorted(known))})")
    return region


class RegionStore:
    def __init__(self, client):
        self.client = client

    def get(self, tenant_id: str) -> Optional[str]:
        rows = self.client.query("SELECT argMax(region, updated_at) FROM tenant_regions_mt WHERE customer_id = {t:String} "
                                 "GROUP BY customer_id", parameters={"t": tenant_id}).result_rows
        return (rows[0][0] or None) if rows else None

    def set(self, tenant_id: str, region: str, user_id: str) -> None:
        self.client.insert("tenant_regions_mt", [[tenant_id, region, user_id or ""]],
                           column_names=["customer_id", "region", "updated_by"])
        _cache.pop(tenant_id, None)

    def has_data(self, tenant_id: str) -> bool:
        rows = self.client.query("SELECT count() FROM logs_raw_mt WHERE customer_id = {t:String} LIMIT 1",
                                 parameters={"t": tenant_id}).result_rows
        return bool(rows and rows[0][0])


_cache: Dict[str, tuple] = {}
_lock = threading.Lock()


def pinned_region(tenant_id: str, load: Callable[[str], Optional[str]], now: Optional[float] = None) -> Optional[str]:
    """The tenant's region, cached. Unreadable (table missing, database down) counts as the last known value,
    else as unpinned: residency is enforced by where the data lives, this check redirects early."""
    now = now if now is not None else time.time()
    with _lock:
        hit = _cache.get(tenant_id)
    if hit and now - hit[0] < CACHE_SECONDS:
        return hit[1]
    try:
        region = load(tenant_id)
    except Exception:  # noqa: BLE001
        region = hit[1] if hit else None
    with _lock:
        _cache[tenant_id] = (now, region)
    return region


def refusal(tenant_id: str, load: Callable[[str], Optional[str]]) -> Optional[Dict[str, str]]:
    """{"region", "api_url"} when this deployment must not serve the tenant, else None."""
    if not tenant_id or tenant_id == "platform" or not here():
        return None
    region = pinned_region(tenant_id, load)
    if region and region != here():
        return {"region": region, "api_url": regions().get(region, "")}
    return None
