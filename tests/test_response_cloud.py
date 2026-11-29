"""
Cloud response actions (apps/api/integrations/response_cloud.py): AWS through
botocore's Stubber, Azure Resource Manager and Google Cloud through fake APIs.
"""

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "api"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from integrations import response, response_cloud  # noqa: E402
from test_response_actions import MemoryStore, http_for  # noqa: E402


def run(coro):
    return asyncio.run(coro)


# -- AWS -----------------------------------------------------------------------------------------

AWS = {"name": "aws-prod", "kind": "aws", "secrets": {"secret_access_key": "x"},
       "config": {"access_key_id": "AKIAX", "region": "eu-west-1", "quarantine_security_group_id": "sg-quarantine"}}


@pytest.fixture
def stubbed(monkeypatch):
    import boto3
    from botocore.stub import Stubber

    clients, stubbers = {}, {}

    def fake_client(config, secrets, service):
        if service not in clients:
            clients[service] = boto3.client(service, region_name="eu-west-1", aws_access_key_id="a",
                                            aws_secret_access_key="b")
            stubbers[service] = Stubber(clients[service])
            stubbers[service].activate()
        return clients[service]

    monkeypatch.setattr(response_cloud, "aws_client", fake_client)
    for service in ("ec2", "iam"):
        fake_client({}, {}, service)
    return stubbers


INSTANCE = {"Reservations": [{"Instances": [{
    "InstanceId": "i-0abc", "NetworkInterfaces": [{"NetworkInterfaceId": "eni-1", "Groups": [
        {"GroupId": "sg-web", "GroupName": "web"}, {"GroupId": "sg-ssh", "GroupName": "ssh"}]}],
    "BlockDeviceMappings": [{"DeviceName": "/dev/xvda", "Ebs": {"VolumeId": "vol-1"}}]}]}]}


def test_quarantine_moves_interfaces_and_undo_puts_the_groups_back(stubbed):
    ec2 = stubbed["ec2"]
    ec2.add_response("describe_instances", INSTANCE, {"InstanceIds": ["i-0abc"]})
    ec2.add_response("modify_network_interface_attribute", {},
                     {"NetworkInterfaceId": "eni-1", "Groups": ["sg-quarantine"]})
    ec2.add_response("modify_network_interface_attribute", {},
                     {"NetworkInterfaceId": "eni-1", "Groups": ["sg-web", "sg-ssh"]})
    store = MemoryStore()
    done = run(response.execute(store, "t1", AWS, "quarantine_instance", "i-0abc"))
    assert done["status"] == "done" and done["undo_state"] == {"groups": {"eni-1": ["sg-web", "sg-ssh"]}}
    undone = run(response.undo(store, "t1", done["id"], AWS, "ben"))
    assert undone["status"] == "done" and undone["output"]["restored"] == {"eni-1": ["sg-web", "sg-ssh"]}
    ec2.assert_no_pending_responses()


def test_quarantine_dry_run_asks_ec2_whether_it_is_permitted(stubbed):
    ec2 = stubbed["ec2"]
    ec2.add_response("describe_instances", INSTANCE, {"InstanceIds": ["i-0abc"]})
    ec2.add_client_error("modify_network_interface_attribute", service_error_code="DryRunOperation",
                         http_status_code=412,
                         expected_params={"DryRun": True, "NetworkInterfaceId": "eni-1", "Groups": ["sg-quarantine"]})
    entry = run(response.execute(MemoryStore(), "t1", AWS, "quarantine_instance", "i-0abc", dry_run=True))
    assert entry["status"] == "dry_run" and entry["output"]["permitted"] is True


def test_dry_run_reports_a_missing_permission(stubbed):
    ec2 = stubbed["ec2"]
    ec2.add_response("describe_instances", INSTANCE, {"InstanceIds": ["i-0abc"]})
    ec2.add_client_error("modify_network_interface_attribute", service_error_code="UnauthorizedOperation",
                         http_status_code=403)
    entry = run(response.execute(MemoryStore(), "t1", AWS, "quarantine_instance", "i-0abc", dry_run=True))
    assert entry["status"] == "failed" and "UnauthorizedOperation" in entry["error"]


def test_access_key_disabled_and_enabled(stubbed):
    iam = stubbed["iam"]
    iam.add_response("get_access_key_last_used", {"UserName": "ci-bot", "AccessKeyLastUsed": {
        "Region": "us-east-1", "ServiceName": "s3"}}, {"AccessKeyId": "AKIAIOSFODNN7EXAMPLE"})
    iam.add_response("update_access_key", {}, {"UserName": "ci-bot", "AccessKeyId": "AKIAIOSFODNN7EXAMPLE", "Status": "Inactive"})
    iam.add_response("update_access_key", {}, {"UserName": "ci-bot", "AccessKeyId": "AKIAIOSFODNN7EXAMPLE", "Status": "Active"})
    store = MemoryStore()
    done = run(response.execute(store, "t1", AWS, "disable_access_key", "AKIAIOSFODNN7EXAMPLE"))
    assert done["status"] == "done", done["error"]
    assert done["undo_state"] == {"user_name": "ci-bot"}
    assert run(response.undo(store, "t1", done["id"], AWS, "ben"))["status"] == "done"
    iam.assert_no_pending_responses()


