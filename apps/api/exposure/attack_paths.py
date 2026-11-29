"""
Attack paths, lightweight (enterprise plan Phase 9, docs/exposure.md#attack-paths): from cloud IAM,
what an identity can reach, directly or by becoming another identity, so a cloud alert on it can be
ranked by the damage that identity could do (UC3).

Three clouds load into one graph of principals, each with its effective statements (actions,
resources, conditions) and the ways another principal can become it:

| Cloud | Input | Becoming another identity |
|---|---|---|
| AWS | `aws iam get-account-authorization-details`, optionally with `ServiceControlPolicies` | sts:AssumeRole on a role whose trust policy names you |
| Azure | role definitions, role assignments, group members, managed identities (exposure/attack_paths_azure.py) | run commands on a VM that has a managed identity |
| GCP | `gcloud asset search-all-iam-policies` and custom roles (exposure/attack_paths_gcp.py) | token creator / actAs / key creation on a service account |

Each principal's statements are matched against a short list of capabilities that matter, per cloud
(CAPABILITIES): admin, iam_write, logging_tamper, secrets_read, data_read, compute_control. Azure's
control-plane actions and data actions are kept apart (`ctl:` and `data:`), as Azure keeps them:
Contributor's `*` reads no secrets.

AWS: an action is allowed when an identity policy allows it, no Deny without a condition covers it,
the principal's permission boundary (if it has one) allows it too, and every level of the account's
service control policies (root, each OU, the account) allows it. Reachability follows chains of
identities up to MAX_DEPTH, shortest first.

What isn't evaluated, by design: condition keys (a request's context isn't known offline), resource
policies, session policies. A grant or a trust that rests only on statements with a Condition is
still followed but marked `conditional`, and its path is scored one severity lower; a Deny with a
Condition doesn't block. So this is an upper bound that says where it's unsure: it ranks, it doesn't
prove.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote

# capability -> (severity, {provider: concrete actions, any of which grants it})
CAPABILITIES: List[Tuple[str, str, Dict[str, List[str]]]] = [
    ("admin", "critical", {
        "aws": ["*"],
        "azure": ["ctl:*"],
        "gcp": ["*"]}),
    ("iam_write", "critical", {
        "aws": ["iam:CreateUser", "iam:AttachUserPolicy", "iam:AttachRolePolicy", "iam:PutUserPolicy",
                "iam:PutRolePolicy", "iam:PassRole", "iam:UpdateAssumeRolePolicy", "iam:CreateAccessKey",
                "iam:AddUserToGroup"],
        "azure": ["ctl:Microsoft.Authorization/roleAssignments/write", "ctl:Microsoft.Authorization/roleDefinitions/write"],
        "gcp": ["resourcemanager.projects.setIamPolicy", "resourcemanager.organizations.setIamPolicy",
                "iam.serviceAccountKeys.create", "iam.roles.update"]}),
    ("logging_tamper", "high", {
        "aws": ["cloudtrail:StopLogging", "cloudtrail:DeleteTrail", "cloudtrail:UpdateTrail",
                "guardduty:DeleteDetector", "config:StopConfigurationRecorder"],
        "azure": ["ctl:Microsoft.Insights/diagnosticSettings/delete", "ctl:Microsoft.Insights/diagnosticSettings/write",
                  "ctl:Microsoft.OperationalInsights/workspaces/delete"],
        "gcp": ["logging.sinks.delete", "logging.sinks.update", "logging.buckets.delete"]}),
    ("secrets_read", "high", {
        "aws": ["secretsmanager:GetSecretValue", "ssm:GetParameter", "kms:Decrypt"],
        "azure": ["data:Microsoft.KeyVault/vaults/secrets/getSecret/action", "ctl:Microsoft.KeyVault/vaults/listKeys/action"],
        "gcp": ["secretmanager.versions.access"]}),
    ("data_read", "medium", {
        "aws": ["s3:GetObject", "dynamodb:Scan", "rds:DownloadDBLogFilePortion"],
        "azure": ["data:Microsoft.Storage/storageAccounts/blobServices/containers/blobs/read",
                  "ctl:Microsoft.Storage/storageAccounts/listKeys/action"],
        "gcp": ["storage.objects.get", "bigquery.tables.getData"]}),
    ("compute_control", "medium", {
        "aws": ["ec2:RunInstances", "lambda:UpdateFunctionCode", "ssm:SendCommand"],
        "azure": ["ctl:Microsoft.Compute/virtualMachines/write", "ctl:Microsoft.Compute/virtualMachines/runCommand/action"],
        "gcp": ["compute.instances.create", "compute.instances.setMetadata"]}),
]
# "everything on everything" isn't enough for admin where wildcard roles carve out access control
# (Azure Contributor: * but not Microsoft.Authorization/*/Write; GCP Editor: no setIamPolicy):
# admin also needs this.
ADMIN_PROBE = {"aws": "iam:CreateUser", "azure": "ctl:Microsoft.Authorization/roleAssignments/write",
               "gcp": "resourcemanager.projects.setIamPolicy"}
MAX_DEPTH = 4
LOWER = {"critical": "high", "high": "medium", "medium": "low", "low": "low"}


@dataclass
class Path:
    principal: str
    via: List[str]  # identities become in order (empty: the principal itself)
    capability: str
    severity: str
    actions: List[str]
    resources: List[str]
    conditional: bool = False  # rests on a statement or trust with a Condition (not evaluated)
    provider: str = "aws"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Principal:
    arn: str  # the principal's id in its cloud (ARN, Azure object id, GCP member)
    name: str
    kind: str  # user | role | group | service_principal | managed_identity | service_account
    statements: List[Dict[str, Any]] = field(default_factory=list)
    trust: List[Dict[str, Any]] = field(default_factory=list)  # AWS roles
    access_keys: List[str] = field(default_factory=list)
    provider: str = "aws"
    boundary: Optional[List[Dict[str, Any]]] = None  # AWS permission boundary statements
    scps: List[List[Dict[str, Any]]] = field(default_factory=list)  # AWS: one list of statements per level
    aliases: List[str] = field(default_factory=list)  # other handles alerts use (UPN, email)
    # how others become this one (Azure, GCP): any of these actions on `become_resource`
    become_actions: List[str] = field(default_factory=list)
    become_resource: str = ""


def _doc(value: Any) -> Dict[str, Any]:
    if isinstance(value, str):
        try:
            return json.loads(unquote(value))
        except ValueError:
            return {}
    return value or {}


def _list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else ([] if value is None else [value])


def _statements(doc: Any) -> List[Dict[str, Any]]:
    return [s for s in _list(_doc(doc).get("Statement")) if isinstance(s, dict)]


def load(details: Dict[str, Any]) -> Dict[str, Principal]:
    """AWS users and roles with their effective statements, from get-account-authorization-details.
    `ServiceControlPolicies` (optional): the policies that apply to the account, one list of policy
    documents per level of the organization (root, each OU, the account)."""
    managed: Dict[str, List[Dict[str, Any]]] = {}
    for p in details.get("Policies") or []:
        for v in p.get("PolicyVersionList") or []:
            if v.get("IsDefaultVersion"):
                managed[p.get("Arn")] = _statements(v.get("Document"))

    def attached(entry) -> List[Dict[str, Any]]:
        out = []
        for a in entry.get("AttachedManagedPolicies") or []:
            out += managed.get(a.get("PolicyArn"), [])
        return out

    def inline(entry, key) -> List[Dict[str, Any]]:
        return [s for p in entry.get(key) or [] for s in _statements(p.get("PolicyDocument"))]

    def boundary(entry) -> Optional[List[Dict[str, Any]]]:
        arn = (entry.get("PermissionsBoundary") or {}).get("PermissionsBoundaryArn")
        return managed.get(arn, []) if arn else None

    scps = [[s for doc in level for s in _statements(doc)] for level in details.get("ServiceControlPolicies") or []]
    groups = {g.get("GroupName"): inline(g, "GroupPolicyList") + attached(g) for g in details.get("GroupDetailList") or []}
    out: Dict[str, Principal] = {}
    for u in details.get("UserDetailList") or []:
        stmts = inline(u, "UserPolicyList") + attached(u)
        for g in u.get("GroupList") or []:
            stmts += groups.get(g, [])
        out[u["Arn"]] = Principal(u["Arn"], u.get("UserName", ""), "user", stmts,
                                  access_keys=[k for k in u.get("AccessKeyIds") or []], boundary=boundary(u), scps=scps)
    for r in details.get("RoleDetailList") or []:
        out[r["Arn"]] = Principal(r["Arn"], r.get("RoleName", ""), "role",
                                  inline(r, "RolePolicyList") + attached(r), _statements(r.get("AssumeRolePolicyDocument")),
                                  boundary=boundary(r), scps=scps)
    return out


def _matches(patterns: Iterable[str], value: str) -> bool:
    value = value.lower()
    return any(fnmatchcase(value, str(p).lower()) for p in patterns)


def _hit(statement: Dict[str, Any], action: str, resource: str) -> bool:
    actions = [str(a) for a in _list(statement.get("Action"))]
    not_actions = [str(a) for a in _list(statement.get("NotAction"))]
    resources = [str(r) for r in _list(statement.get("Resource"))] or ["*"]
    if actions:
        hit = _matches(actions, action) and not (not_actions and _matches(not_actions, action))
    else:
        hit = bool(not_actions) and not _matches(not_actions, action)
    return hit and _matches(resources, resource)


def _evaluate(statements: List[Dict[str, Any]], action: str, resource: str) -> Tuple[bool, bool]:
    """(allowed, only conditionally): an unconditional Deny wins; a conditional one doesn't block."""
    allow, conditional = False, True
    for s in statements:
        if not _hit(s, action, resource):
            continue
        if s.get("Effect") == "Deny":
            if not s.get("Condition"):
                return False, False
            continue
        if s.get("Effect") == "Allow":
            allow = True
            conditional = conditional and bool(s.get("Condition"))
    return allow, (conditional if allow else False)


