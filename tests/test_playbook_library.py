"""
The playbook library (packages/playbooks, apps/api/playbooks/library.py): one
playbook per use case, installed onto a tenant's integrations, and run end to
end against mocked services:

  a pack sample event -> the pack's pipeline -> the detection engine -> the alert
  -> the installed playbook's trigger -> approval -> containment through the
  guardrails -> the vendor (fake) called with the right target -> the audit.

Every UC1-UC5 scenario is timed (in process; the dispatcher's tick, 15 s by
default, and the person approving come on top in a deployment).
"""

import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests"))

import source_packs  # noqa: E402
from integrations import response  # noqa: E402
from playbooks import library, model  # noqa: E402
from test_response_actions import FakeOkta, MemoryStore  # noqa: E402
from test_response_endpoint import FakeFalcon  # noqa: E402
from test_response_network import FakePanos  # noqa: E402

INTEGRATIONS = {
    "okta-prod": {"id": "i-okta", "name": "okta-prod", "kind": "okta", "config": {"org_url": "https://acme.okta.example"},
                  "secrets": {"api_token": "okta-token"}},
    "entra": {"name": "entra", "kind": "entra_id", "config": {"tenant_id": "t", "client_id": "c"}, "secrets": {}},
    "gws": {"name": "gws", "kind": "google_workspace", "config": {}, "secrets": {}},
    "falcon": {"name": "falcon", "kind": "crowdstrike", "config": {"client_id": "c"}, "secrets": {"client_secret": "s"}},
    "mde": {"name": "mde", "kind": "defender_endpoint", "config": {}, "secrets": {}},
    "s1": {"name": "s1", "kind": "sentinelone", "config": {}, "secrets": {}},
    "aws-prod": {"name": "aws-prod", "kind": "aws", "config": {"access_key_id": "a", "region": "us-east-1"},
                 "secrets": {"secret_access_key": "b"}},
    "pa": {"name": "pa", "kind": "panos", "config": {"firewall_url": "https://fw.acme.example"},
           "secrets": {"api_key": "pan-key"}},
    "fgt": {"name": "fgt", "kind": "fortinet", "config": {}, "secrets": {}},
    "soc-slack": {"name": "soc-slack", "kind": "slack", "config": {}, "secrets": {}},
    "jira": {"name": "jira", "kind": "jira_issue", "config": {}, "secrets": {}},
}


def test_the_catalogue_names_its_roles():
    found = {p["id"]: p for p in library.catalogue()}
    assert sorted(found) == ["uc1-account-takeover", "uc2-ransomware-precursors", "uc3-cloud-control-plane",
                             "uc4-data-exfiltration", "uc5-privileged-misuse"]
    assert found["uc2-ransomware-precursors"]["required_roles"] == ["edr"]
    assert found["uc2-ransomware-precursors"]["kinds"]["edr"] == ["crowdstrike", "defender_endpoint", "sentinelone",
                                                                  "velociraptor"]


@pytest.mark.parametrize("library_id, role, names", [
    ("uc1-account-takeover", "identity", ["okta-prod", "entra", "gws"]),
    ("uc2-ransomware-precursors", "edr", ["falcon", "mde", "s1"]),
    ("uc3-cloud-control-plane", "cloud", ["aws-prod"]),
    ("uc4-data-exfiltration", "egress", ["pa", "fgt"]),
    ("uc5-privileged-misuse", "identity", ["okta-prod", "entra", "gws"]),
])
def test_every_playbook_installs_on_every_product_and_validates(library_id, role, names):
    for name in names:
        for extras in ({}, {"chat": "soc-slack", "ticket": "jira"}):
            text = library.render(library_id, {role: name, **extras}, INTEGRATIONS)
            pb = model.parse(text, integrations=INTEGRATIONS)
            assert "$" not in text
            kinds = [s.spec.get("integration") for s in pb.steps if s.type == "action"]
            assert name in kinds and (("jira" in kinds) == bool(extras))
            for approval in (s for s in pb.steps if s.type == "approval"):
                assert approval.spec.get("notify") == (["soc-slack"] if extras else None)


def test_installation_refuses_a_missing_or_wrong_integration():
    with pytest.raises(library.LibraryError, match="needs a edr integration"):
        library.render("uc2-ransomware-precursors", {}, INTEGRATIONS)
    with pytest.raises(library.LibraryError, match="cannot be the edr"):
        library.render("uc2-ransomware-precursors", {"edr": "okta-prod"}, INTEGRATIONS)
    with pytest.raises(library.LibraryError, match="no library playbook"):
        library.render("../etc/passwd", {}, INTEGRATIONS)


# -- end to end -------------------------------------------------------------------------------

