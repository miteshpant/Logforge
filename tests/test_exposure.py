"""
Cloud and exposure context (enterprise plan Phase 9, apps/api/exposure/): inventories normalised to
assets, scanner and posture findings, lightweight IAM attack paths, and exposure in the risk score
(UC10: the same alert ranked differently with and without a critical exposure). Inputs are trimmed
copies of each tool's export format; the UC10 data is synthetic, not partner data.
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

from exposure import attack_paths as ap  # noqa: E402
from exposure import findings as fnd  # noqa: E402
from exposure import inventory as inv  # noqa: E402
from exposure.store import exposures, points  # noqa: E402

AWS_CONFIG = {"ConfigurationItems": [
    {"resourceType": "AWS::EC2::Instance", "resourceId": "i-0abc", "arn": "arn:aws:ec2:eu-west-1:111122223333:instance/i-0abc",
     "awsRegion": "eu-west-1", "accountId": "111122223333", "tags": {"Name": "web-01", "env": "prod", "owner": "payments"},
     "configuration": {"privateIpAddress": "10.0.1.15", "publicIpAddress": "203.0.113.20",
                       "privateDnsName": "ip-10-0-1-15.eu-west-1.compute.internal"}},
    {"resourceType": "AWS::RDS::DBInstance", "resourceId": "db-1", "arn": "arn:aws:rds:eu-west-1:111122223333:db:orders",
     "awsRegion": "eu-west-1", "accountId": "111122223333", "tags": [{"key": "criticality", "value": "high"}],
     "configuration": json.dumps({"publiclyAccessible": False, "endpoint": {"address": "orders.abc.eu-west-1.rds.amazonaws.com"}})},
    {"resourceType": "AWS::S3::Bucket", "resourceId": "exports", "arn": "arn:aws:s3:::acme-exports", "accountId": "111122223333",
     "supplementaryConfiguration": {"PublicAccessBlockConfiguration": {"blockPublicAcls": False, "blockPublicPolicy": False,
                                                                        "ignorePublicAcls": False, "restrictPublicBuckets": False}}},
]}
AZURE = {"data": [
    {"id": "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm-jump", "name": "vm-jump",
     "type": "Microsoft.Compute/virtualMachines", "location": "westeurope", "subscriptionId": "s1", "tags": {"tier": "tier0"},
     "properties": {"osProfile": {"computerName": "JUMP01"}}},
    {"id": "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Network/networkInterfaces/nic1", "name": "nic1",
     "type": "Microsoft.Network/networkInterfaces", "subscriptionId": "s1",
     "properties": {"virtualMachine": {"id": "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm-jump"}}},
    {"id": "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Network/publicIPAddresses/pip1", "name": "pip1",
     "type": "Microsoft.Network/publicIPAddresses", "subscriptionId": "s1",
     "properties": {"ipAddress": "198.51.100.40", "ipConfiguration": {
         "id": "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Network/networkInterfaces/nic1/ipConfigurations/ipconfig1"}}},
]}
GCP = "\n".join(json.dumps(x) for x in [
    {"name": "//compute.googleapis.com/projects/acme-prod/zones/europe-west1-b/instances/build-1",
     "assetType": "compute.googleapis.com/Instance", "resource": {"location": "europe-west1-b", "data": {
         "name": "build-1", "labels": {"env": "staging"},
         "networkInterfaces": [{"networkIP": "10.10.0.5", "accessConfigs": [{"natIP": "192.0.2.77"}]}]}}}])
K8S = {"items": [
    {"kind": "Service", "metadata": {"name": "api", "namespace": "payments"},
     "spec": {"type": "LoadBalancer", "clusterIP": "10.96.0.12"}, "status": {"loadBalancer": {"ingress": [{"ip": "203.0.113.90"}]}}},
    {"kind": "Pod", "metadata": {"name": "api-7d9f", "namespace": "payments"},
     "spec": {"nodeName": "node-3", "containers": [{"image": "ghcr.io/acme/api:1.2"}]}, "status": {"podIP": "10.244.1.7"}}]}


def test_inventories_normalise():
    aws = {a.name: a for a in inv.parse("aws_config", json.dumps(AWS_CONFIG))}
    web = aws["web-01"]
    assert web.kind == "host" and web.internet_exposed and web.public_ips == ["203.0.113.20"]
    assert "10.0.1.15" in web.ips and web.criticality == "high" and web.owner == "payments"
    assert "ip-10-0-1-15.eu-west-1.compute.internal" in web.hostnames
    assert not aws["db-1"].internet_exposed and aws["db-1"].criticality == "high" and aws["db-1"].kind == "database"
    assert aws["exports"].internet_exposed  # public access block off
    azure = {a.name: a for a in inv.parse("azure_resource_graph", AZURE)}
    assert azure["vm-jump"].public_ips == ["198.51.100.40"] and "jump01" in azure["vm-jump"].hostnames
    assert azure["vm-jump"].criticality == "high"
    gcp = inv.parse("gcp_asset", GCP)[0]
    assert gcp.account == "acme-prod" and gcp.internet_exposed and gcp.ips == ["10.10.0.5", "192.0.2.77"]
    k8s = {a.resource_type: a for a in inv.parse("kubernetes", K8S, cluster="prod-eu")}
    assert k8s["Service"].internet_exposed and k8s["Service"].id == "k8s://prod-eu/service/payments/api"
    assert k8s["Pod"].tags["images"] == "ghcr.io/acme/api:1.2" and not k8s["Pod"].internet_exposed
    hosts = inv.parse("endpoint", [{"hostname": "WS042", "platform": "windows", "address": "10.1.4.42", "uuid": "u-1"},
                                   {"hostname": "WS042", "address": "fe80::1"}])
    assert len(hosts) == 1 and hosts[0].ips == ["10.1.4.42", "fe80::1"] and not hosts[0].internet_exposed
    with pytest.raises(ValueError):
        inv.parse("cmdb", "[]")


PROWLER = [
    {"status_code": "FAIL", "severity": "Critical", "finding_info": {"uid": "prowler-aws-iam_root_mfa-111", "title": "Root account has no MFA"},
     "resources": [{"uid": "arn:aws:iam::111122223333:root", "type": "AwsIamUser"}], "cloud": {"account": {"uid": "111122223333"}},
     "metadata": {"event_code": "iam_root_mfa_enabled"}},
    {"status_code": "PASS", "severity": "Low", "finding_info": {"uid": "x", "title": "fine"}, "resources": []}]
TRIVY = {"ArtifactName": "ghcr.io/acme/api:1.2", "ArtifactType": "container_image", "Results": [{"Target": "app", "Vulnerabilities": [
    {"VulnerabilityID": "CVE-2026-1234", "PkgName": "openssl", "InstalledVersion": "3.0.1", "FixedVersion": "3.0.15",
     "Severity": "CRITICAL", "Title": "remote code execution", "CVSS": {"nvd": {"V3Score": 9.8}}}],
    "Misconfigurations": [{"ID": "DS002", "Title": "Image user should not be root", "Severity": "HIGH", "Status": "FAIL"}]}]}
TENABLE = [{"asset": {"hostname": "WEB-01", "ipv4": "10.0.1.15", "uuid": "t-1"}, "severity": "high", "state": "OPEN",
            "plugin": {"id": 1001, "name": "Apache Log4j RCE", "cve": ["CVE-2021-44228"], "cvss3_base_score": 10.0,
                       "exploit_available": True}, "port": {"port": 443}}]
QUALYS = """Scan Results,,,
"IP","DNS","NetBIOS","QID","Title","Severity","CVE ID","Vuln Status"
"10.0.1.15","web-01","","38173","SSL Certificate - Signature Verification Failed","2","","Active"
"10.0.2.9","db-2","","91234","Windows SMB RCE","5","CVE-2026-9999","Active"
"""
WIZ = [{"id": "w-1", "name": "CVE-2026-1234", "severity": "CRITICAL", "hasExploit": True, "status": "OPEN",
        "vulnerableAsset": {"name": "web-01", "type": "VIRTUAL_MACHINE",
                            "externalId": "arn:aws:ec2:eu-west-1:111122223333:instance/i-0abc"}}]
PRISMA = [{"id": "P-77", "status": "open", "policy": {"name": "S3 bucket is publicly readable", "severity": "high", "policyId": "pol-1"},
           "resource": {"id": "acme-exports", "rrn": "arn:aws:s3:::acme-exports", "accountId": "111122223333"}}]
STEAMPIPE = {"groups": [{"controls": [{"control_id": "aws.cis.1.4", "title": "Ensure no root access keys", "severity": "critical",
                                       "results": [{"status": "alarm", "resource": "arn:aws:iam::111122223333:root",
                                                    "reason": "root has an access key", "dimensions": [{"key": "account_id", "value": "111122223333"}]},
                                                   {"status": "ok", "resource": "arn:aws:iam::222:root"}]}]}]}


def test_findings_normalise():
    p = fnd.parse("prowler", json.dumps(PROWLER))
    assert len(p) == 1 and p[0].severity == "critical" and p[0].kind == "misconfiguration" and p[0].ocsf_class_uid == 2003
    t = fnd.parse("trivy", TRIVY)
    vuln = next(f for f in t if f.kind == "vulnerability")
    assert vuln.cves == ["CVE-2026-1234"] and vuln.cvss == 9.8 and vuln.ocsf_class_uid == 2002
    assert "3.0.15" in vuln.remediation and any(f.kind == "misconfiguration" for f in t)
    ten = fnd.parse("tenable", TENABLE)[0]
    assert ten.hostnames == ["web-01"] and ten.exploit_available and ten.cvss == 10.0
    q = fnd.parse("qualys", QUALYS)
    assert [f.severity for f in q] == ["low", "critical"] and q[1].cves == ["CVE-2026-9999"]
    w = fnd.parse("wiz", WIZ)[0]
    assert w.kind == "vulnerability" and w.resource_ids == ["arn:aws:ec2:eu-west-1:111122223333:instance/i-0abc"]
    pr = fnd.parse("prisma", PRISMA)[0]
    assert pr.resource_ids == ["arn:aws:s3:::acme-exports"] and pr.severity == "high"
    sp = fnd.parse("steampipe", STEAMPIPE)
    assert len(sp) == 1 and sp[0].account == "111122223333" and sp[0].check_id == "aws.cis.1.4"


IAM = {
    "UserDetailList": [
        {"UserName": "ci-deploy", "Arn": "arn:aws:iam::111122223333:user/ci-deploy", "GroupList": [],
         "AccessKeyIds": ["AKIAIOSFODNN7EXAMPLE"],
         "UserPolicyList": [{"PolicyName": "assume-deployer", "PolicyDocument": {"Statement": [
             {"Effect": "Allow", "Action": "sts:AssumeRole", "Resource": "arn:aws:iam::111122223333:role/deployer"}]}}]},
        {"UserName": "analyst", "Arn": "arn:aws:iam::111122223333:user/analyst", "GroupList": ["readers"]},
        {"UserName": "boxed", "Arn": "arn:aws:iam::111122223333:user/boxed", "GroupList": [],
         "AttachedManagedPolicies": [{"PolicyArn": "arn:aws:iam::aws:policy/AdministratorAccess"}],
         "UserPolicyList": [{"PolicyName": "deny-all", "PolicyDocument": {"Statement": [
             {"Effect": "Deny", "Action": "*", "Resource": "*"}]}}]}],
    "GroupDetailList": [{"GroupName": "readers", "AttachedManagedPolicies": [{"PolicyArn": "arn:aws:iam::aws:policy/ReadOnlyS3"}]}],
    "RoleDetailList": [
        {"RoleName": "deployer", "Arn": "arn:aws:iam::111122223333:role/deployer",
         "AssumeRolePolicyDocument": "%7B%22Statement%22%3A%5B%7B%22Effect%22%3A%22Allow%22%2C%22Principal%22%3A%7B%22AWS%22%3A%22arn%3Aaws%3Aiam%3A%3A111122223333%3Auser%2Fci-deploy%22%7D%2C%22Action%22%3A%22sts%3AAssumeRole%22%7D%5D%7D",
         "RolePolicyList": [{"PolicyName": "pass", "PolicyDocument": {"Statement": [
             {"Effect": "Allow", "Action": ["iam:PassRole", "sts:AssumeRole"], "Resource": "*"}]}}]},
        {"RoleName": "break-glass", "Arn": "arn:aws:iam::111122223333:role/break-glass",
         "AssumeRolePolicyDocument": {"Statement": [{"Effect": "Allow", "Principal": {"AWS": "arn:aws:iam::111122223333:role/deployer"},
                                                     "Action": "sts:AssumeRole"}]},
         "AttachedManagedPolicies": [{"PolicyArn": "arn:aws:iam::aws:policy/AdministratorAccess"}]}],
    "Policies": [
        {"Arn": "arn:aws:iam::aws:policy/AdministratorAccess", "PolicyVersionList": [
            {"IsDefaultVersion": True, "Document": {"Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}]}}]},
        {"Arn": "arn:aws:iam::aws:policy/ReadOnlyS3", "PolicyVersionList": [
            {"IsDefaultVersion": True, "Document": {"Statement": [{"Effect": "Allow", "Action": ["s3:Get*", "s3:List*"], "Resource": "*"}]}}]}],
}


def test_attack_paths():
    principals = ap.load(IAM)
    ci = ap.principal_for(principals, "AKIAIOSFODNN7EXAMPLE")
    assert ci == "arn:aws:iam::111122223333:user/ci-deploy"
    paths = {p.capability: p for p in ap.paths_from(principals, ci)}
    # ci-deploy -> deployer (iam:PassRole) -> break-glass (admin)
    assert paths["admin"].via == ["arn:aws:iam::111122223333:role/deployer", "arn:aws:iam::111122223333:role/break-glass"]
    assert paths["iam_write"].via == ["arn:aws:iam::111122223333:role/deployer"] and paths["admin"].severity == "critical"
    analyst = {p.capability for p in ap.paths_from(principals, "arn:aws:iam::111122223333:user/analyst")}
    assert analyst == {"data_read"}
    assert ap.paths_from(principals, "arn:aws:iam::111122223333:user/boxed") == []  # an explicit Deny on everything
    assert ap.principal_for(principals, "arn:aws:sts::111122223333:assumed-role/deployer/session-1") == \
        "arn:aws:iam::111122223333:role/deployer"


def test_exposure_items_and_points():
    asset = inv.parse("aws_config", AWS_CONFIG)[0].to_dict()
    found = [f.to_dict() for f in fnd.parse("tenable", TENABLE)]
    items = exposures("host", "web-01", [asset], found)
    kinds = {i["kind"] for i in items}
    assert kinds == {"internet", "criticality", "vulnerability"}
    total, kept = points(items)
    assert total == 37.0 and [k["kind"] for k in kept] == ["internet", "vulnerability", "criticality"]  # 15 + 12 + 10
    assert points(items * 3)[0] == 50.0  # capped
    identity = exposures("access_key", "AKIAIOSFODNN7EXAMPLE", [], [], ap.load(IAM))
    assert any(i["kind"] == "attack_path" and "admin" in i["label"] for i in identity)


def test_uc10_exposure_changes_the_ranking():
    """UC10: two hosts with the same alert; the one with a critical, exploitable vulnerability that the internet
    reaches ranks first, and the score says why. Exposure alone, without an alert, adds nothing."""
    from entity_risk import rank

    now = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)

    def alert(host, i):
        return {"id": f"a{i}", "rule_id": "windows-encoded-powershell", "title": "Encoded PowerShell", "severity": "medium",
                "ts": (now - timedelta(hours=1)).isoformat(), "mitre_techniques": ["T1059.001"],
                "entities": {"hostname": [host]}}

    alerts = [alert("web-01", 1), alert("web-02", 2)]
    without = rank(alerts, now)
    a, b = [r for r in without if r.entity_type == "host"][:2]
    assert a.score == b.score  # same alert, same risk
    asset = inv.parse("aws_config", AWS_CONFIG)[0].to_dict()
    found = [f.to_dict() for f in fnd.parse("tenable", TENABLE)]
    exp = {("host", "web-02"): exposures("host", "web-02", [asset], found),
           ("host", "quiet-host"): exposures("host", "quiet-host", [asset], found)}
    with_exposure = [r for r in rank(alerts, now, exposures=exp) if r.entity_type == "host"]
    assert with_exposure[0].value == "web-02" and with_exposure[0].score > with_exposure[1].score
    assert any(f.kind == "exposure" and "Log4j" in f.label for f in with_exposure[0].factors)
    assert all(r.value != "quiet-host" for r in with_exposure)  # exposure without an alert isn't risk


def _iam(**extra):
    import copy

    d = copy.deepcopy(IAM)
    d.update(extra)
    return d


def test_permission_boundaries_and_scps_limit_what_aws_identities_reach():
    readonly = {"Arn": "arn:aws:iam::111122223333:policy/boundary-s3", "PolicyVersionList": [
        {"IsDefaultVersion": True, "Document": {"Statement": [{"Effect": "Allow", "Action": "s3:*", "Resource": "*"}]}}]}
    d = _iam()
    d["Policies"].append(readonly)
    # break-glass is admin, but its boundary only allows S3
    d["RoleDetailList"][1]["PermissionsBoundary"] = {"PermissionsBoundaryArn": readonly["Arn"]}
    caps = {p.capability for p in ap.paths_from(ap.load(d), "arn:aws:iam::111122223333:user/ci-deploy")}
    assert "admin" not in caps and "iam_write" in caps  # deployer still has iam:PassRole
    # an SCP at the account's OU denying iam:* takes iam_write away from everyone
    deny_iam = {"Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"},
                              {"Effect": "Deny", "Action": "iam:*", "Resource": "*"}]}
    full = {"Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}]}
    caps = {p.capability for p in ap.paths_from(ap.load(_iam(ServiceControlPolicies=[[full], [deny_iam]])),
                                                "arn:aws:iam::111122223333:user/ci-deploy")}
    assert "iam_write" not in caps and "admin" not in caps  # admin needs iam:CreateUser too
    # a level whose SCPs allow only some services allows nothing else
    caps = {p.capability for p in ap.paths_from(ap.load(_iam(ServiceControlPolicies=[[full], [
        {"Statement": [{"Effect": "Allow", "Action": ["s3:*", "sts:*"], "Resource": "*"}]}]])),
        "arn:aws:iam::111122223333:user/analyst")}
    assert caps == {"data_read"}


def test_conditions_mark_paths_conditional_and_lower_them():
    d = _iam()
    # the break-glass trust requires MFA: the path is followed, marked conditional, one level lower
    d["RoleDetailList"][1]["AssumeRolePolicyDocument"]["Statement"][0]["Condition"] = {
        "Bool": {"aws:MultiFactorAuthPresent": "true"}}
    paths = {p.capability: p for p in ap.paths_from(ap.load(d), "arn:aws:iam::111122223333:user/ci-deploy")}
    assert paths["admin"].conditional and paths["admin"].severity == "high"
    assert not paths["iam_write"].conditional and paths["iam_write"].severity == "critical"
    # a Deny with a condition doesn't block (it might not apply); one without does
    d = _iam()
    d["UserDetailList"][2]["UserPolicyList"][0]["PolicyDocument"]["Statement"][0]["Condition"] = {
        "IpAddress": {"aws:SourceIp": "203.0.113.0/24"}}
    assert ap.paths_from(ap.load(d), "arn:aws:iam::111122223333:user/boxed")[0].capability == "admin"
    label = [e["label"] for e in exposures("user", "ci-deploy", [], [], ap.load(_iam_with_mfa_trust()))
             if e["kind"] == "attack_path"]
    assert any("admin" in x and "(conditional)" in x for x in label)


def _iam_with_mfa_trust():
    d = _iam()
    d["RoleDetailList"][1]["AssumeRolePolicyDocument"]["Statement"][0]["Condition"] = {"Bool": {"x": "y"}}
    return d


AZURE_IAM = {
    "roleDefinitions": [
        {"id": "/providers/Microsoft.Authorization/roleDefinitions/8e3af657-a8ff-443c-a75c-2fe8c4bcb635", "roleName": "Owner",
         "permissions": [{"actions": ["*"], "notActions": [], "dataActions": [], "notDataActions": []}]},
        {"id": "/providers/Microsoft.Authorization/roleDefinitions/b24988ac-6180-42a0-ab88-20f7382dd24c", "roleName": "Contributor",
         "permissions": [{"actions": ["*"], "notActions": ["Microsoft.Authorization/*/Delete", "Microsoft.Authorization/*/Write",
                                                          "Microsoft.Authorization/elevateAccess/Action"],
                          "dataActions": [], "notDataActions": []}]},
        {"id": "/providers/Microsoft.Authorization/roleDefinitions/9980e02c-c2be-4d73-94e8-173b1dc7cf3c",
         "roleName": "Virtual Machine Contributor",
         "permissions": [{"actions": ["Microsoft.Compute/virtualMachines/*"], "notActions": [], "dataActions": [],
                          "notDataActions": []}]},
        {"id": "/providers/Microsoft.Authorization/roleDefinitions/4633458b-17de-408a-b874-0445c86b69e6",
         "roleName": "Key Vault Secrets User",
         "permissions": [{"actions": [], "notActions": [],
                          "dataActions": ["Microsoft.KeyVault/vaults/secrets/getSecret/action"], "notDataActions": []}]}],
    "roleAssignments": [
        {"principalId": "u-dana", "principalName": "dana@acme.example", "principalType": "User",
         "roleDefinitionName": "Virtual Machine Contributor",
         "roleDefinitionId": "/subscriptions/s1/providers/Microsoft.Authorization/roleDefinitions/9980e02c-c2be-4d73-94e8-173b1dc7cf3c",
         "scope": "/subscriptions/s1/resourceGroups/build"},
        {"principalId": "mi-build", "principalName": "build-vm-identity", "principalType": "ServicePrincipal",
         "roleDefinitionName": "Owner",
         "roleDefinitionId": "/subscriptions/s1/providers/Microsoft.Authorization/roleDefinitions/8e3af657-a8ff-443c-a75c-2fe8c4bcb635",
         "scope": "/subscriptions/s1"},
        {"principalId": "g-devs", "principalName": "developers", "principalType": "Group", "roleDefinitionName": "Contributor",
         "roleDefinitionId": "/subscriptions/s1/providers/Microsoft.Authorization/roleDefinitions/b24988ac-6180-42a0-ab88-20f7382dd24c",
         "scope": "/subscriptions/s1/resourceGroups/app"},
        {"principalId": "g-devs", "principalName": "developers", "principalType": "Group",
         "roleDefinitionName": "Key Vault Secrets User",
         "roleDefinitionId": "/subscriptions/s1/providers/Microsoft.Authorization/roleDefinitions/4633458b-17de-408a-b874-0445c86b69e6",
         "scope": "/subscriptions/s1/resourceGroups/app/providers/Microsoft.KeyVault/vaults/app-kv",
         "condition": "@Resource[Microsoft.KeyVault/vaults/secrets:name] StringStartsWith 'app-'"}],
    "groupMembers": {"g-devs": ["u-eli"]},
    "managedIdentities": [{"principalId": "mi-build", "name": "build-vm-identity",
                           "resourceId": "/subscriptions/s1/resourceGroups/build/providers/Microsoft.Compute/virtualMachines/build-01"}],
}


def test_azure_paths_through_a_vm_managed_identity_and_groups():
    from exposure import attack_paths_azure as az

    principals = az.load(AZURE_IAM)
    dana = ap.principal_for(principals, "DANA@acme.example")
    assert dana == "u-dana"
    paths = {p.capability: p for p in ap.paths_from(principals, dana)}
    # Virtual Machine Contributor on the build group: run a command on build-01, act as its identity (Owner)
    assert paths["admin"].via == ["mi-build"] and paths["admin"].provider == "azure"
    assert paths["compute_control"].via == []
    eli = {p.capability: p for p in ap.paths_from(principals, "u-eli")}
    # Contributor (through the group) is not admin: it can't write role assignments
    assert "admin" not in eli and "iam_write" not in eli and "compute_control" in eli
    assert eli["secrets_read"].conditional and eli["secrets_read"].severity == "medium"  # an ABAC condition


GCP_IAM = {
    "policies": [
        {"resource": "//cloudresourcemanager.googleapis.com/projects/482911", "project": "projects/482911",
         "policy": {"bindings": [
             {"role": "roles/editor", "members": ["user:fay@acme.example"]},
             {"role": "roles/viewer", "members": ["user:gus@acme.example"]},
             {"role": "roles/iam.serviceAccountTokenCreator", "members": ["user:hal@acme.example"],
              "condition": {"title": "office hours", "expression": "request.time.getHours('UTC') < 18"}}]}},
        {"resource": "//cloudresourcemanager.googleapis.com/projects/482911", "project": "projects/482911",
         "policy": {"bindings": [{"role": "roles/owner",
                                  "members": ["serviceAccount:deployer@acme-prod.iam.gserviceaccount.com"]}]}},
        {"resource": "//iam.googleapis.com/projects/acme-prod/serviceAccounts/deployer@acme-prod.iam.gserviceaccount.com",
         "project": "projects/482911",
         "policy": {"bindings": [{"role": "roles/iam.serviceAccountUser", "members": ["user:ivy@acme.example"]}]}},
        {"resource": "//storage.googleapis.com/acme-exports", "project": "projects/482911",
         "policy": {"bindings": [{"role": "projects/acme-prod/roles/exportReader", "members": ["user:gus@acme.example"]}]}}],
    "roles": [{"name": "projects/acme-prod/roles/exportReader", "includedPermissions": ["storage.objects.get"]}],
}


def test_gcp_paths_through_service_account_impersonation():
    from exposure import attack_paths_gcp as gcp

    principals = gcp.load(GCP_IAM)
    sa = "serviceAccount:deployer@acme-prod.iam.gserviceaccount.com"
    # Editor can't set IAM policy, but can act as the project's service accounts: owner via deployer
    fay = {p.capability: p for p in ap.paths_from(principals, ap.principal_for(principals, "fay@acme.example"))}
    assert fay["admin"].via == [sa] and fay["compute_control"].via == []
    ivy = {p.capability: p for p in ap.paths_from(principals, "user:ivy@acme.example")}  # actAs on that SA only
    assert ivy["admin"].via == [sa]
    hal = {p.capability: p for p in ap.paths_from(principals, "user:hal@acme.example")}
    assert hal["admin"].conditional and hal["admin"].severity == "high"
    gus = {p.capability for p in ap.paths_from(principals, "user:gus@acme.example")}
    assert gus == {"data_read"}  # viewer reads metadata only; the custom role reads the bucket