def allowed_with(principal: Principal, action: str, resource: str = "*") -> Tuple[bool, bool]:
    """(allowed, conditional): identity policies, then the permission boundary and every SCP level."""
    ok, conditional = _evaluate(principal.statements, action, resource)
    if not ok:
        return False, False
    for limit in ([principal.boundary] if principal.boundary is not None else []) + list(principal.scps):
        ok, cond = _evaluate(limit, action, resource)
        if not ok:
            return False, False
        conditional = conditional or cond
    return True, conditional


def allowed(principal: Principal, action: str, resource: str = "*") -> bool:
    return allowed_with(principal, action, resource)[0]


def _grants(principal: Principal, action: str) -> Optional[Tuple[List[str], List[str], bool]]:
    """(the granting statements' actions, their resources, conditional) if the principal may do `action`
    somewhere ("*": everything on everything, access control included), else None."""
    actions, resources = [], []
    for s in principal.statements:
        if s.get("Effect") != "Allow":
            continue
        acts = [str(a) for a in _list(s.get("Action"))]
        res = [str(r) for r in _list(s.get("Resource"))] or ["*"]
        everything = action == "*" or action.endswith(":*")  # Azure's control plane is "ctl:*"
        hit = (action in acts and any(r == "*" or r.endswith("*") for r in res)) if everything \
            else (_matches(acts, action) and not _matches(_list(s.get("NotAction")), action)) if acts \
            else bool(s.get("NotAction")) and not _matches(_list(s.get("NotAction")), action)
        if hit:
            actions += acts or [f"NOT {', '.join(map(str, _list(s.get('NotAction'))))}"]
            resources += res
    if not actions:
        return None
    everything = action == "*" or action.endswith(":*")
    probe = ADMIN_PROBE.get(principal.provider, "iam:CreateUser") if everything else action
    for r in sorted(set(resources)):
        ok, conditional = allowed_with(principal, probe, r.replace("*", "x") if everything else r)
        if ok:
            return sorted(set(actions)), sorted(set(resources)), conditional
    return None


