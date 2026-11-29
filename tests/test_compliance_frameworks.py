"""PCI DSS and HIPAA controls in the compliance evidence report (apps/api/reports.py, Phase 6)."""

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import reports  # noqa: E402

END = datetime(2026, 11, 29, tzinfo=timezone.utc)


def inputs(**overrides):
    base = {
        "start": END - timedelta(days=90), "end": END, "tenant": "acme",
        "users": [{"email": "dana@acme.test", "status": "active", "roles": ["tenant_admin"], "mfa": True,
                   "last_login_at": END - timedelta(days=1)},
                  {"email": "sam@acme.test", "status": "active", "roles": ["viewer"], "mfa": False,
                   "last_login_at": END - timedelta(days=200)}],
        "api_keys": [{"name": "ci", "is_active": True, "expires_at": None, "last_used": END}],
        "audit": [{"action_type": "update", "resource_type": "rule", "count": 12}],
        "retention": [{"data_type": "logs", "searchable_days": 90, "archive_days": 365}],
        "legal_holds": [], "case_metrics": {"cases": 4, "open_total": 1},
        "session_policy": {"idle_minutes": 15, "require_mfa": False},
        "audit_chain": {"segments": 12, "stale": False}, "cmk": {"status": "active", "provider": "aws_kms"},
    }
    base.update(overrides)
    return base


def status(rows, control):
    return next(r for r in rows if r[0] == control)[2]


def test_pci_controls():
    rows = reports.controls("pci_dss", inputs())
    assert status(rows, "8.2.6") == "attention"  # sam hasn't signed in for 200 days
    assert status(rows, "8.4.2") == "attention" and "sam@acme.test" in next(r for r in rows if r[0] == "8.4.2")[3]
    assert status(rows, "8.2.8") == "met" and status(rows, "10.3.2") == "met" and status(rows, "10.5.1") == "met"
    assert status(rows, "8.6.3") == "attention" and status(rows, "3.6.1") == "met" and status(rows, "7.2.4") == "review"
    fixed = reports.controls("pci_dss", inputs(session_policy={"idle_minutes": 30, "require_mfa": True},
                                                audit_chain={"segments": 0}, cmk={}))
    assert status(fixed, "8.4.2") == "met" and status(fixed, "8.2.8") == "attention"
    assert status(fixed, "10.3.2") == "attention" and status(fixed, "3.6.1") == "review"


def test_hipaa_controls():
    rows = reports.controls("hipaa", inputs())
    assert status(rows, "164.312(a)(2)(iii)") == "met" and status(rows, "164.312(c)(1)") == "met"
    assert status(rows, "164.316(b)(2)(i)") == "attention"  # 455 days kept, six years needed
    assert status(rows, "164.312(d)") == "attention"
    long = reports.controls("hipaa", inputs(retention=[{"data_type": "logs", "searchable_days": 90,
                                                        "archive_days": 2100}]))
    assert status(long, "164.316(b)(2)(i)") == "met"


def test_report_has_the_controls_section():
    soc = reports.build_compliance(inputs())
    assert soc["framework"] == "soc2_iso27001" and "controls" not in soc["sections"][1]["title"]
    pci = reports.build_compliance(inputs(), "pci_dss")
    assert pci["sections"][1]["title"] == "PCI DSS v4.0 controls" and pci["title"].endswith("PCI DSS v4.0")
    assert reports.to_csv(pci) and reports.to_pdf(reports.build_compliance(inputs(), "hipaa"))[:4] == b"%PDF"
    with pytest.raises(ValueError):
        reports.build_compliance(inputs(), "sox")
