"""
Exports and reports (Phase 13).

- navigator_layer: the tenant's detection coverage as an ATT&CK Navigator
  layer (load it at https://mitre-attack.github.io/attack-navigator/).
- build: a security operations report for a period (alerts, case response
  and SLA breaches, detection coverage, retention, response automation),
  rendered by to_csv or to_pdf; the sections are evidence auditors ask for
  (SOC 2 CC7, ISO 27001 A.5.24–A.5.28: incidents detected, responded to,
  within targets).
- due / window: when a scheduled report is sent, and what period it covers.

to_pdf writes PDF 1.4 itself (A4, compressed text streams): Helvetica for
Latin-1 text, embedded DejaVu fonts otherwise (pdf_fonts.py). No PDF library
is a dependency of the API.
"""

from __future__ import annotations

import csv
import io
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

SEVERITIES = ("critical", "high", "medium", "low")


# -- ATT&CK Navigator ----------------------------------------------------------------------

def navigator_layer(coverage: Dict[str, Any], tenant_name: str, now: datetime) -> Dict[str, Any]:
    techniques = []
    for t in coverage.get("techniques", []):
        covered = t.get("has_fixtures") and t.get("enabled_rule_count", 0) > 0
        if covered:
            comment = f"{t['enabled_rule_count']} enabled rule(s)"
            if t.get("last_detection_at"):
                comment += f", last detection {str(t['last_detection_at'])[:10]}"
        elif t.get("rule_count", 0) and not t.get("has_fixtures"):
            comment = f"{t['rule_count']} rule(s) with no tested fixtures: not counted as covered"
        else:
            comment = f"{t.get('rule_count', 0)} rule(s), all disabled"
        techniques.append({"techniqueID": t["technique_id"], "score": t.get("enabled_rule_count", 0) if covered else 0,
                           "comment": comment, "enabled": True,
                           "metadata": [{"name": "tactics", "value": ", ".join(t.get("tactics", []))}]})
    top = max([t["score"] for t in techniques] + [1])
    summary = coverage.get("summary", {})
    return {
        "name": f"Logforge coverage: {tenant_name}",
        "versions": {"attack": "16", "navigator": "5.1.0", "layer": "4.5"},
        "domain": "enterprise-attack",
        "description": (f"Detection coverage exported {now:%Y-%m-%d %H:%M} UTC: "
                        f"{summary.get('covered_techniques', 0)} of {summary.get('total_techniques', 0)} techniques "
                        "covered by enabled, fixture-tested rules. Score = enabled rules."),
        "sorting": 3, "hideDisabled": False,
        "gradient": {"colors": ["#fde2e2", "#ffd166", "#06d6a0"], "minValue": 0, "maxValue": top},
        "legendItems": [{"label": "not covered", "color": "#fde2e2"}, {"label": "covered", "color": "#06d6a0"}],
        "techniques": techniques,
    }


# -- the report ---------------------------------------------------------------------------

def _median(stats: Optional[Dict[str, Any]]) -> Any:
    return (stats or {}).get("median")


