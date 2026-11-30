"""
Cloud response actions (enterprise plan Phase 4, docs/response.md#cloud).

| Provider | Operation | Undo |
|---|---|---|
| AWS | disable_access_key (an IAM access key id) | enable_access_key |
| AWS | quarantine_instance (move every interface of an EC2 instance into your quarantine security group) | restore_instance (the groups it had) |
| AWS | snapshot_instance (EBS snapshots of its volumes, tagged with the reason: evidence) | irreversible, harmless |
| AWS | start_logging (a trail someone stopped) | irreversible (reverts StopLogging) |
| AWS | block_public_access (all four S3 public access block settings) | restore_public_access (what was set before) |
| Azure | isolate_vm (put each NIC of a VM behind your quarantine NSG) | restore_vm |
| Google Cloud | isolate_instance (replace an instance's network tags with your quarantine tag) | restore_instance |
| Google Cloud | disable_service_account_key | enable_service_account_key |

The quarantine group, NSG or tag (and its deny-all rules) are yours, created
once; Logforge only moves resources into it and back. Isolation saves what it
replaced, so undo puts back exactly that. A dry run reads the resource; on
AWS it also asks EC2 itself (DryRun=True) whether the change is permitted.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List
from urllib.parse import quote

from .response import OpResult, Operation, Provider, ResponseError, call, client_credentials, register


# -- AWS (boto3; an access key, optionally assuming a role) --------------------------------------

def aws_client(config: Dict[str, Any], secrets: Dict[str, str], service: str):
    """A boto3 client (tests replace this)."""
    import boto3
    from botocore.config import Config

    session = boto3.session.Session(aws_access_key_id=config["access_key_id"],
                                    aws_secret_access_key=secrets["secret_access_key"],
                                    aws_session_token=secrets.get("session_token") or None,
                                    region_name=config.get("region") or "us-east-1")
    if config.get("role_arn"):
        creds = session.client("sts").assume_role(RoleArn=config["role_arn"],
                                                  RoleSessionName="logforge-response")["Credentials"]
        session = boto3.session.Session(aws_access_key_id=creds["AccessKeyId"],
                                        aws_secret_access_key=creds["SecretAccessKey"],
                                        aws_session_token=creds["SessionToken"],
                                        region_name=config.get("region") or "us-east-1")
    return session.client(service, config=Config(retries={"max_attempts": 3}, connect_timeout=10, read_timeout=30))


def _aws(fn):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            return await asyncio.to_thread(fn, config, secrets, target, params, dry_run, undo_state)
        except ResponseError as e:
            return OpResult(False, error=str(e))
        except Exception as e:  # botocore ClientError and friends: the provider's message
            return OpResult(False, error=f"{type(e).__name__}: {e}")
    return run


def _dry_run_permitted(fn, **kwargs) -> bool:
    """EC2's own dry run: DryRunOperation means it would have succeeded."""
    from botocore.exceptions import ClientError

    try:
        fn(DryRun=True, **kwargs)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "DryRunOperation":
            return True
        raise
    return True


def _access_key_status(status: str):
    def fn(config, secrets, target, params, dry_run, undo_state):
        iam = aws_client(config, secrets, "iam")
        user = params.get("user_name") or undo_state.get("user_name") or \
            iam.get_access_key_last_used(AccessKeyId=target)["UserName"]
        out = {"user_name": user, "access_key_id": target}
        if dry_run:
            return OpResult(True, {**out, "would": f"set {status}"})
        iam.update_access_key(UserName=user, AccessKeyId=target, Status=status)
        return OpResult(True, out, undo_state={"user_name": user})
    return fn


def _instance(ec2, instance_id: str) -> Dict[str, Any]:
    reservations = ec2.describe_instances(InstanceIds=[instance_id])["Reservations"]
    if not reservations or not reservations[0]["Instances"]:
        raise ResponseError(f"no instance {instance_id}")
    return reservations[0]["Instances"][0]


