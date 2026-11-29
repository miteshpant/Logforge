"""
Findings ingestion (enterprise plan Phase 9, docs/exposure.md#findings): vulnerabilities and
misconfigurations from the scanners and posture tools a customer already runs, normalised into one
shape (OCSF Vulnerability Finding 2002 and Compliance Finding 2003).

| Source | Input |
|---|---|
| prowler | Prowler v4+ `--output-formats json-ocsf` (OCSF Detection Findings; only FAIL is kept) |
| trivy | `trivy image|fs|k8s --format json` (vulnerabilities and misconfigurations) |
| steampipe | Steampipe / Powerpipe benchmark JSON (`--export json`) or CloudQuery policy rows; alarm is kept |
| tenable | Tenable.io / Tenable.sc vulnerability export (JSON chunks) |
| qualys | Qualys VM detection export as CSV (IP, DNS, QID, Title, Severity, CVE ID, Status) |
| wiz | Wiz issues or vulnerability findings export (JSON) |
| prisma | Prisma Cloud alerts export (JSON) |

Each finding names what it is about by every handle the source gives (resource id or ARN, host names,
addresses), so it joins the asset inventory and the entities alerts name.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, Iterable, List

SEVERITIES = ("critical", "high", "medium", "low", "info")


@dataclass
class Finding:
    id: str
    source: str
    kind: str  # vulnerability | misconfiguration
    severity: str
    title: str
    resource_ids: List[str] = field(default_factory=list)
    hostnames: List[str] = field(default_factory=list)
    ips: List[str] = field(default_factory=list)
    cves: List[str] = field(default_factory=list)
    cvss: float = 0.0
    status: str = "open"  # open | resolved
    exploit_available: bool = False
    remediation: str = ""
    check_id: str = ""
    account: str = ""

    @property
    def ocsf_class_uid(self) -> int:
        return 2002 if self.kind == "vulnerability" else 2003

    def to_dict(self) -> Dict[str, Any]:
        return {**asdict(self), "ocsf_class_uid": self.ocsf_class_uid}


def _sev(value: Any) -> str:
    v = str(value or "").strip().lower()
    if v.isdigit():  # Qualys 1-5, Tenable 0-4
        return {"5": "critical", "4": "high", "3": "medium", "2": "low"}.get(v, "info")
    return {"crit": "critical", "critical": "critical", "high": "high", "medium": "medium", "moderate": "medium",
            "low": "low", "informational": "info", "info": "info", "negligible": "info", "unknown": "info",
            "none": "info"}.get(v, "medium" if v else "info")


def _id(source: str, *parts: Any) -> str:
    return source + ":" + hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:24]


def _clean(f: Finding) -> Finding:
    f.hostnames = sorted({h.lower() for h in f.hostnames if h})
    f.ips = sorted({i for i in f.ips if i})
    f.resource_ids = sorted({r for r in f.resource_ids if r})
    f.cves = sorted({c.upper() for c in f.cves if c and c.upper().startswith("CVE-")})
    return f


def prowler(rows: Iterable[Dict[str, Any]]) -> List[Finding]:
    out = []
    for r in rows:
        if str(r.get("status_code") or r.get("status") or "").upper() not in ("FAIL", "FAILED"):
            continue
        info = r.get("finding_info") or {}
        resources = r.get("resources") or []
        out.append(_clean(Finding(
            id=f"prowler:{info.get('uid') or _id('prowler', info.get('title'), resources)}", source="prowler",
            kind="misconfiguration", severity=_sev(r.get("severity")), title=str(info.get("title") or ""),
            resource_ids=[str(x.get("uid") or "") for x in resources],
            hostnames=[str(x.get("name") or "") for x in resources if str(x.get("type") or "").endswith("Instance")],
            check_id=str((r.get("metadata") or {}).get("event_code") or (r.get("unmapped") or {}).get("check_id") or ""),
            account=str(((r.get("cloud") or {}).get("account") or {}).get("uid") or ""),
            remediation=str(((r.get("remediation") or {}).get("desc")) or ""))))
    return out


def trivy(report: Dict[str, Any]) -> List[Finding]:
    target = str(report.get("ArtifactName") or "")
    meta = report.get("Metadata") or {}
    host = str((meta.get("OS") or {}).get("Name") and report.get("ArtifactType") == "filesystem" and target or "")
    out = []
    for result in report.get("Results") or []:
        for v in result.get("Vulnerabilities") or []:
            cvss = max([float((s or {}).get("V3Score") or 0) for s in (v.get("CVSS") or {}).values()] or [0.0])
            out.append(_clean(Finding(
                id=_id("trivy", target, v.get("VulnerabilityID"), v.get("PkgName"), v.get("InstalledVersion")),
                source="trivy", kind="vulnerability", severity=_sev(v.get("Severity")),
                title=f"{v.get('VulnerabilityID')} in {v.get('PkgName')} {v.get('InstalledVersion')}"
                      + (f": {v.get('Title')}" if v.get("Title") else ""),
                resource_ids=[target], hostnames=[host], cves=[str(v.get("VulnerabilityID") or "")], cvss=cvss,
                remediation=f"upgrade {v.get('PkgName')} to {v['FixedVersion']}" if v.get("FixedVersion") else "")))
        for m in result.get("Misconfigurations") or []:
            if str(m.get("Status") or "FAIL") != "FAIL":
                continue
            out.append(_clean(Finding(
                id=_id("trivy", target, result.get("Target"), m.get("ID")), source="trivy", kind="misconfiguration",
                severity=_sev(m.get("Severity")), title=f"{m.get('ID')}: {m.get('Title')} ({result.get('Target')})",
                resource_ids=[target], check_id=str(m.get("ID") or ""), remediation=str(m.get("Resolution") or ""))))
    return out


def steampipe(doc: Any) -> List[Finding]:
    """Powerpipe/Steampipe benchmark export (nested groups with controls and their results) or flat rows
    ({resource, status, reason, control_id, severity}) as CloudQuery policies give them."""
    rows: List[Dict[str, Any]] = []

    def walk(node: Dict[str, Any]) -> None:
        for control in node.get("controls") or []:
            for res in control.get("results") or []:
                rows.append({**res, "control_id": control.get("control_id") or control.get("name"),
                             "title": control.get("title"), "severity": control.get("severity")})
        for group in node.get("groups") or []:
            walk(group)

    if isinstance(doc, dict) and ("groups" in doc or "controls" in doc):
        walk(doc)
    else:
        rows = list(doc if isinstance(doc, list) else [doc])
    out = []
    for r in rows:
        if str(r.get("status") or "").lower() not in ("alarm", "fail", "failed"):
            continue
        dims = {d.get("key"): d.get("value") for d in r.get("dimensions") or []}
        out.append(_clean(Finding(
            id=_id("steampipe", r.get("control_id"), r.get("resource")), source="steampipe", kind="misconfiguration",
            severity=_sev(r.get("severity") or "medium"), title=str(r.get("title") or r.get("reason") or r.get("control_id")),
            resource_ids=[str(r.get("resource") or "")], check_id=str(r.get("control_id") or ""),
            account=str(dims.get("account_id") or r.get("account_id") or ""), remediation=str(r.get("reason") or ""))))
    return out


def tenable(rows: Iterable[Dict[str, Any]]) -> List[Finding]:
    out = []
    for r in rows:
        asset, plugin = r.get("asset") or {}, r.get("plugin") or {}
        state = str(r.get("state") or "open").lower()
        out.append(_clean(Finding(
            id=_id("tenable", asset.get("uuid") or asset.get("ipv4"), plugin.get("id"), r.get("port", {}).get("port")),
            source="tenable", kind="vulnerability", severity=_sev(r.get("severity") or plugin.get("risk_factor")),
            title=str(plugin.get("name") or ""), hostnames=[str(asset.get("hostname") or ""), str(asset.get("fqdn") or "")],
            ips=[str(asset.get("ipv4") or "")], resource_ids=[str(asset.get("uuid") or "")],
            cves=list(plugin.get("cve") or []), cvss=float(plugin.get("cvss3_base_score") or plugin.get("cvss_base_score") or 0),
            status="resolved" if state in ("fixed", "resolved") else "open",
            exploit_available=bool(plugin.get("exploit_available")), remediation=str(plugin.get("solution") or ""),
            check_id=str(plugin.get("id") or ""))))
    return out


def qualys(text: str) -> List[Finding]:
    out = []
    lines = [line for line in text.splitlines() if line.strip()]
    start = next((i for i, line in enumerate(lines) if line.lstrip('"').startswith("IP")), 0)  # skip report headers
    for r in csv.DictReader(io.StringIO("\n".join(lines[start:]))):
        status = str(r.get("Vuln Status") or r.get("Status") or "Active").lower()
        out.append(_clean(Finding(
            id=_id("qualys", r.get("IP"), r.get("QID"), r.get("Port")), source="qualys", kind="vulnerability",
            severity=_sev(r.get("Severity")), title=str(r.get("Title") or ""), ips=[str(r.get("IP") or "")],
            hostnames=[str(r.get("DNS") or ""), str(r.get("NetBIOS") or "")],
            cves=[c.strip() for c in str(r.get("CVE ID") or "").split(",")], cvss=float(r.get("CVSS3.1 Base") or 0),
            status="resolved" if status in ("fixed", "closed") else "open", check_id=str(r.get("QID") or ""),
            remediation=str(r.get("Solution") or ""))))
    return out


def wiz(rows: Iterable[Dict[str, Any]]) -> List[Finding]:
    out = []
    for r in rows:
        entity = r.get("entitySnapshot") or r.get("vulnerableAsset") or {}
        cve = r.get("name") if str(r.get("name") or "").upper().startswith("CVE-") else ""
        out.append(_clean(Finding(
            id=f"wiz:{r.get('id')}", source="wiz", kind="vulnerability" if cve or r.get("CVEDescription") else "misconfiguration",
            severity=_sev(r.get("severity") or r.get("vendorSeverity")),
            title=str((r.get("sourceRule") or {}).get("name") or r.get("name") or r.get("title") or ""),
            resource_ids=[str(entity.get("externalId") or entity.get("providerUniqueId") or "")],
            hostnames=[str(entity.get("name") or "")] if str(entity.get("type") or "").upper() in ("VIRTUAL_MACHINE", "HOST") else [],
            cves=[cve], cvss=float(r.get("score") or 0), account=str(entity.get("subscriptionExternalId") or ""),
            status="resolved" if str(r.get("status") or "").upper() in ("RESOLVED", "FIXED") else "open",
            exploit_available=bool(r.get("hasExploit")), remediation=str(r.get("remediation") or ""))))
    return out


def prisma(rows: Iterable[Dict[str, Any]]) -> List[Finding]:
    out = []
    for r in rows:
        policy, res = r.get("policy") or {}, r.get("resource") or {}
        out.append(_clean(Finding(
            id=f"prisma:{r.get('id')}", source="prisma", kind="misconfiguration", severity=_sev(policy.get("severity")),
            title=str(policy.get("name") or ""), resource_ids=[str(res.get("rrn") or res.get("id") or "")],
            account=str(res.get("accountId") or ""), check_id=str(policy.get("policyId") or ""),
            status="resolved" if str(r.get("status") or "").lower() in ("resolved", "dismissed") else "open",
            remediation=str(policy.get("recommendation") or ""))))
    return out


SOURCES: Dict[str, Callable[[Any], List[Finding]]] = {
    "prowler": prowler, "trivy": trivy, "steampipe": steampipe, "tenable": tenable, "qualys": qualys,
    "wiz": wiz, "prisma": prisma}


def parse(source: str, payload: Any) -> List[Finding]:
    if source not in SOURCES:
        raise ValueError(f"source is one of {', '.join(SOURCES)}")
    if source == "qualys":
        return qualys(payload.decode() if isinstance(payload, bytes) else str(payload))
    if isinstance(payload, (str, bytes)):
        text = payload.decode() if isinstance(payload, bytes) else payload
        try:
            payload = json.loads(text)
        except ValueError:
            payload = [json.loads(line) for line in text.splitlines() if line.strip()]
    if source == "trivy":
        reports = payload if isinstance(payload, list) else [payload]
        return [f for rep in reports for f in trivy(rep)]
    if source == "steampipe":
        return steampipe(payload)
    if isinstance(payload, dict):
        payload = payload.get("vulnerabilities") or payload.get("items") or payload.get("data") or \
            payload.get("nodes") or payload.get("findings") or [payload]
    return SOURCES[source](payload)


def rank_severity(severity: str) -> int:
    return SEVERITIES.index(severity) if severity in SEVERITIES else len(SEVERITIES)