def _trusts(role: Principal, principal: Principal) -> Optional[bool]:
    """AWS: whether the role's trust policy names the principal; True if only conditionally."""
    account = principal.arn.split(":")[4] if principal.arn.count(":") >= 5 else ""
    found: Optional[bool] = None
    for s in role.trust:
        if s.get("Effect") != "Allow" or "sts:assumerole" not in [str(a).lower() for a in _list(s.get("Action"))]:
            continue
        aws = _list((s.get("Principal") or {}).get("AWS") if isinstance(s.get("Principal"), dict) else s.get("Principal"))
        for p in aws:
            if str(p) in ("*", principal.arn, account, f"arn:aws:iam::{account}:root"):
                conditional = bool(s.get("Condition"))
                found = conditional if found is None else (found and conditional)
    return found


def _becomes(principals: Dict[str, Principal], p: Principal) -> List[Tuple[str, bool]]:
    """(identity, conditional) for every identity `p` can become in one step."""
    out = []
    for t in principals.values():
        if t.arn == p.arn or t.provider != p.provider:
            continue
        if t.provider == "aws":
            if t.kind != "role":
                continue
            trust = _trusts(t, p)
            if trust is None:
                continue
            ok, cond = allowed_with(p, "sts:AssumeRole", t.arn)
            if ok:
                out.append((t.arn, trust or cond))
        elif t.become_actions and t.become_resource:
            for action in t.become_actions:
                ok, cond = allowed_with(p, action, t.become_resource)
                if ok:
                    out.append((t.arn, cond))
                    break
    return out