def _quarantine(config, secrets, target, params, dry_run, undo_state):
    quarantine = config.get("quarantine_security_group_id")
    if not quarantine:
        raise ResponseError("set quarantine_security_group_id (a security group with no rules) on the integration")
    ec2 = aws_client(config, secrets, "ec2")
    instance = _instance(ec2, target)
    previous = {eni["NetworkInterfaceId"]: [g["GroupId"] for g in eni.get("Groups", [])]
                for eni in instance.get("NetworkInterfaces", [])}
    if not previous:
        raise ResponseError(f"{target} has no network interfaces")
    if dry_run:
        for eni in previous:
            _dry_run_permitted(ec2.modify_network_interface_attribute, NetworkInterfaceId=eni, Groups=[quarantine])
        return OpResult(True, {"interfaces": previous, "would": f"move into {quarantine}", "permitted": True})
    for eni in previous:
        ec2.modify_network_interface_attribute(NetworkInterfaceId=eni, Groups=[quarantine])
    return OpResult(True, {"interfaces": list(previous), "quarantine_group": quarantine},
                    undo_state={"groups": previous})


def _restore(config, secrets, target, params, dry_run, undo_state):
    groups = undo_state.get("groups") or {}
    if not groups:
        raise ResponseError("nothing to restore: the quarantine recorded no previous groups")
    ec2 = aws_client(config, secrets, "ec2")
    if dry_run:
        return OpResult(True, {"would_restore": groups})
    for eni, ids in groups.items():
        ec2.modify_network_interface_attribute(NetworkInterfaceId=eni, Groups=ids)
    return OpResult(True, {"restored": groups}, undo_state={"groups": groups})


def _snapshot(config, secrets, target, params, dry_run, undo_state):
    ec2 = aws_client(config, secrets, "ec2")
    instance = _instance(ec2, target)
    volumes = [m["Ebs"]["VolumeId"] for m in instance.get("BlockDeviceMappings", []) if m.get("Ebs")]
    if dry_run:
        for v in volumes:
            _dry_run_permitted(ec2.create_snapshot, VolumeId=v)
        return OpResult(True, {"volumes": volumes, "would": "snapshot", "permitted": True})
    reason = str(params.get("reason") or "Logforge response")[:250]
    snapshots = [ec2.create_snapshot(VolumeId=v, Description=f"Logforge evidence: {reason}",
                                     TagSpecifications=[{"ResourceType": "snapshot", "Tags": [
                                         {"Key": "logforge:evidence", "Value": target}]}])["SnapshotId"]
                 for v in volumes]
    return OpResult(True, {"snapshots": snapshots, "volumes": volumes})


def _start_logging(config, secrets, target, params, dry_run, undo_state):
    cloudtrail = aws_client(config, secrets, "cloudtrail")
    status = cloudtrail.get_trail_status(Name=target)
    if dry_run:
        return OpResult(True, {"trail": target, "logging_now": status.get("IsLogging"), "would": "start logging"})
    cloudtrail.start_logging(Name=target)
    return OpResult(True, {"trail": target, "logging_before": status.get("IsLogging")})