def build(inputs: Dict[str, Any]) -> Dict[str, Any]:
    start, end = inputs["start"], inputs["end"]
    alerts = inputs.get("alerts_by_severity", {})
    cm = inputs.get("case_metrics", {})
    coverage = inputs.get("coverage", {}).get("summary", {})
    runs = inputs.get("playbook_runs", [])
    approvals = inputs.get("approvals", [])
    by_status: Dict[str, int] = {}
    for r in runs:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    breaches = cm.get("sla_breaches", {})
    case_rows = []
    for sev in SEVERITIES:
        s = (cm.get("by_severity") or {}).get(sev)
        if not s:
            continue
        case_rows.append([sev, s.get("cases", 0), s.get("open", 0), _median(s.get("mtta_minutes")),
                          _median(s.get("mttr_minutes")), (breaches.get("acknowledge") or {}).get(sev, 0),
                          (breaches.get("resolve") or {}).get(sev, 0)])
    sections = [
        {"title": "Summary", "kind": "kv", "rows": [
            ["Alerts", sum(alerts.values())],
            ["Cases", cm.get("cases", 0)],
            ["Open cases", cm.get("open_total", 0)],
            ["ATT&CK techniques covered", f"{coverage.get('covered_techniques', 0)} of "
                                          f"{coverage.get('total_techniques', 0)}"],
            ["Playbook runs", len(runs)],
        ]},
        {"title": "Alerts by severity", "kind": "table", "columns": ["Severity", "Alerts"],
         "rows": [[s, alerts.get(s, 0)] for s in SEVERITIES]},
        {"title": "Case response", "kind": "table",
         "columns": ["Severity", "Cases", "Open", "MTTA min", "MTTR min", "Ack SLA missed", "Resolve SLA missed"],
         "note": "MTTA, MTTR: median minutes to acknowledge and to resolve.", "rows": case_rows},
        {"title": "Detection coverage", "kind": "kv", "rows": [
            ["Techniques covered (enabled, fixture-tested rules)", coverage.get("covered_techniques", 0)],
            ["Techniques with rules", coverage.get("total_techniques", 0)],
            ["Rules awaiting tested fixtures", coverage.get("awaiting_content", 0)],
            ["Rules", coverage.get("total_rules", 0)],
        ]},
        {"title": "Retention", "kind": "table", "columns": ["Data", "Searchable days", "Archive days"],
         "rows": [[r["data_type"], r["searchable_days"], r["archive_days"] or "none"]
                  for r in inputs.get("retention", [])]},
        {"title": "Response automation", "kind": "kv", "rows": [
            *[[f"Runs {status.replace('_', ' ')}", n] for status, n in sorted(by_status.items())],
            ["Containment approvals given", sum(1 for a in approvals if a.get("approved"))],
            ["Containment approvals refused", sum(1 for a in approvals if not a.get("approved"))],
        ]},
    ]
    return {"title": "Security operations report", "tenant": inputs.get("tenant", ""),
            "period": {"start": f"{start:%Y-%m-%d}", "end": f"{end:%Y-%m-%d}", "days": (end - start).days},
            "generated_at": inputs.get("generated_at", end).isoformat(), "sections": sections}


# -- compliance evidence ---------------------------------------------------------------------

STALE_DAYS = 90
ADMIN_ROLES = ("tenant_admin",)


def _day(value: Any) -> str:
    if not value:
        return "never"
    return value.strftime("%Y-%m-%d") if hasattr(value, "strftime") else str(value)[:10]


def _older(value: Any, end: datetime, days: int) -> bool:
    if not value:
        return True
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return end - value > timedelta(days=days)


FRAMEWORKS = {"soc2_iso27001": "SOC 2 and ISO 27001", "pci_dss": "PCI DSS v4.0", "hipaa": "HIPAA Security Rule"}


def _check(control: str, requirement: str, ok: Optional[bool], evidence: str) -> List[Any]:
    status = "met" if ok else ("review" if ok is None else "attention")
    return [control, requirement, status, evidence]