def test_snapshots_are_evidence_and_cannot_be_undone(stubbed):
    ec2 = stubbed["ec2"]
    ec2.add_response("describe_instances", INSTANCE, {"InstanceIds": ["i-0abc"]})
    ec2.add_response("create_snapshot", {"SnapshotId": "snap-1"})
    store = MemoryStore()
    done = run(response.execute(store, "t1", AWS, "snapshot_instance", "i-0abc", params={"reason": "case 42"}))
    assert done["output"]["snapshots"] == ["snap-1"] and not done["reversible"]


def test_quarantine_needs_your_quarantine_group(stubbed):
    entry = run(response.execute(MemoryStore(), "t1", {**AWS, "config": {"access_key_id": "a", "region": "eu-west-1"}},
                                 "quarantine_instance", "i-0abc"))
    assert entry["status"] == "failed" and "quarantine_security_group_id" in entry["error"]


# -- Azure -----------------------------------------------------------------------------------------

VM = "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/web-1"
NIC = "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Network/networkInterfaces/web-1-nic"


class FakeArm:
    def __init__(self):
        self.nsg = "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Network/networkSecurityGroups/web"
        self.puts = []

    def __call__(self, request):
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "arm", "expires_in": 3600})
        assert request.headers["Authorization"] == "Bearer arm"
        if request.url.path == VM:
            return httpx.Response(200, json={"properties": {"networkProfile": {"networkInterfaces": [{"id": NIC}]}}})
        if request.method == "GET":
            return httpx.Response(200, json={"id": NIC, "location": "westeurope", "properties": {
                "ipConfigurations": [], "networkSecurityGroup": {"id": self.nsg} if self.nsg else None}})
        body = json.loads(request.content)
        self.nsg = (body["properties"].get("networkSecurityGroup") or {}).get("id")
        self.puts.append(self.nsg)
        return httpx.Response(200, json=body)


def test_azure_isolate_and_restore_the_nics_nsg():
    response._TOKENS.clear()
    arm, store = FakeArm(), MemoryStore()
    azure = {"name": "azure", "kind": "azure", "secrets": {"client_secret": "s"},
             "config": {"tenant_id": "t", "client_id": "c", "quarantine_nsg_id": "/subscriptions/s1/q/deny-all"}}
    before = arm.nsg
    done = run(response.execute(store, "t1", azure, "isolate_vm", VM, http=http_for(arm)))
    assert done["status"] == "done" and arm.nsg == "/subscriptions/s1/q/deny-all"
    undone = run(response.undo(store, "t1", done["id"], azure, "ben", http=http_for(arm)))
    assert undone["status"] == "done" and arm.nsg == before and arm.puts == ["/subscriptions/s1/q/deny-all", before]


# -- Google Cloud ------------------------------------------------------------------------------------

def test_gcp_isolate_replaces_tags_with_the_fingerprint_and_restores_them(monkeypatch):
    async def token(ctx, key_json, scope, subject=""):
        return "gcp"

    import connectors.gcp as gcp

    monkeypatch.setattr(gcp, "google_token", token)
    state = {"items": ["web", "http-server"], "fingerprint": "fp1"}
    calls = []

    def compute(request):
        calls.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json={"tags": dict(state)})
        body = json.loads(request.content)
        assert body["fingerprint"] == state["fingerprint"]
        state.update(items=body["items"], fingerprint=state["fingerprint"] + "+")
        return httpx.Response(200, json={})

    target = "projects/p1/zones/europe-west1-b/instances/web-1"
    integration = {"name": "gcp", "kind": "gcp", "secrets": {"service_account_json": "{}"},
                   "config": {"quarantine_tag": "logforge-quarantine"}}
    store = MemoryStore()
    done = run(response.execute(store, "t1", integration, "isolate_instance", target, http=http_for(compute)))
    assert done["status"] == "done" and state["items"] == ["logforge-quarantine"]
    run(response.undo(store, "t1", done["id"], integration, "ben", http=http_for(compute)))
    assert state["items"] == ["web", "http-server"]
    assert ("POST", f"/compute/v1/{target}/setTags") in calls
    bad = run(response.execute(MemoryStore(), "t1", integration, "isolate_instance", "web-1", http=http_for(compute)))
    assert bad["status"] == "failed" and "projects/<project>" in bad["error"]