BLOCK_ALL = {"BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True}


def _public_access(block: bool):
    def fn(config, secrets, target, params, dry_run, undo_state):
        from botocore.exceptions import ClientError

        s3 = aws_client(config, secrets, "s3")
        try:
            before = s3.get_public_access_block(Bucket=target)["PublicAccessBlockConfiguration"]
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "NoSuchPublicAccessBlockConfiguration":
                raise
            before = None
        if dry_run:
            return OpResult(True, {"bucket": target, "block_now": before, "would": "block" if block else "restore"})
        if block:
            s3.put_public_access_block(Bucket=target, PublicAccessBlockConfiguration=BLOCK_ALL)
            return OpResult(True, {"bucket": target, "block_before": before}, undo_state={"previous": before})
        previous = undo_state.get("previous")
        if previous:
            s3.put_public_access_block(Bucket=target, PublicAccessBlockConfiguration=previous)
        else:
            s3.delete_public_access_block(Bucket=target)
        return OpResult(True, {"bucket": target, "restored": previous})
    return fn


register(Provider("aws", "AWS", ("access_key_id", "region"), ("secret_access_key",), {o.name: o for o in [
    Operation("disable_access_key", "access_key", "Deactivate an IAM access key", _aws(_access_key_status("Inactive")),
              undo="enable_access_key", note="Requests signed with the key fail until it is reactivated."),
    Operation("enable_access_key", "access_key", "Reactivate an IAM access key", _aws(_access_key_status("Active")),
              undo="disable_access_key"),
    Operation("quarantine_instance", "instance", "Quarantine an EC2 instance", _aws(_quarantine),
              undo="restore_instance", note="Every interface moves into your quarantine security group; "
                                            "existing connections may survive until they time out."),
    Operation("restore_instance", "instance", "Restore an instance's security groups", _aws(_restore),
              undo="quarantine_instance"),
    Operation("start_logging", "trail", "Restart a CloudTrail trail's logging", _aws(_start_logging),
              note="Reverts StopLogging; the gap stays a gap."),
    Operation("block_public_access", "bucket", "Block all public access to an S3 bucket",
              _aws(_public_access(True)), undo="restore_public_access",
              note="Turns on all four public access block settings; undo puts back what was set before."),
    Operation("restore_public_access", "bucket", "Restore a bucket's previous public access block",
              _aws(_public_access(False))),
    Operation("snapshot_instance", "instance", "Snapshot an instance's volumes (evidence)", _aws(_snapshot),
              note="Creates EBS snapshots (they cost storage until deleted); nothing on the instance changes."),
]}))


# -- Azure (Resource Manager, an app registration with Network Contributor) ----------------------

ARM = "https://management.azure.com"
NIC_API = "2023-09-01"
VM_API = "2024-03-01"


async def _arm_headers(http, config, secrets) -> Dict[str, str]:
    token = await client_credentials(http, f"https://login.microsoftonline.com/{config['tenant_id']}/oauth2/v2.0/token",
                                     config["client_id"], secrets["client_secret"],
                                     scope="https://management.azure.com/.default")
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _arm_id(value: str) -> str:
    if not value.startswith("/subscriptions/"):
        raise ResponseError("the target is the VM's resource id (/subscriptions/.../virtualMachines/<name>)")
    return value


async def _nics(http, headers, vm_id: str) -> List[Dict[str, Any]]:
    vm = (await call(http, "GET", f"{ARM}{quote(vm_id)}?api-version={VM_API}", headers=headers)).json()
    nics = []
    for ref in (vm.get("properties", {}).get("networkProfile", {}).get("networkInterfaces") or []):
        nics.append((await call(http, "GET", f"{ARM}{quote(ref['id'])}?api-version={NIC_API}", headers=headers)).json())
    if not nics:
        raise ResponseError("the VM has no network interfaces")
    return nics


async def _set_nsg(http, headers, nic: Dict[str, Any], nsg_id: str | None) -> None:
    body = {"location": nic["location"], "properties": dict(nic["properties"])}
    body["properties"]["networkSecurityGroup"] = {"id": nsg_id} if nsg_id else None
    await call(http, "PUT", f"{ARM}{quote(nic['id'])}?api-version={NIC_API}", headers=headers, json=body)


async def _azure_isolate(config, secrets, target, params, http, dry_run, undo_state):
    try:
        nsg = config.get("quarantine_nsg_id")
        if not nsg:
            raise ResponseError("set quarantine_nsg_id (an NSG that denies all traffic) on the integration")
        headers = await _arm_headers(http, config, secrets)
        nics = await _nics(http, headers, _arm_id(target))
        previous = {n["id"]: ((n["properties"].get("networkSecurityGroup") or {}).get("id")) for n in nics}
        if dry_run:
            return OpResult(True, {"interfaces": previous, "would": f"attach {nsg}"})
        for nic in nics:
            await _set_nsg(http, headers, nic, nsg)
        return OpResult(True, {"interfaces": list(previous), "quarantine_nsg": nsg}, undo_state={"nsgs": previous})
    except ResponseError as e:
        return OpResult(False, error=str(e))


async def _azure_restore(config, secrets, target, params, http, dry_run, undo_state):
    try:
        previous = undo_state.get("nsgs")
        if not previous:
            raise ResponseError("nothing to restore: the isolation recorded no previous NSGs")
        headers = await _arm_headers(http, config, secrets)
        nics = {n["id"]: n for n in await _nics(http, headers, _arm_id(target))}
        if dry_run:
            return OpResult(True, {"would_restore": previous})
        for nic_id, nsg in previous.items():
            if nic_id in nics:
                await _set_nsg(http, headers, nics[nic_id], nsg)
        return OpResult(True, {"restored": previous}, undo_state={"nsgs": previous})
    except ResponseError as e:
        return OpResult(False, error=str(e))


register(Provider("azure", "Microsoft Azure", ("tenant_id", "client_id"), ("client_secret",), {o.name: o for o in [
    Operation("isolate_vm", "instance", "Isolate a VM behind the quarantine NSG", _azure_isolate, undo="restore_vm",
              note="Each NIC gets your quarantine NSG instead of its own."),
    Operation("restore_vm", "instance", "Restore a VM's NSGs", _azure_restore, undo="isolate_vm"),
]}))


# -- Google Cloud (Compute and IAM APIs, a service account) ---------------------------------------

COMPUTE = "https://compute.googleapis.com/compute/v1"
IAM = "https://iam.googleapis.com/v1"
GCP_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


async def _gcp_headers(http, config, secrets) -> Dict[str, str]:
    from connectors.base import Context
    from connectors.gcp import google_token

    ctx = Context(config=config, secrets=secrets, http=http)
    return {"Authorization": f"Bearer {await google_token(ctx, secrets['service_account_json'], GCP_SCOPE)}"}


def _gcp_instance_url(target: str) -> str:
    parts = target.strip("/").split("/")
    if len(parts) != 6 or parts[0] != "projects" or parts[2] != "zones" or parts[4] != "instances":
        raise ResponseError("the target is projects/<project>/zones/<zone>/instances/<name>")
    return f"{COMPUTE}/{target.strip('/')}"


def _gcp_tags(new_tags):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            headers = await _gcp_headers(http, config, secrets)
            url = _gcp_instance_url(target)
            instance = (await call(http, "GET", url, headers=headers)).json()
            tags = instance.get("tags") or {}
            wanted = new_tags(config, undo_state)
            if dry_run:
                return OpResult(True, {"tags_before": tags.get("items") or [], "would_set": wanted})
            await call(http, "POST", f"{url}/setTags", headers=headers,
                       json={"items": wanted, "fingerprint": tags.get("fingerprint", "")})
            return OpResult(True, {"tags_before": tags.get("items") or [], "tags": wanted},
                            undo_state={"tags": tags.get("items") or []})
        except Exception as e:
            return OpResult(False, error=str(e))
    return run


def _quarantine_tags(config, undo_state):
    if not config.get("quarantine_tag"):
        raise ResponseError("set quarantine_tag (the network tag your deny-all firewall rules target)")
    return [config["quarantine_tag"]]


def _previous_tags(config, undo_state):
    if "tags" not in undo_state:
        raise ResponseError("nothing to restore: the isolation recorded no previous tags")
    return list(undo_state["tags"])


def _gcp_key(verb: str):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            if not target.startswith("projects/") or "/serviceAccounts/" not in target or "/keys/" not in target:
                raise ResponseError("the target is projects/<p>/serviceAccounts/<email>/keys/<key id>")
            headers = await _gcp_headers(http, config, secrets)
            key = (await call(http, "GET", f"{IAM}/{target}", headers=headers)).json()
            out = {"disabled_before": bool(key.get("disabled"))}
            if dry_run:
                return OpResult(True, {**out, "would": verb})
            await call(http, "POST", f"{IAM}/{target}:{verb}", headers=headers, json={})
            return OpResult(True, out)
        except Exception as e:
            return OpResult(False, error=str(e))
    return run


register(Provider("gcp", "Google Cloud", (), ("service_account_json",), {o.name: o for o in [
    Operation("isolate_instance", "instance", "Isolate an instance with the quarantine tag",
              _gcp_tags(_quarantine_tags), undo="restore_instance",
              note="Its network tags are replaced by your quarantine tag, so only your deny-all rules apply."),
    Operation("restore_instance", "instance", "Restore an instance's network tags", _gcp_tags(_previous_tags),
              undo="isolate_instance"),
    Operation("disable_service_account_key", "access_key", "Disable a service account key", _gcp_key("disable"),
              undo="enable_service_account_key"),
    Operation("enable_service_account_key", "access_key", "Enable a service account key", _gcp_key("enable"),
              undo="disable_service_account_key"),
]}))
