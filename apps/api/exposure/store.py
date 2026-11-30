"""
Exposure storage and lookup (enterprise plan Phase 9): assets_mt, exposure_findings_mt and
iam_snapshots_mt (migration 064), and what an entity is exposed to.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import attack_paths as ap
from .findings import Finding
from .inventory import Asset

ASSET_COLUMNS = ["customer_id", "id", "kind", "name", "provider", "account", "region", "resource_type", "hostnames",
                 "ips", "public_ips", "tags", "internet_exposed", "criticality", "owner", "source"]
FINDING_COLUMNS = ["customer_id", "id", "source", "kind", "severity", "title", "resource_ids", "hostnames", "ips",
                   "cves", "cvss", "status", "exploit_available", "remediation", "check_id", "account"]
SEVERITY_POINTS = {"critical": 25.0, "high": 12.0, "medium": 5.0, "low": 1.0, "info": 0.0}
INTERNET_POINTS = 15.0
CRITICAL_ASSET_POINTS = 10.0
MAX_EXPOSURE_POINTS = 50.0


class ExposureStore:
    def __init__(self, client):
        self.client = client

    # -- writes -------------------------------------------------------------------------------------
    def save_assets(self, tenant_id: str, assets: Iterable[Asset], source: str) -> int:
        rows = [[tenant_id, a.id, a.kind, a.name, a.provider, a.account, a.region, a.resource_type, a.hostnames, a.ips,
                 a.public_ips, json.dumps(a.tags), int(a.internet_exposed), a.criticality, a.owner, source]
                for a in assets if a.id]
        for i in range(0, len(rows), 5000):
            self.client.insert("assets_mt", rows[i:i + 5000], column_names=ASSET_COLUMNS)
        return len(rows)

    def save_findings(self, tenant_id: str, findings: Iterable[Finding]) -> int:
        rows = [[tenant_id, f.id, f.source, f.kind, f.severity, f.title[:1000], f.resource_ids, f.hostnames, f.ips,
                 f.cves, float(f.cvss), f.status, int(f.exploit_available), f.remediation[:2000], f.check_id, f.account]
                for f in findings]
        for i in range(0, len(rows), 5000):
            self.client.insert("exposure_findings_mt", rows[i:i + 5000], column_names=FINDING_COLUMNS)
        return len(rows)

    def save_iam(self, tenant_id: str, account: str, details: Any, provider: str = "aws") -> None:
        self.client.insert("iam_snapshots_mt", [[tenant_id, account, json.dumps(details), provider]],
                           column_names=["customer_id", "account", "details", "provider"])

    # -- reads --------------------------------------------------------------------------------------
    def assets(self, tenant_id: str, handles: Optional[List[str]] = None, limit: int = 500) -> List[Dict[str, Any]]:
        where, params = "customer_id = {t:String}", {"t": tenant_id, "limit": limit}
        if handles is not None:
            where += (" AND (id IN {h:Array(String)} OR hasAny(hostnames, {h:Array(String)}) "
                      "OR hasAny(ips, {h:Array(String)}) OR lower(name) IN {h:Array(String)})")
            params["h"] = handles
        rows = self.client.query(f"SELECT {', '.join(ASSET_COLUMNS[1:])} FROM assets_mt FINAL WHERE {where} "
                                 "ORDER BY internet_exposed DESC, name LIMIT {limit:UInt32}", parameters=params)
        out = []
        for r in rows.result_rows:
            a = dict(zip(ASSET_COLUMNS[1:], r))
            a["tags"] = json.loads(a["tags"] or "{}")
            a["internet_exposed"] = bool(a["internet_exposed"])
            out.append(a)
        return out

    def findings(self, tenant_id: str, handles: Optional[List[str]] = None, status: str = "open",
                 limit: int = 1000) -> List[Dict[str, Any]]:
        where, params = "customer_id = {t:String} AND status = {s:String}", {"t": tenant_id, "s": status, "limit": limit}
        if handles is not None:
            where += (" AND (hasAny(resource_ids, {h:Array(String)}) OR hasAny(hostnames, {h:Array(String)}) "
                      "OR hasAny(ips, {h:Array(String)}))")
            params["h"] = handles
        rows = self.client.query(
            f"SELECT {', '.join(FINDING_COLUMNS[1:])} FROM exposure_findings_mt FINAL WHERE {where} "
            "ORDER BY multiIf(severity = 'critical', 0, severity = 'high', 1, severity = 'medium', 2, 3), cvss DESC "
            "LIMIT {limit:UInt32}", parameters=params)
        return [{**dict(zip(FINDING_COLUMNS[1:], r)), "exploit_available": bool(r[FINDING_COLUMNS.index("exploit_available") - 1])}
                for r in rows.result_rows]

    def iam(self, tenant_id: str) -> Dict[str, ap.Principal]:
        """Every cloud's principals, from each (provider, account)'s newest snapshot."""
        rows = self.client.query("SELECT provider, account, argMax(details, updated_at) FROM iam_snapshots_mt "
                                 "WHERE customer_id = {t:String} GROUP BY provider, account",
                                 parameters={"t": tenant_id}).result_rows
        out: Dict[str, ap.Principal] = {}
        for provider, _, details in rows:
            out.update(load_iam(provider, json.loads(details)))
        return out


def load_iam(provider: str, details: Any) -> Dict[str, ap.Principal]:
    """A cloud's IAM export as principals (exposure/attack_paths*.py)."""
    if provider == "azure":
        from . import attack_paths_azure

        return attack_paths_azure.load(details)
    if provider == "gcp":
        from . import attack_paths_gcp

        return attack_paths_gcp.load(details)
    if provider == "aws":
        return ap.load(details)
    raise ValueError(f"unknown provider {provider!r} (aws, azure, gcp)")


