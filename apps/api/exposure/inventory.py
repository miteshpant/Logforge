"""
Asset inventory (enterprise plan Phase 9, docs/exposure.md#assets).

Cloud, cluster and endpoint inventories, normalised into one asset shape that the entity model
can join on: an alert names a host, an address or a cloud resource, and the asset says what it is,
whose it is, how critical, and whether the internet reaches it.

| Source | What it reads |
|---|---|
| aws_config | AWS Config configuration items (`select-resource-config`, a snapshot or the advanced query API) |
| azure_resource_graph | Azure Resource Graph query results (`az graph query -q "Resources"`) |
| gcp_asset | GCP Cloud Asset Inventory export (`gcloud asset export --content-type=resource`, JSON lines) |
| kubernetes | `kubectl get nodes,pods,services,ingresses -A -o json` |
| endpoint | host inventories: osquery `system_info` + `interface_addresses` rows, or Velociraptor clients |

Internet exposure is what the inventory itself shows: a public address on an instance, VM or
interface, a LoadBalancer service or an ingress, a public IP resource attached to something.
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, Iterable, List

KINDS = ("host", "container", "service", "database", "storage", "identity", "network", "function", "cluster", "other")
CRITICAL_TAGS = ("criticality", "Criticality", "tier", "data-classification")


@dataclass
class Asset:
    id: str  # the provider's id (an ARN, an Azure resource id, a GCP full name, kind/namespace/name, a host id)
    kind: str
    name: str
    provider: str  # aws | azure | gcp | kubernetes | endpoint
    account: str = ""
    region: str = ""
    resource_type: str = ""
    hostnames: List[str] = field(default_factory=list)
    ips: List[str] = field(default_factory=list)
    tags: Dict[str, str] = field(default_factory=dict)
    internet_exposed: bool = False
    public_ips: List[str] = field(default_factory=list)
    criticality: str = ""  # from tags: high | medium | low, or "" when unknown
    owner: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _ip(ip: str) -> bool:
    try:
        ipaddress.ip_address(str(ip).strip())
        return True
    except ValueError:
        return False


def _public(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return False
    return a.is_global


def _crit(tags: Dict[str, str]) -> str:
    for k in CRITICAL_TAGS:
        v = str(tags.get(k) or "").lower()
        if v in ("critical", "high", "tier0", "tier-0", "0", "restricted", "confidential"):
            return "high"
        if v in ("medium", "tier1", "tier-1", "1", "internal"):
            return "medium"
        if v in ("low", "tier2", "tier-2", "2", "public"):
            return "low"
    env = str(tags.get("env") or tags.get("environment") or tags.get("Environment") or "").lower()
    return "high" if env in ("prod", "production") else ""


def _owner(tags: Dict[str, str]) -> str:
    return str(tags.get("owner") or tags.get("Owner") or tags.get("team") or tags.get("Team") or "")


def _finish(a: Asset) -> Asset:
    a.ips = sorted({ip for ip in a.ips if ip})
    # an address the provider reports as public counts as such; other addresses only when globally routable
    a.public_ips = sorted({ip for ip in a.public_ips if _ip(ip)} | {ip for ip in a.ips if _public(ip)})
    a.ips = sorted(set(a.ips) | set(a.public_ips))
    a.hostnames = sorted({h.lower() for h in a.hostnames if h})
    a.internet_exposed = a.internet_exposed or bool(a.public_ips)
    a.criticality = a.criticality or _crit(a.tags)
    a.owner = a.owner or _owner(a.tags)
    return a


# -- AWS Config ----------------------------------------------------------------------------------

AWS_KIND = {"AWS::EC2::Instance": "host", "AWS::RDS::DBInstance": "database", "AWS::S3::Bucket": "storage",
            "AWS::IAM::Role": "identity", "AWS::IAM::User": "identity", "AWS::Lambda::Function": "function",
            "AWS::EKS::Cluster": "cluster", "AWS::ElasticLoadBalancingV2::LoadBalancer": "network",
            "AWS::EC2::SecurityGroup": "network", "AWS::DynamoDB::Table": "database", "AWS::ECS::Service": "service"}


def aws_config(items: Iterable[Dict[str, Any]]) -> List[Asset]:
    out = []
    for item in items:
        cfg = item.get("configuration") or {}
        if isinstance(cfg, str):
            try:
                cfg = json.loads(cfg)
            except ValueError:
                cfg = {}
        rtype = str(item.get("resourceType") or "")
        tags = item.get("tags") or {}
        if isinstance(tags, list):
            tags = {t.get("key") or t.get("Key"): t.get("value") or t.get("Value") for t in tags}
        a = Asset(id=str(item.get("arn") or item.get("ARN") or item.get("resourceId")), kind=AWS_KIND.get(rtype, "other"),
                  name=str(item.get("resourceName") or tags.get("Name") or item.get("resourceId") or ""), provider="aws",
                  account=str(item.get("accountId") or ""), region=str(item.get("awsRegion") or ""), resource_type=rtype,
                  tags={str(k): str(v) for k, v in tags.items() if k})
        if rtype == "AWS::EC2::Instance":
            a.ips += [cfg.get("privateIpAddress") or ""]
            a.public_ips += [cfg.get("publicIpAddress") or ""]
            a.hostnames += [cfg.get("privateDnsName") or "", cfg.get("publicDnsName") or "", a.name]
        elif rtype == "AWS::RDS::DBInstance":
            a.internet_exposed = bool(cfg.get("publiclyAccessible"))
            a.hostnames += [(cfg.get("endpoint") or {}).get("address") or ""]
        elif rtype == "AWS::S3::Bucket":
            pab = (item.get("supplementaryConfiguration") or {}).get("PublicAccessBlockConfiguration") or {}
            a.internet_exposed = bool(pab) and not all(pab.get(k) for k in ("blockPublicAcls", "blockPublicPolicy",
                                                                            "ignorePublicAcls", "restrictPublicBuckets"))
        elif rtype == "AWS::ElasticLoadBalancingV2::LoadBalancer":
            a.internet_exposed = cfg.get("scheme") == "internet-facing"
            a.hostnames += [cfg.get("dNSName") or ""]
        out.append(_finish(a))
    return out


# -- Azure Resource Graph ----------------------------------------------------------------------------

AZURE_KIND = {"microsoft.compute/virtualmachines": "host", "microsoft.sql/servers": "database",
              "microsoft.storage/storageaccounts": "storage", "microsoft.web/sites": "service",
              "microsoft.containerservice/managedclusters": "cluster", "microsoft.network/publicipaddresses": "network",
              "microsoft.keyvault/vaults": "storage", "microsoft.network/networkinterfaces": "network"}


def azure_resource_graph(rows: Iterable[Dict[str, Any]]) -> List[Asset]:
    rows = list(rows)
    # public IPs attached to a NIC or VM: ipConfiguration.id names the NIC; the NIC names its VM
    public_by_nic: Dict[str, str] = {}
    nic_vm: Dict[str, str] = {}
    for r in rows:
        rtype, props = str(r.get("type") or "").lower(), r.get("properties") or {}
        if rtype == "microsoft.network/publicipaddresses" and props.get("ipAddress"):
            nic = str((props.get("ipConfiguration") or {}).get("id") or "").lower().split("/ipconfigurations/")[0]
            if nic:
                public_by_nic[nic] = props["ipAddress"]
        if rtype == "microsoft.network/networkinterfaces":
            vm = str((props.get("virtualMachine") or {}).get("id") or "").lower()
            if vm:
                nic_vm[str(r.get("id") or "").lower()] = vm
    vm_public = {vm: public_by_nic[nic] for nic, vm in nic_vm.items() if nic in public_by_nic}
    out = []
    for r in rows:
        rtype, props = str(r.get("type") or "").lower(), r.get("properties") or {}
        rid = str(r.get("id") or "")
        a = Asset(id=rid, kind=AZURE_KIND.get(rtype, "other"), name=str(r.get("name") or ""), provider="azure",
                  account=str(r.get("subscriptionId") or ""), region=str(r.get("location") or ""), resource_type=rtype,
                  tags={str(k): str(v) for k, v in (r.get("tags") or {}).items()})
        if rtype == "microsoft.compute/virtualmachines":
            a.hostnames += [str((props.get("osProfile") or {}).get("computerName") or ""), a.name]
            a.public_ips += [vm_public.get(rid.lower(), "")]
        elif rtype == "microsoft.network/publicipaddresses":
            a.public_ips += [str(props.get("ipAddress") or "")]
        elif rtype == "microsoft.storage/storageaccounts":
            a.internet_exposed = bool(props.get("allowBlobPublicAccess")) and \
                str((props.get("networkAcls") or {}).get("defaultAction") or "Allow") == "Allow"
        elif rtype == "microsoft.sql/servers":
            a.internet_exposed = str(props.get("publicNetworkAccess") or "") == "Enabled"
            a.hostnames += [str(props.get("fullyQualifiedDomainName") or "")]
        out.append(_finish(a))
    return out


# -- GCP Cloud Asset Inventory -----------------------------------------------------------------------

GCP_KIND = {"compute.googleapis.com/Instance": "host", "sqladmin.googleapis.com/Instance": "database",
            "storage.googleapis.com/Bucket": "storage", "container.googleapis.com/Cluster": "cluster",
            "iam.googleapis.com/ServiceAccount": "identity", "cloudfunctions.googleapis.com/CloudFunction": "function",
            "run.googleapis.com/Service": "service"}


def gcp_asset(items: Iterable[Dict[str, Any]]) -> List[Asset]:
    out = []
    for item in items:
        data = (item.get("resource") or {}).get("data") or {}
        atype = str(item.get("assetType") or item.get("asset_type") or "")
        name = str(item.get("name") or "")
        project = (re.search(r"/projects/([^/]+)/", name) or [None, ""])[1]
        labels = data.get("labels") or {}
        a = Asset(id=name, kind=GCP_KIND.get(atype, "other"), name=str(data.get("name") or name.rsplit("/", 1)[-1]),
                  provider="gcp", account=project, region=str((item.get("resource") or {}).get("location") or ""),
                  resource_type=atype, tags={str(k): str(v) for k, v in labels.items()})
        if atype == "compute.googleapis.com/Instance":
            for nic in data.get("networkInterfaces") or []:
                a.ips.append(str(nic.get("networkIP") or ""))
                for ac in nic.get("accessConfigs") or []:
                    a.public_ips.append(str(ac.get("natIP") or ""))
            a.hostnames.append(a.name)
        elif atype == "sqladmin.googleapis.com/Instance":
            for ip in data.get("ipAddresses") or []:
                (a.public_ips if ip.get("type") == "PRIMARY" else a.ips).append(str(ip.get("ipAddress") or ""))
        elif atype == "storage.googleapis.com/Bucket":
            a.internet_exposed = (data.get("iamConfiguration") or {}).get("publicAccessPrevention") == "inherited" and \
                bool(item.get("iam_policy") and "allUsers" in json.dumps(item["iam_policy"]))
        out.append(_finish(a))
    return out


# -- Kubernetes ----------------------------------------------------------------------------------------

def kubernetes(doc: Dict[str, Any], cluster: str = "") -> List[Asset]:
    out = []
    for item in doc.get("items") or []:
        kind, meta = item.get("kind") or "", item.get("metadata") or {}
        ns, name = meta.get("namespace") or "", meta.get("name") or ""
        labels = {str(k): str(v) for k, v in (meta.get("labels") or {}).items()}
        a = Asset(id=f"k8s://{cluster}/{kind.lower()}/{ns + '/' if ns else ''}{name}",
                  kind={"Node": "host", "Pod": "container", "Service": "service", "Ingress": "network"}.get(kind, "other"),
                  name=name, provider="kubernetes", account=cluster, region=ns, resource_type=kind, tags=labels)
        status, spec = item.get("status") or {}, item.get("spec") or {}
        if kind == "Node":
            for addr in status.get("addresses") or []:
                if addr.get("type") in ("InternalIP", "ExternalIP"):
                    a.ips.append(addr.get("address") or "")
                if addr.get("type") in ("Hostname", "InternalDNS"):
                    a.hostnames.append(addr.get("address") or "")
        elif kind == "Pod":
            a.ips += [p.get("ip") for p in status.get("podIPs") or []] or [status.get("podIP") or ""]
            a.hostnames.append(name)
            a.tags["node"] = spec.get("nodeName") or ""
            a.tags["images"] = ",".join(c.get("image") or "" for c in spec.get("containers") or [])
        elif kind == "Service":
            a.ips.append(spec.get("clusterIP") or "")
            ingress = (status.get("loadBalancer") or {}).get("ingress") or []
            a.public_ips += [i.get("ip") or "" for i in ingress]
            a.hostnames += [i.get("hostname") or "" for i in ingress]
            a.internet_exposed = spec.get("type") == "LoadBalancer" and bool(ingress) and \
                "internal" not in json.dumps(meta.get("annotations") or {}).lower()
        elif kind == "Ingress":
            a.hostnames += [r.get("host") or "" for r in spec.get("rules") or []]
            a.internet_exposed = bool((status.get("loadBalancer") or {}).get("ingress"))
        out.append(_finish(a))
    return out


# -- endpoints ----------------------------------------------------------------------------------------

def endpoint(rows: Iterable[Dict[str, Any]]) -> List[Asset]:
    """osquery (system_info joined with interface_addresses, one row per address) or Velociraptor clients
    ({client_id, os_info: {hostname, system, fqdn}, last_ip})."""
    by_host: Dict[str, Asset] = {}
    for r in rows:
        os_info = r.get("os_info") or {}
        host = str(r.get("hostname") or os_info.get("hostname") or r.get("computer_name") or "").lower()
        if not host:
            continue
        a = by_host.setdefault(host, Asset(id=str(r.get("uuid") or r.get("client_id") or f"host://{host}"), kind="host",
                                           name=host, provider="endpoint",
                                           resource_type=str(r.get("platform") or os_info.get("system") or "")))
        a.hostnames += [host, str(os_info.get("fqdn") or r.get("fqdn") or "")]
        a.ips += [str(r.get("address") or ""), str(r.get("last_ip") or "").split(":")[0]]
    return [_finish(a) for a in by_host.values()]


SOURCES: Dict[str, Callable[..., List[Asset]]] = {
    "aws_config": aws_config, "azure_resource_graph": azure_resource_graph, "gcp_asset": gcp_asset,
    "kubernetes": kubernetes, "endpoint": endpoint}


def parse(source: str, payload: Any, **options) -> List[Asset]:
    """Assets from a source's export: a JSON document (list, {"items"} / {"data"} / {"ConfigurationItems"}), or
    JSON lines for gcp_asset."""
    if source not in SOURCES:
        raise ValueError(f"source is one of {', '.join(SOURCES)}")
    if isinstance(payload, (str, bytes)):
        text = payload.decode() if isinstance(payload, bytes) else payload
        try:
            payload = json.loads(text)
        except ValueError:
            payload = [json.loads(line) for line in text.splitlines() if line.strip()]
    if source == "kubernetes":
        return kubernetes(payload if isinstance(payload, dict) else {"items": payload}, options.get("cluster", ""))
    if isinstance(payload, dict):
        payload = (payload.get("ConfigurationItems") or payload.get("configurationItems") or payload.get("data")
                   or payload.get("Results") or payload.get("items") or payload.get("assets") or [payload])
        payload = [json.loads(p) if isinstance(p, str) else p for p in payload]
    return SOURCES[source](payload)