def paths_from(principals: Dict[str, Principal], start: str) -> List[Path]:
    """Every capability the principal reaches, by the shortest chain of identities it can become."""
    if start not in principals:
        return []
    provider = principals[start].provider
    out: Dict[str, Path] = {}
    queue = deque([(start, [], False)])
    visited = {start}
    while queue:
        arn, via, cond_so_far = queue.popleft()
        p = principals[arn]
        for name, severity, per_provider in CAPABILITIES:
            if name in out and not out[name].conditional:
                continue
            for action in per_provider.get(provider, []):
                grant = _grants(p, action)
                if grant:
                    actions, resources, cond = grant
                    conditional = cond or cond_so_far
                    if name not in out or (out[name].conditional and not conditional):
                        out[name] = Path(start, via, name, LOWER[severity] if conditional else severity, actions,
                                         resources, conditional, provider)
                    break
        if len(via) >= MAX_DEPTH:
            continue
        for target, cond in _becomes(principals, p):
            if target not in visited:
                visited.add(target)
                queue.append((target, via + [target], cond_so_far or cond))
    order = {c[0]: i for i, c in enumerate(CAPABILITIES)}
    return sorted(out.values(), key=lambda x: (order[x.capability], len(x.via)))


def principal_for(principals: Dict[str, Principal], handle: str) -> Optional[str]:
    """The principal an alert's handle names: an ARN or id, a user or role name, an access key id, an
    assumed-role session, an Azure UPN or a GCP member email."""
    handle = (handle or "").strip()
    if handle in principals:
        return handle
    if ":assumed-role/" in handle:  # arn:aws:sts::acct:assumed-role/Role/session -> the role
        handle = handle.split(":assumed-role/", 1)[1].split("/", 1)[0]
    lowered = handle.lower()
    for p in principals.values():
        if handle == p.name or handle in p.access_keys or lowered in (a.lower() for a in p.aliases):
            return p.arn
    return None
