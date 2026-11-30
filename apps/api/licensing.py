"""
License status (LICENSING.md): is this deployment within the free production
tier, and is its commercial license, if any, valid?

* Free tier: a 30-day average of at most 50 GB/day ingested (ingest_meter),
  one tenant, not offered to others as a service.
* A commercial license is a signed JSON file (LOGFORGE_LICENSE_FILE, or the
  JSON itself in LOGFORGE_LICENSE), verified offline with Ed25519 against
  license_keys.TRUSTED_PUBLIC_KEYS. No network call is ever made.

Nothing here stops anything. Over a limit, an expired or an invalid license
show a notice to platform admins and a daily log warning; ingest, search,
detection and response carry on.
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

FREE_GB_PER_DAY = 50.0
FREE_TENANTS = 1
WINDOW_DAYS = 30
EXPIRY_WARNING_DAYS = 30
GB = 1024 ** 3


class LicenseError(ValueError):
    pass


def canonical(payload: Dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


@dataclass
class License:
    licensee: str
    license_id: str
    issued: date
    expires: date
    max_gb_per_day: float
    max_tenants: int
    service_use: bool = False
    notes: str = ""

    @classmethod
    def from_payload(cls, p: Dict[str, Any]) -> "License":
        try:
            return cls(licensee=str(p["licensee"]), license_id=str(p["license_id"]),
                       issued=date.fromisoformat(p["issued"]), expires=date.fromisoformat(p["expires"]),
                       max_gb_per_day=float(p["max_gb_per_day"]), max_tenants=int(p["max_tenants"]),
                       service_use=bool(p.get("service_use", False)), notes=str(p.get("notes", "")))
        except (KeyError, TypeError, ValueError) as e:
            raise LicenseError(f"malformed license: {e}")

    def public(self) -> Dict[str, Any]:
        return {"licensee": self.licensee, "license_id": self.license_id, "issued": self.issued.isoformat(),
                "expires": self.expires.isoformat(), "max_gb_per_day": self.max_gb_per_day,
                "max_tenants": self.max_tenants, "service_use": self.service_use}


def sign(payload: Dict[str, Any], private_key) -> Dict[str, Any]:
    """{"license": payload, "signature": base64}; used by scripts/license_tool.py."""
    License.from_payload(payload)
    return {"license": payload, "signature": base64.b64encode(private_key.sign(canonical(payload))).decode()}


def verify(document: Dict[str, Any], public_keys: Iterable[str]) -> License:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    keys = list(public_keys)
    if not keys:
        raise LicenseError("this build has no licensor key to verify licenses with")
    try:
        payload, signature = document["license"], base64.b64decode(document["signature"], validate=True)
    except (KeyError, TypeError, ValueError):
        raise LicenseError("not a Logforge license file")
    for key in keys:
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(key)).verify(signature, canonical(payload))
            return License.from_payload(payload)
        except InvalidSignature:
            continue
    raise LicenseError("the signature doesn't match: the file was changed or not issued by the licensor")


def load_document() -> Optional[Dict[str, Any]]:
    inline = os.getenv("LOGFORGE_LICENSE")
    path = os.getenv("LOGFORGE_LICENSE_FILE")
    try:
        if inline:
            return json.loads(inline)
        if path:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
    except (OSError, ValueError) as e:
        return {"_error": f"can't read the license: {e}"}
    return None


@dataclass
class Usage:
    daily_bytes: Dict[date, int]
    tenants: int
    window_days: int = WINDOW_DAYS

    @property
    def average_gb_per_day(self) -> float:
        return sum(self.daily_bytes.values()) / self.window_days / GB

    @property
    def peak_gb(self) -> float:
        return max(self.daily_bytes.values(), default=0) / GB


def status(usage: Usage, document: Optional[Dict[str, Any]], public_keys: Iterable[str],
           today: Optional[date] = None) -> Dict[str, Any]:
    today = today or datetime.now(timezone.utc).date()
    out: Dict[str, Any] = {
        "usage": {"average_gb_per_day": round(usage.average_gb_per_day, 3), "peak_gb_per_day": round(usage.peak_gb, 3),
                  "window_days": usage.window_days, "tenants": usage.tenants,
                  "daily": [{"day": d.isoformat(), "gb": round(b / GB, 3)} for d, b in sorted(usage.daily_bytes.items())]},
        "free_tier": {"max_gb_per_day": FREE_GB_PER_DAY, "max_tenants": FREE_TENANTS},
        "license": None, "notices": [],
    }
    lic: Optional[License] = None
    if document is not None:
        if "_error" in document:
            out["notices"].append({"level": "warning", "text": document["_error"]})
        else:
            try:
                lic = verify(document, public_keys)
            except LicenseError as e:
                out["notices"].append({"level": "warning", "text": f"License not valid: {e}. The free-tier limits apply."})
    if lic and lic.expires < today:
        out["license"] = {**lic.public(), "state": "expired"}
        out["notices"].append({"level": "warning",
                               "text": f"The commercial license expired on {lic.expires}. Logforge keeps working; renew it to stay licensed."})
        lic_limits = None
    elif lic:
        days = (lic.expires - today).days
        out["license"] = {**lic.public(), "state": "expiring" if days <= EXPIRY_WARNING_DAYS else "valid",
                          "days_left": days}
        if days <= EXPIRY_WARNING_DAYS:
            out["notices"].append({"level": "info", "text": f"The commercial license expires in {days} days ({lic.expires})."})
        lic_limits = lic
    else:
        lic_limits = None
    max_gb = lic_limits.max_gb_per_day if lic_limits else FREE_GB_PER_DAY
    max_tenants = lic_limits.max_tenants if lic_limits else FREE_TENANTS
    what = f"the commercial license ({lic_limits.licensee})" if lic_limits else "the free tier"
    over: List[str] = []
    if usage.average_gb_per_day > max_gb:
        over.append(f"ingest averages {usage.average_gb_per_day:.1f} GB/day over {usage.window_days} days "
                    f"(limit {max_gb:g})")
    if usage.tenants > max_tenants:
        over.append(f"{usage.tenants} tenants (limit {max_tenants})")
    if over:
        out["notices"].append({"level": "warning", "text": f"Above {what}: {'; '.join(over)}. "
                               "Nothing is stopped; see LICENSING.md for a commercial license."})
    out["state"] = ("over_limit" if over else
                    ("licensed" if lic_limits else "free"))
    out["limits"] = {"max_gb_per_day": max_gb, "max_tenants": max_tenants, "source": "license" if lic_limits else "free_tier"}
    return out


def read_usage(client: Any, today: Optional[date] = None, window: int = WINDOW_DAYS) -> Usage:
    today = today or datetime.now(timezone.utc).date()
    start = today - timedelta(days=window - 1)
    rows = client.query("SELECT day, sum(bytes) FROM ingest_meter_mt WHERE day >= {s:Date} AND day <= {t:Date} "
                        "GROUP BY day", parameters={"s": start, "t": today}).result_rows
    tenants = client.query(
        "SELECT count() FROM (SELECT id, argMax(status, updated_at) AS s FROM tenants_mt GROUP BY id) "
        "WHERE s = 'active' AND id != 'platform'").result_rows[0][0]
    return Usage({r[0]: int(r[1]) for r in rows}, int(tenants), window)


def current_status(client: Any) -> Dict[str, Any]:
    from license_keys import TRUSTED_PUBLIC_KEYS

    return status(read_usage(client), load_document(), TRUSTED_PUBLIC_KEYS)


async def loop() -> None:
    """Once a day, log the notices (above a limit, license expiring)."""
    import asyncio
    import logging

    from dependencies import get_clickhouse_client

    log = logging.getLogger(__name__)
    while True:
        await asyncio.sleep(300)  # let startup settle, then daily
        try:
            for notice in (await asyncio.to_thread(current_status, get_clickhouse_client()))["notices"]:
                log.warning("Logforge license: %s", notice["text"])
        except Exception as e:
            log.debug("License status unavailable: %s", e)
        await asyncio.sleep(86400 - 300)


def start() -> None:
    import asyncio

    asyncio.create_task(loop())