def controls(framework: str, inputs: Dict[str, Any]) -> List[List[Any]]:
    """Framework controls checked against the tenant's settings and records: [control, requirement, status,
    evidence]. "met" means the evidence shows the setting or record the control asks for; "attention" that it
    doesn't; "review" that a person has to judge it. Evidence for an auditor, not a certification."""
    end = inputs["end"]
    users = [u for u in inputs.get("users", []) if u.get("status") == "active"]
    keys = [k for k in inputs.get("api_keys", []) if k.get("is_active")]
    policy = inputs.get("session_policy") or {}
    chain = inputs.get("audit_chain") or {}
    key = inputs.get("cmk") or {}
    retention = {r["data_type"]: r for r in inputs.get("retention", [])}
    logs = retention.get("logs") or {}
    no_mfa = [u["email"] for u in users if not u.get("mfa")]
    stale = [u["email"] for u in users if _older(u.get("last_login_at"), end, STALE_DAYS)]
    no_expiry = [k["name"] for k in keys if not k.get("expires_at")]
    idle = int(policy.get("idle_minutes") or 0)
    sealed = int(chain.get("segments") or 0) > 0 and not chain.get("stale")
    audited = sum(int(a.get("count", 0)) for a in inputs.get("audit", []))
    searchable, archived = int(logs.get("searchable_days") or 0), int(logs.get("archive_days") or 0)
    cm = inputs.get("case_metrics", {})
    cmk_on = key.get("status") == "active"
    some = lambda xs: ", ".join(xs[:5]) + (f" and {len(xs) - 5} more" if len(xs) > 5 else "")  # noqa: E731
    if framework == "pci_dss":
        return [
            _check("7.2.4", "User accounts and access privileges reviewed at least every six months", None,
                   f"{len(users)} active accounts with roles listed under Access review"),
            _check("8.2.6", f"Inactive accounts removed or disabled within {STALE_DAYS} days", not stale,
                   f"not seen in {STALE_DAYS} days: {some(stale)}" if stale else "none"),
            _check("8.4.2", "MFA for all access into the cardholder data environment",
                   not no_mfa or policy.get("require_mfa"),
                   ("two-step sign-in required by session policy" if policy.get("require_mfa") else
                    f"without MFA: {some(no_mfa)}" if no_mfa else "every active user has MFA")),
            _check("8.2.8", "Sessions idle for more than 15 minutes require re-authentication", 0 < idle <= 15,
                   f"idle timeout {idle} minutes" if idle else "no idle timeout set (Settings, Access)"),
            _check("8.6.3", "Application and system account credentials protected and changed periodically",
                   not no_expiry, f"API keys without an expiry: {some(no_expiry)}" if no_expiry else "every key expires"),
            _check("10.2.1", "Audit logs enabled and active", audited > 0, f"{audited} audited changes in the period"),
            _check("10.3.2", "Audit log files protected from modification", sealed,
                   f"{chain.get('segments', 0)} sealed segment(s) under Object Lock" if sealed
                   else "immutable audit log not sealing (Settings, Compliance)"),
            _check("10.5.1", "Audit log history retained 12 months, the last 3 immediately available",
                   searchable >= 90 and searchable + archived >= 365,
                   f"logs searchable {searchable} days, archived {archived} more"),
            _check("3.6.1", "Cryptographic keys protecting stored data are managed", cmk_on or None,
                   f"customer-managed key: {key.get('provider')}" if cmk_on else "platform key (LOGFORGE_SECRETS_KEY)"),
            _check("12.10.1", "An incident response plan exists and is followed", None,
                   f"{cm.get('cases', 0)} cases in the period, {cm.get('open_total', 0)} open"),
        ]
    if framework == "hipaa":
        return [
            _check("164.308(a)(1)(ii)(D)", "Information system activity review", audited > 0,
                   f"{audited} audited changes in the period"),
            _check("164.308(a)(3)(ii)(C)", "Termination procedures: access ended when employment ends", not stale,
                   f"not seen in {STALE_DAYS} days: {some(stale)}" if stale else "none"),
            _check("164.308(a)(4)", "Information access management", None,
                   f"{len(users)} active accounts with roles listed under Access review"),
            _check("164.308(a)(6)", "Security incident procedures", None,
                   f"{cm.get('cases', 0)} cases in the period, {cm.get('open_total', 0)} open"),
            _check("164.312(a)(2)(iii)", "Automatic logoff", idle > 0,
                   f"idle timeout {idle} minutes" if idle else "no idle timeout set (Settings, Access)"),
            _check("164.312(a)(2)(iv)", "Encryption and decryption", cmk_on or None,
                   f"customer-managed key: {key.get('provider')}" if cmk_on else "platform key (LOGFORGE_SECRETS_KEY)"),
            _check("164.312(b)", "Audit controls", audited > 0 and sealed,
                   f"{audited} audited changes; {chain.get('segments', 0)} sealed segment(s)"),
            _check("164.312(c)(1)", "Integrity: protect information from improper alteration", sealed,
                   "audit segments under Object Lock, hash-chained" if sealed else "immutable audit log not sealing"),
            _check("164.312(d)", "Person or entity authentication", not no_mfa or policy.get("require_mfa"),
                   ("two-step sign-in required by session policy" if policy.get("require_mfa") else
                    f"without MFA: {some(no_mfa)}" if no_mfa else "every active user has MFA")),
            _check("164.316(b)(2)(i)", "Retain documentation six years", searchable + archived >= 6 * 365,
                   f"logs kept {searchable + archived} days in all"),
        ]
    return []


