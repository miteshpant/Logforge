"""Rules on the common schema fire on every source the packs map to their
class (enterprise plan 2.3): each shipped schema rule (tag schema.ocsf) is
run over every pack's parsed sample events, and must fire on exactly the
events it describes, from more than one source."""

import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))

import ocsf_schema  # noqa: E402
import pack_ci  # noqa: E402
from source_packs import load_pack  # noqa: E402

NOW = datetime(2026, 11, 19, 10, tzinfo=timezone.utc)


def schema_rules():
    out = {}
    for path in (ROOT / "packages" / "rules").rglob("*.yml"):
        for doc in yaml.safe_load_all(path.read_text()):
            if doc and doc.get("detection") and "schema.ocsf" in (doc.get("tags") or []):
                out[doc["id"]] = doc
    return out


@pytest.fixture(scope="module")
def events():
    """(pack, sample file, event) for every parsed sample event of every pack."""
    out = []
    for d in sorted((ROOT / "packages" / "packs").iterdir()):
        if d.is_dir() and not d.name.startswith("_"):
            report = pack_ci.check_pack(load_pack(d), NOW)
            out += [(d.name, f, e) for f, evs in report.events.items() for e in evs]
    return out


@pytest.fixture(scope="module")
def hits(events):
    matches = pack_ci._rule_matcher()
    found = defaultdict(list)
    for rule_id, rule in schema_rules().items():
        for pack, file, event in events:
            if matches(rule["detection"], event):
                found[rule_id].append((pack, file, event))
    return found


def _ocsf(event, path):
    return ocsf_schema.resolve(event, path)


def test_failed_logon_fires_on_every_failed_sign_in_of_every_pack(events, hits):
    failed = [(p, f) for p, f, e in events if str(_ocsf(e, "class_uid")) == "3002"
              and str(_ocsf(e, "status")).lower() == "failure"]
    got = [(p, f) for p, f, _ in hits["lf-schema-failed-logon"]]
    assert sorted(got) == sorted(failed)
    assert {p for p, _ in got} >= {"crowdstrike", "entra", "identity", "linux", "m365", "mde", "windows"}  # one rule, every pack with sign-ins
    assert {f for p, f in got if p == "identity"} == {"samples/okta.jsonl", "samples/gworkspace.jsonl"}


def test_process_from_temp_fires_on_linux_and_windows_only_there(hits):
    got = hits["lf-schema-process-from-temp"]
    assert {(p, str(_ocsf(e, "process.name"))) for p, _, e in got} == {
        ("linux", "xmrig"), ("windows", "winupdate.exe"),
        ("mde", "procdump64.exe")}  # Defender: procdump run from AppData\Local\Temp


def test_cloud_audit_logging_disabled_fires_on_aws_and_gcp(hits):
    got = hits["lf-schema-cloud-audit-logging-disabled"]
    assert sorted((p, str(_ocsf(e, "api.operation"))) for p, _, e in got) == [
        ("aws", "StopLogging"), ("gcp", "google.logging.v2.ConfigServiceV2.DeleteSink")]


def test_every_schema_rule_is_exercised_by_more_than_one_pack(hits):
    for rule_id in schema_rules():
        packs = {p for p, _, _ in hits[rule_id]}
        assert len(packs) >= 2, f"{rule_id} fires on {packs or 'no pack'}"