def alert_from_pack(pack_id: str, rule_id: str):
    """The first sample event of the pack that fires the rule, through the pack's pipeline and the engine."""
    from correlation import CorrelationStore
    from sigma_engine import SigmaConditionEvaluator, SigmaRuleEngine
    from sigmahq_import import Corpus

    pack = source_packs.load_pack(ROOT / "packages" / "packs" / pack_id)
    corpus = Corpus({}, {}, {}, {pack_id: pack})
    engine = SigmaRuleEngine.__new__(SigmaRuleEngine)
    engine.condition_evaluator = SigmaConditionEvaluator()
    engine.correlation_store = CorrelationStore()

    async def publish(_):
        pass

    engine._publish_detection_event = publish
    rule = next(r for r in pack.rules if r["id"] == rule_id)
    for sample in pack.samples:
        for line in sample.lines:
            event = corpus.run(pack_id, sample.service, line)
            if event is None:
                continue
            event = json.loads(json.dumps(event, default=str))
            matches = asyncio.run(engine.evaluate_logs_against_rules([event], [rule], "t1", logs_normalized=True))
            if matches:
                return {"id": "alert-1", "rule_id": rule_id, "title": rule["title"], "severity": rule["level"],
                        "status": "new", "raw_log_data": json.dumps(event), "mitre_techniques": []}
    raise AssertionError(f"no sample of {pack_id} fires {rule_id}")


def run_scenario(monkeypatch, library_id, mapping, pack_id, rule_id, transport, aws=None):
    from playbooks import service
    from services.case_service import alert_summary

    store = MemoryStore()
    monkeypatch.setattr(response, "ResponseStore", lambda client: store)
    began = time.perf_counter()
    row = alert_from_pack(pack_id, rule_id)
    summary = alert_summary(row)
    ctx = {"tenant": {"id": "t1"}, "alert": {**service._alert_context(row), "entities": summary["entities"]}}
    pb = model.parse(library.render(library_id, mapping, INTEGRATIONS), integrations=INTEGRATIONS)
    assert pb.matches("alert", ctx), ctx["alert"]
    runner = service.build_runner(client=object(), http=httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    runner.integrations = lambda tenant: INTEGRATIONS

    async def search(tenant, spec, ctx):
        return {"rows": [], "count": 0, "query": spec["query"]}

    runner.search = search
    run = asyncio.run(runner.start("t1", pb, "alert", ctx))
    assert run.status == "waiting_approval"
    while run.status == "waiting_approval":  # each containment step has its own approval
        run = asyncio.run(runner.decide(run, pb, run.waiting_step()["id"], "approve", "lead@acme.example"))
    seconds = time.perf_counter() - began
    return run, store.list("t1"), ctx, seconds


def test_uc1_account_takeover_contained(monkeypatch):
    okta = FakeOkta()
    okta_users = {}

    def handler(request):  # any user the alert names exists
        if request.method == "GET":
            okta_users[request.url.path] = True
            return httpx.Response(200, json={"id": "00u9", "status": "ACTIVE"})
        return okta(request)

    run, audit, ctx, seconds = run_scenario(monkeypatch, "uc1-account-takeover", {"identity": "okta-prod"}, "identity",
                                            "identity-okta-mfa-reset", handler)
    assert run.status == "succeeded", run.steps
    assert [a["operation"] for a in audit] == ["revoke_sessions", "reset_mfa"]
    assert all(a["status"] == "done" and a["approved_by"] == "lead@acme.example" for a in audit)
    assert audit[0]["target"] == ctx["alert"]["entities"]["user"][0] and seconds < 5


def test_uc2_ransomware_host_isolated(monkeypatch):
    response._TOKENS.clear()
    falcon = FakeFalcon(hosts={})

    def handler(request):
        if request.url.path == "/devices/queries/devices/v1":
            return httpx.Response(200, json={"resources": ["c" * 32]})
        return falcon(request)

    run, audit, ctx, seconds = run_scenario(monkeypatch, "uc2-ransomware-precursors", {"edr": "falcon"},
                                            "crowdstrike", "crowdstrike-shadow-copy-deletion", handler)
    assert run.status == "succeeded", run.steps
    assert audit[0]["operation"] == "contain_host" and audit[0]["status"] == "done" and falcon.contained == {"c" * 32}
    assert audit[0]["target"] == ctx["alert"]["entities"]["hostname"][0] and audit[0]["reversible"] and seconds < 5


def test_uc3_key_disabled_and_logging_restarted(monkeypatch):
    import boto3
    from botocore.stub import Stubber

    from integrations import response_cloud

    clients = {s: boto3.client(s, region_name="us-east-1", aws_access_key_id="a", aws_secret_access_key="b")
               for s in ("iam", "cloudtrail")}
    stubs = {s: Stubber(c) for s, c in clients.items()}
    stubs["iam"].add_response("get_access_key_last_used", {"UserName": "ops-admin", "AccessKeyLastUsed": {
        "Region": "us-east-1", "ServiceName": "cloudtrail"}}, {"AccessKeyId": "AKIAIOSFODNN7EXAMPLE"})
    stubs["iam"].add_response("update_access_key", {}, {"UserName": "ops-admin", "AccessKeyId": "AKIAIOSFODNN7EXAMPLE",
                                                        "Status": "Inactive"})
    stubs["cloudtrail"].add_response("get_trail_status", {"IsLogging": False}, {"Name": "org-trail"})
    stubs["cloudtrail"].add_response("start_logging", {}, {"Name": "org-trail"})
    for stub in stubs.values():
        stub.activate()
    monkeypatch.setattr(response_cloud, "aws_client", lambda config, secrets, service: clients[service])
    run, audit, ctx, seconds = run_scenario(monkeypatch, "uc3-cloud-control-plane", {"cloud": "aws-prod"}, "aws",
                                            "aws-cloudtrail-tampering", lambda r: httpx.Response(404))
    assert run.status == "succeeded", run.steps
    assert [(a["operation"], a["target"], a["status"]) for a in audit] == [
        ("disable_access_key", "AKIAIOSFODNN7EXAMPLE", "done"), ("start_logging", "org-trail", "done")]
    assert [s["status"] for s in run.steps if s["id"] == "reblock_bucket"] == ["skipped"]
    for stub in stubs.values():
        stub.assert_no_pending_responses()
    assert seconds < 5


def test_uc4_destination_blocked_at_the_egress(monkeypatch):
    pa = FakePanos()

    def handler(request):
        return pa(request)

    run, audit, ctx, seconds = run_scenario(monkeypatch, "uc4-data-exfiltration", {"egress": "pa"}, "panos",
                                            "panos-outbound-smb", handler)
    assert run.status == "succeeded", run.steps
    target = ctx["alert"]["entities"]["dst_ip"][0]
    assert audit[0]["operation"] == "block_ip" and audit[0]["target"] == target and audit[0]["status"] == "done"
    assert f'<entry ip="{target}" persistent="1">' in pa.commands[-1]["cmd"] and seconds < 5


def test_uc5_privileged_account_suspended(monkeypatch):
    okta = FakeOkta()

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"id": "00u7", "status": "ACTIVE"})
        return okta(request)

    run, audit, ctx, seconds = run_scenario(monkeypatch, "uc5-privileged-misuse", {"identity": "okta-prod"},
                                            "windows", "windows-admin-group-add", handler)
    assert run.status == "succeeded", run.steps
    assert audit[0]["operation"] == "suspend_user" and audit[0]["status"] == "done" and audit[0]["reversible"]
    assert seconds < 5