def build_compliance(inputs: Dict[str, Any], framework: str = "soc2_iso27001") -> Dict[str, Any]:
    """Evidence for SOC 2 and ISO 27001 controls from the tenant's own records:
    the access review (users, roles, MFA, API keys), the audit trail, retention
    and legal holds, and incident response. Each section names the controls.
    With framework pci_dss or hipaa, a Controls section first checks that
    framework's controls against the same records and the tenant's settings."""
    if framework not in FRAMEWORKS:
        raise ValueError(f"framework is one of {', '.join(FRAMEWORKS)}")
    start, end = inputs["start"], inputs["end"]
    users = inputs.get("users", [])
    active = [u for u in users if u.get("status") == "active"]
    keys = inputs.get("api_keys", [])
    active_keys = [k for k in keys if k.get("is_active")]
    audit = inputs.get("audit", [])
    holds = inputs.get("legal_holds", [])
    cm = inputs.get("case_metrics", {})
    breaches = cm.get("sla_breaches", {})
    sections = [
        {"title": "Summary", "kind": "kv", "rows": [
            ["Active users", len(active)],
            ["Administrators", sum(1 for u in active if set(u.get("roles", [])) & set(ADMIN_ROLES))],
            ["Active users without MFA", sum(1 for u in active if not u.get("mfa"))],
            [f"Active users not seen in {STALE_DAYS} days", sum(1 for u in active if _older(u.get("last_login_at"), end, STALE_DAYS))],
            ["Active API keys", len(active_keys)],
            [f"API keys unused in {STALE_DAYS} days", sum(1 for k in active_keys if _older(k.get("last_used"), end, STALE_DAYS))],
            ["API keys without an expiry", sum(1 for k in active_keys if not k.get("expires_at"))],
            ["Audited changes", sum(int(a.get("count", 0)) for a in audit)],
            ["Active legal holds", sum(1 for h in holds if h.get("status") == "active")],
        ]},
        {"title": "Access review (SOC 2 CC6.2, CC6.3; ISO 27001 A.5.15, A.5.18)", "kind": "table",
         "columns": ["User", "Roles", "Status", "Last sign-in", "MFA"],
         "note": f"Review each account: remove leavers, check administrators, and follow up on MFA off or no sign-in for {STALE_DAYS} days.",
         "rows": [[u["email"], ", ".join(list(u.get("roles", [])) + list(u.get("custom_roles", []))),
                   u.get("status", ""), _day(u.get("last_login_at")), "yes" if u.get("mfa") else "no"]
                  for u in sorted(users, key=lambda u: u["email"])]},
        {"title": "API keys (SOC 2 CC6.1; ISO 27001 A.5.17, A.8.5)", "kind": "table",
         "columns": ["Key", "Created by", "Scope", "Last used", "Expires", "Active"],
         "note": "Keys with an empty scope act with their creator's roles.",
         "rows": [[k["name"], k.get("created_by", ""), ", ".join(k.get("permissions") or []) or "creator's roles",
                   _day(k.get("last_used")), _day(k.get("expires_at")) if k.get("expires_at") else "never",
                   "yes" if k.get("is_active") else "no"] for k in keys]},
        {"title": "Audit trail (SOC 2 CC7.2, CC8.1; ISO 27001 A.8.15)", "kind": "table",
         "columns": ["Action", "Resource", "Changes"],
         "note": "Changes recorded in the audit log during the period, by kind. The full log: Settings, Compliance.",
         "rows": sorted([[a["action_type"], a["resource_type"], int(a.get("count", 0))] for a in audit],
                        key=lambda r: -r[2])},
        {"title": "Retention (SOC 2 CC6.5; ISO 27001 A.5.33, A.8.10)", "kind": "table",
         "columns": ["Data", "Searchable days", "Archive days"],
         "rows": [[r["data_type"], r["searchable_days"], r["archive_days"] or "none"]
                  for r in inputs.get("retention", [])]},
        {"title": "Legal holds (ISO 27001 A.5.33)", "kind": "table", "columns": ["Reason", "Status", "From", "Until"],
         "rows": [[h.get("reason", ""), h.get("status", ""), _day(h.get("start_date")),
                   _day(h.get("end_date")) if h.get("end_date") else "open"] for h in holds]},
        {"title": "Incident response (SOC 2 CC7.3, CC7.4, CC7.5; ISO 27001 A.5.24, A.5.26)", "kind": "kv", "rows": [
            ["Cases in the period", cm.get("cases", 0)],
            ["Open cases", cm.get("open_total", 0)],
            ["Acknowledge SLA missed", sum((breaches.get("acknowledge") or {}).values())],
            ["Resolve SLA missed", sum((breaches.get("resolve") or {}).values())],
        ]},
    ]
    checks = controls(framework, inputs)
    if checks:
        sections.insert(1, {"title": f"{FRAMEWORKS[framework]} controls", "kind": "table",
                            "columns": ["Control", "Requirement", "Status", "Evidence"], "rows": checks,
                            "note": "met: the records show what the control asks for; attention: they don't; "
                                    "review: a person judges it. Evidence for an assessor, not a certification."})
    title = "Compliance evidence report" + (f": {FRAMEWORKS[framework]}" if checks else "")
    return {"title": title, "framework": framework,
            "tenant": inputs.get("tenant", ""),
            "period": {"start": f"{start:%Y-%m-%d}", "end": f"{end:%Y-%m-%d}", "days": (end - start).days},
            "generated_at": inputs.get("generated_at", end).isoformat(), "sections": sections}