# -- what an entity is exposed to -------------------------------------------------------------------

HOST_TYPES = ("host", "hostname", "src_ip", "dst_ip", "ip", "resource", "cloud_resource")
IDENTITY_TYPES = ("user", "access_key", "principal", "role")


def exposures(entity_type: str, value: str, assets: List[Dict[str, Any]], findings: List[Dict[str, Any]],
              principals: Optional[Dict[str, ap.Principal]] = None) -> List[Dict[str, Any]]:
    """[{kind, severity, label, ref}] for one entity: its assets' internet exposure and criticality, their open
    findings, and, for an identity, the attack paths it has."""
    out: List[Dict[str, Any]] = []
    for a in assets:
        if a.get("internet_exposed"):
            out.append({"kind": "internet", "severity": "high", "ref": a["id"],
                        "label": f"{a['name']} is reachable from the internet ({', '.join(a.get('public_ips') or []) or a.get('resource_type')})"})
        if a.get("criticality") == "high":
            out.append({"kind": "criticality", "severity": "high", "ref": a["id"],
                        "label": f"{a['name']} is a critical asset" + (f" (owner {a['owner']})" if a.get("owner") else "")})
    for f in findings:
        exploit = " (exploit available)" if f.get("exploit_available") else ""
        out.append({"kind": f["kind"], "severity": f["severity"], "ref": f["id"],
                    "label": f"{f['title']}{exploit} [{f['source']}]"})
    if entity_type in IDENTITY_TYPES and principals:
        arn = ap.principal_for(principals, value)
        for p in ap.paths_from(principals, arn) if arn else []:
            via = " via " + " -> ".join(r.rsplit("/", 1)[-1].split(":", 1)[-1] for r in p.via) if p.via else ""
            unsure = " (conditional)" if p.conditional else ""
            out.append({"kind": "attack_path", "severity": p.severity, "ref": arn,
                        "label": f"can reach {p.capability.replace('_', ' ')}{via}{unsure}"})
    return out


def points(items: List[Dict[str, Any]]) -> Tuple[float, List[Dict[str, Any]]]:
    """Risk points of an entity's exposures (capped), and the items that count, highest first."""
    scored = []
    for e in items:
        if e["kind"] == "internet":
            p = INTERNET_POINTS
        elif e["kind"] == "criticality":
            p = CRITICAL_ASSET_POINTS
        else:
            p = SEVERITY_POINTS.get(e["severity"], 0.0)
        if p:
            scored.append((p, e))
    scored.sort(key=lambda x: -x[0])
    total, kept = 0.0, []
    for p, e in scored:
        if total >= MAX_EXPOSURE_POINTS:
            break
        p = min(p, MAX_EXPOSURE_POINTS - total)
        total += p
        kept.append({**e, "points": round(p, 1)})
    return total, kept