def test_the_searches_are_valid_logforgeql():
    import yaml

    from ai.nl2query import compile_error

    for path in sorted(library.LIBRARY_DIR.glob("*.yml")):
        for step in yaml.safe_load(path.read_text())["steps"]:
            if "search" in step:
                query = step["search"]["query"].replace("{{ alert.entities.user.0 }}", "ana").replace(
                    "{{ alert.entities.hostname.0 }}", "ws-1").replace("{{ alert.entities.dst_ip.0 }}", "203.0.113.9")
                assert compile_error(query) is None, (path.name, step["id"])


@pytest.mark.parametrize("pack_id,rule_id,host,artifact", [
    ("windows", "windows-lsass-access", "WS042", "Windows.Remediation.Quarantine"),       # Sysmon
    ("tetragon", "tetragon-credential-file-read", "node-3", "Linux.Remediation.Quarantine"),  # eBPF
])
def test_uc2_contained_with_only_open_tools(monkeypatch, pack_id, rule_id, host, artifact):
    """Phase 8 exit criterion, without the lab: UC2 detected from Sysmon or Tetragon data and the host
    quarantined through Velociraptor (a gRPC server speaking Velociraptor's API definition)."""
    from concurrent import futures

    import grpc
    from pyvelociraptor import api_pb2_grpc
    from test_response_velociraptor import API_CONFIG, CLIENTS, FakeVelociraptor

    from integrations import response_velociraptor as velo

    monkeypatch.setattr("test_response_velociraptor.CLIENTS", CLIENTS + [
        {"client_id": "C.ws042", "hostname": "WS042", "os": "windows"},
        {"client_id": "C.node3", "hostname": "node-3", "os": "linux"}])
    fake = FakeVelociraptor()
    srv = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    api_pb2_grpc.add_APIServicer_to_server(fake, srv)
    port = srv.add_insecure_port("127.0.0.1:0")
    srv.start()
    velo.use_channel_factory(lambda cfg: grpc.insecure_channel(f"127.0.0.1:{port}"))
    INTEGRATIONS["velo"] = {"name": "velo", "kind": "velociraptor", "config": {}, "secrets": {"api_config_yaml": API_CONFIG}}
    try:
        run, audit, ctx, seconds = run_scenario(monkeypatch, "uc2-ransomware-precursors", {"edr": "velo"}, pack_id,
                                                rule_id, lambda request: httpx.Response(404))
    finally:
        velo.use_channel_factory(None)
        srv.stop(None)
        INTEGRATIONS.pop("velo")
    assert run.status == "succeeded", [(a.get("status"), a.get("error")) for a in audit] or run.steps
    assert audit[0]["operation"] == "quarantine_host" and audit[0]["status"] == "done" and audit[0]["reversible"]
    assert audit[0]["target"] == host
    assert fake.queries[-1][1]["Artifact"] == artifact and seconds < 10