def to_csv(report: Dict[str, Any]) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([f"# {report['title']}: {report['tenant']}, {report['period']['start']} to {report['period']['end']}"])
    for section in report["sections"]:
        w.writerow([])
        w.writerow([f"# {section['title']}"])
        if section["kind"] == "table":
            w.writerow(section["columns"])
        for row in section["rows"]:
            w.writerow(["" if v is None else v for v in row])
    return out.getvalue()


# -- PDF -------------------------------------------------------------------------------------

def _lines(report: Dict[str, Any]) -> List[Tuple[str, str]]:
    """(style, text) lines: title, h (section heading), t (text), m (monospaced table row)."""
    p = report["period"]
    lines = [("title", report["title"]), ("t", f"{report['tenant']}  |  {p['start']} to {p['end']} ({p['days']} days)"),
             ("t", f"Generated {report['generated_at'][:16].replace('T', ' ')} UTC by Logforge"), ("t", "")]
    for section in report["sections"]:
        lines.append(("h", section["title"]))
        if section["kind"] == "kv":
            width = max(len(str(k)) for k, _ in section["rows"]) if section["rows"] else 0
            lines += [("m", f"{str(k).ljust(width)}  {'' if v is None else v}") for k, v in section["rows"]]
        else:
            cols = section["columns"]
            cells = [[("-" if v is None else str(v)) for v in row] for row in section["rows"]]
            widths = [min(28, max([len(c)] + [len(r[i]) for r in cells])) for i, c in enumerate(cols)]
            fmt = lambda row: "  ".join(str(v)[:widths[i]].ljust(widths[i]) for i, v in enumerate(row))  # noqa: E731
            lines += [("m", fmt(cols))] + [("m", fmt(r)) for r in cells]
            if not cells:
                lines.append(("t", "None in this period."))
            if section.get("note"):
                lines.append(("t", section["note"]))
        lines.append(("t", ""))
    return lines


