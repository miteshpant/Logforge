"""Pulled events work with their content packs (enterprise plan 2.2): each
pack's own samples are turned into what the connector would ingest, then put
through the pack's CI (routing, pipeline, every expected field, every rule).
Without this, the identity pack's pipeline failed on every Okta event the
connector pulled (it expected the raw event in msg), and Google Workspace
events never reached the pack (another service name)."""

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import pack_ci  # noqa: E402
from connectors.aws import CloudTrail  # noqa: E402
from connectors.aws_sqs import inline_events  # noqa: E402
from kafka_receiver import to_events  # noqa: E402
from connectors.identity import EntraId, GoogleWorkspace  # noqa: E402
from connectors.gcp import PubSub  # noqa: E402
from connectors.m365 import Microsoft365  # noqa: E402
from connectors.sources import GitHubAudit, OktaSystemLog  # noqa: E402
from source_packs import load_pack  # noqa: E402

PACKS = Path(__file__).resolve().parents[1] / "packages" / "packs"
NOW = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)


def via_okta(raw):
    return OktaSystemLog.event(raw)


def via_google(raw):
    return GoogleWorkspace.event((raw.get("id") or {}).get("applicationName") or "login", raw)


def via_cloudtrail(raw):
    return CloudTrail.event(raw)


def via_entra(raw):
    return EntraId.sign_in(raw) if "createdDateTime" in raw else EntraId.audit(raw)


def via_github(raw):
    return GitHubAudit.event(raw)


def via_m365(raw):
    return Microsoft365.event(raw)


def via_pubsub(raw):
    import base64

    return PubSub.event({"data": base64.b64encode(json.dumps(raw).encode()).decode(), "messageId": "1"}, "audit")


def via_eventbridge(raw):
    """A finding an EventBridge rule sent to the S3/SQS connector's queue."""
    events = inline_events(json.dumps(raw))
    assert len(events) == 1
    return events[0]


def via_event_hub(raw, service="azure_activity"):
    """An Azure Monitor or Defender streaming export, {"records": [...]}, read from an Event Hub by the Kafka
    receiver."""
    events = to_events("event-hub", 0, 7, json.dumps({"records": [raw]}).encode(), None, service=service)
    assert len(events) == 1
    return events[0]


def via_syslog(line, rfc5424=False, header=None, service="panos"):
    """A line through the syslog receiver (posted with LOGFORGE_SYSLOG_PIPELINE set, so the pipeline is forced
    whatever service the header gives). PAN-OS's default header has no program tag; NSS sends no header."""
    from syslog_receiver import _parser, to_event

    if header is None:
        header = "<14>1 2026-11-19T09:00:01Z PA-3220 - - - - " if rfc5424 else "<14>Nov 19 09:00:01 PA-3220 "
    event = to_event(_parser(), (header + line).encode(), "192.0.2.1")
    return {**event, "service": service}


# Sources whose samples reach Logforge as text through the syslog receiver.
RAW = {"panos": via_syslog, "zscaler": lambda line: via_syslog(line, header="", service="zscaler")}


CONVERT = {"okta": via_okta, "gworkspace": via_google, "cloudtrail": via_cloudtrail, "aws-cloudtrail": via_cloudtrail,
           "entra_id": via_entra, "github": via_github,
           "m365": via_m365, "gcp_audit": via_pubsub, "aws_findings": via_eventbridge,
           "azure_activity": via_event_hub, "mde": lambda raw: via_event_hub(raw, "mde")}


def run_with_connector_events(pack_id, monkeypatch):
    pack = load_pack(PACKS / pack_id)

    def connector_event(line, service, now):
        convert = CONVERT.get(service)
        if service in RAW:
            event = RAW[service](line)
        elif convert is None:  # a source with no connector (e.g. VPC flow): as shipped
            return original(line, service, now)
        else:
            event = convert(json.loads(line))
        assert event["service"] in ("okta", "gworkspace", "cloudtrail", "entra_id", "github", "m365", "gcp_audit",
                                    "aws_findings", "azure_activity", "mde", "panos", "zscaler")
        return {**event, "ts": event.get("ts") or now.isoformat(), "attrs": dict(event.get("attrs") or {})}

    original = pack_ci.sample_event
    monkeypatch.setattr(pack_ci, "sample_event", connector_event)
    return pack, pack_ci.check_pack(pack, NOW)


@pytest.mark.parametrize("pack_id", ["identity", "aws", "entra", "github", "m365", "gcp", "aws-security", "azure", "mde", "panos", "zscaler"])
def test_the_pack_handles_what_the_connector_pulls(pack_id, monkeypatch):
    pack, report = run_with_connector_events(pack_id, monkeypatch)
    covered = [s for s in pack.samples if s.service in CONVERT or s.service in RAW]
    assert covered, f"no sample of {pack_id} comes from a connector"
    assert report.ok, report.failures
    assert report.checked["rules"] >= 1 and report.checked["expectations"] >= 1


def test_connectors_use_the_packs_service_names():
    assert OktaSystemLog.service == "okta" and GoogleWorkspace.service == "gworkspace" and CloudTrail.service == "cloudtrail"
    assert Microsoft365.service == "m365"


def test_panos_lines_parse_the_same_through_rfc5424(monkeypatch):
    """RFC 5424 framing hands the receiver the CSV alone; the pack gives the same result."""
    monkeypatch.setitem(RAW, "panos", lambda line: via_syslog(line, rfc5424=True))
    pack, report = run_with_connector_events("panos", monkeypatch)
    assert report.ok, report.failures