def _escape(text: str) -> str:
    text = text.encode("latin-1", "replace").decode("latin-1")
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def to_pdf(report: Dict[str, Any]) -> bytes:
    """A4 PDF. Latin-1 text uses the built-in Helvetica/Courier fonts; a report with
    other characters (a tenant or rule name in Greek or Cyrillic...) embeds DejaVu
    fonts instead (pdf_fonts.py), so its text isn't lost."""
    import pdf_fonts

    width, height, margin = 595, 842, 50  # A4 in points
    fonts = {"title": ("F2", 16, 22), "h": ("F2", 12, 18), "t": ("F1", 9, 13), "m": ("F3", 8, 11)}
    lines = _lines(report)
    unicode = pdf_fonts.available() and not all(_latin1(text) for _, text in lines)
    embedded = {key: pdf_fonts.TrueTypeFont.load(f) for key, f in pdf_fonts.FONTS.items()} if unicode else {}
    used: Dict[str, list] = {key: [] for key in embedded}

    def show(font: str, size: int, x: float, y: float, text: str) -> str:
        if unicode:
            hexed, glyphs = embedded[font].encode(text)
            used[font] += glyphs
            return f"BT /{font} {size} Tf {x} {y} Td {hexed} Tj ET"
        return f"BT /{font} {size} Tf {x} {y} Td ({_escape(text)}) Tj ET"

    pages: List[List[str]] = [[]]
    y = height - margin
    for style, text in lines:
        font, size, lead = fonts[style]
        chunks = [text[i:i + 110] for i in range(0, len(text), 110)] or [""]
        for chunk in chunks:
            if y - lead < margin:
                pages.append([])
                y = height - margin
            y -= lead
            pages[-1].append(show(font, size, margin, y, chunk))
    footers = [show("F1", 8, margin, 25, f"Page {n} of {len(pages)}") for n in range(1, len(pages) + 1)]
    objects: List[bytes] = []

    def add(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    catalog = add(b"")  # filled in below
    pages_obj = add(b"")
    if unicode:
        f1, f2, f3 = (embedded[key].pdf_objects(add, used[key]) for key in ("F1", "F2", "F3"))
    else:
        f1 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        f2 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        f3 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>")
    kids = []
    for page, footer in zip(pages, footers):
        stream = zlib.compress("\n".join(page + [footer]).encode("latin-1"))
        content = add(b"<< /Length %d /Filter /FlateDecode >>\r\nstream\r\n" % len(stream) + stream + b"\r\nendstream")
        kids.append(add(("<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %d %d] /Contents %d 0 R "
                         "/Resources << /Font << /F1 %d 0 R /F2 %d 0 R /F3 %d 0 R >> >> >>"
                         % (pages_obj, width, height, content, f1, f2, f3)).encode()))
    objects[catalog - 1] = b"<< /Type /Catalog /Pages %d 0 R >>" % pages_obj
    objects[pages_obj - 1] = ("<< /Type /Pages /Kids [%s] /Count %d >>"
                              % (" ".join(f"{k} 0 R" for k in kids), len(kids))).encode()
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, catalog, xref)
    return bytes(out)


def _latin1(text: str) -> bool:
    try:
        text.encode("latin-1")
        return True
    except UnicodeEncodeError:
        return False


# -- schedules -------------------------------------------------------------------------------

PERIODS = {"daily": timedelta(days=1), "weekly": timedelta(days=7), "monthly": timedelta(days=31)}


def _slot(schedule: Dict[str, Any], now: datetime) -> Optional[datetime]:
    """The most recent send time at or before now."""
    hour = int(schedule.get("hour", 7))
    today = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    every = schedule.get("every", "weekly")
    if every == "daily":
        return today if today <= now else today - timedelta(days=1)
    if every == "weekly":
        slot = today - timedelta(days=today.weekday())  # Monday
        return slot if slot <= now else slot - timedelta(days=7)
    if every == "monthly":
        slot = today.replace(day=1)
        if slot > now:
            prev = (slot - timedelta(days=1)).replace(day=1)
            slot = prev
        return slot
    return None


FIRST_SEND_GRACE = timedelta(hours=6)


def due(schedule: Dict[str, Any], last_sent: Optional[datetime], now: datetime) -> bool:
    """Sent once per slot. A schedule never sent waits for its first slot (or
    sends within FIRST_SEND_GRACE of one), rather than at once for a period
    that ended before it existed."""
    slot = _slot(schedule, now)
    if slot is None:
        return False
    if last_sent is None:
        return now - slot <= FIRST_SEND_GRACE
    return last_sent < slot


def window(schedule: Dict[str, Any], now: datetime) -> Tuple[datetime, datetime]:
    every = schedule.get("every", "weekly")
    days = {"daily": 1, "weekly": 7, "monthly": 31}[every]
    return now - timedelta(days=days if every != "monthly" else 31), now


def period_of(start: datetime, end: datetime) -> Dict[str, Any]:
    return {"start": start.astimezone(timezone.utc), "end": end.astimezone(timezone.utc)}


__all__ = ["navigator_layer", "build", "to_csv", "to_pdf", "due", "window", "SEVERITIES", "Sequence"]
