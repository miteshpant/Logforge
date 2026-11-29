"""
Attack paths, lightweight (enterprise plan Phase 9, docs/exposure.md#attack-paths): from AWS IAM,
what an identity can reach, directly or by assuming roles, so a cloud alert on it can be ranked by
the damage that identity could do (UC3).

Input: `aws iam get-account-authorization-details` (users, groups, roles, managed policies). For
each user or role, its effective Allow statements (inline, attached, and its groups'), minus explicit
Denies on everything, are matched against a short list of capabilities that matter:

| Capability | Severity | Actions (any) |
|---|---|---|
| admin | critical | `*` on `*` |
| iam_write | critical | iam:Create*, iam:Attach*, iam:Put*, iam:PassRole, iam:UpdateAssumeRolePolicy, iam:CreateAccessKey |
| logging_tamper | high | cloudtrail:StopLogging, cloudtrail:DeleteTrail, cloudtrail:UpdateTrail, guardduty:DeleteDetector |
| secrets_read | high | secretsmanager:GetSecretValue, ssm:GetParameter*, kms:Decrypt |
| data_read | medium | s3:GetObject, dynamodb:Scan, rds:DownloadDBLogFilePortion |
| compute_control | medium | ec2:RunInstances, lambda:UpdateFunctionCode, ssm:SendCommand |

A role is reachable when its trust policy names the identity (its ARN, or the account root) and the
identity may sts:AssumeRole it; reachability follows chains of roles. This is an over-approximation
(conditions, SCPs, permission boundaries and resource policies aren't evaluated) and says so: it
ranks, it doesn't prove.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import unquote

CAPABILITIES: List[Tuple[str, str, List[str]]] = [  # a capability: any of these concrete actions allowed
    ("admin", "critical", ["*"]),
    ("iam_write", "critical", ["iam:CreateUser", "iam:AttachUserPolicy", "iam:AttachRolePolicy", "iam:PutUserPolicy",
                               "iam:PutRolePolicy", "iam:PassRole", "iam:UpdateAssumeRolePolicy", "iam:CreateAccessKey",
                               "iam:AddUserToGroup"]),
    ("logging_tamper", "high", ["cloudtrail:StopLogging", "cloudtrail:DeleteTrail", "cloudtrail:UpdateTrail",
                                "guardduty:DeleteDetector", "config:StopConfigurationRecorder"]),
    ("secrets_read", "high", ["secretsmanager:GetSecretValue", "ssm:GetParameter", "kms:Decrypt"]),
    ("data_read", "medium", ["s3:GetObject", "dynamodb:Scan", "rds:DownloadDBLogFilePortion"]),
    ("compute_control", "medium", ["ec2:RunInstances", "lambda:UpdateFunctionCode", "ssm:SendCommand"]),
]
MAX_DEPTH = 4


@dataclass
class Path:
    principal: str
    via: List[str]  # roles assumed in order (empty: the principal itself)
    capability: str
    severity: str
    actions: List[str]
    resources: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Principal:
    arn: str
    name: str
    kind: str  # user | role
    statements: List[Dict[str, Any]] = field(default_factory=list)
    trust: List[Dict[str, Any]] = field(default_factory=list)  # roles only
    access_keys: List[str] = field(default_factory=list)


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
    """Users and roles with their effective statements, from get-account-authorization-details."""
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

    groups = {g.get("GroupName"): inline(g, "GroupPolicyList") + attached(g) for g in details.get("GroupDetailList") or []}
    out: Dict[str, Principal] = {}
    for u in details.get("UserDetailList") or []:
        stmts = inline(u, "UserPolicyList") + attached(u)
        for g in u.get("GroupList") or []:
            stmts += groups.get(g, [])
        out[u["Arn"]] = Principal(u["Arn"], u.get("UserName", ""), "user", stmts,
                                  access_keys=[k for k in u.get("AccessKeyIds") or []])
    for r in details.get("RoleDetailList") or []:
        out[r["Arn"]] = Principal(r["Arn"], r.get("RoleName", ""), "role",
                                  inline(r, "RolePolicyList") + attached(r), _statements(r.get("AssumeRolePolicyDocument")))
    return out


def _matches(patterns: Iterable[str], value: str) -> bool:
    value = value.lower()
    return any(fnmatchcase(value, str(p).lower()) for p in patterns)


def allowed(principal: Principal, action: str, resource: str = "*") -> bool:
    """Whether the statements allow the action on the resource (explicit Deny wins; conditions ignored)."""
    ok = False
    for s in principal.statements:
        actions = [str(a) for a in _list(s.get("Action"))]
        not_actions = [str(a) for a in _list(s.get("NotAction"))]
        resources = [str(r) for r in _list(s.get("Resource"))] or ["*"]
        hit_action = _matches(actions, action) if actions else (bool(not_actions) and not _matches(not_actions, action))
        if not hit_action or not _matches(resources, resource):
            continue
        if s.get("Effect") == "Deny":
            return False
        if s.get("Effect") == "Allow":
            ok = True
    return ok


def _grants(principal: Principal, action: str) -> Optional[Tuple[List[str], List[str]]]:
    """(the granting statements' actions, their resources) if the principal may do `action` somewhere
    ("*": everything on everything), else None. An explicit Deny on the action everywhere takes it back."""
    actions, resources = [], []
    for s in principal.statements:
        if s.get("Effect") != "Allow":
            continue
        acts = [str(a) for a in _list(s.get("Action"))]
        res = [str(r) for r in _list(s.get("Resource"))] or ["*"]
        hit = ("*" in acts and "*" in res) if action == "*" else _matches(acts, action)
        if hit:
            actions += acts
            resources += res
    if not actions:
        return None
    probe = "iam:CreateUser" if action == "*" else action
    if not any(allowed(principal, probe, r) for r in sorted(set(resources))):
        return None
    return sorted(set(actions)), sorted(set(resources))


def _trusts(role: Principal, principal: Principal) -> bool:
    account = principal.arn.split(":")[4] if principal.arn.count(":") >= 5 else ""
    for s in role.trust:
        if s.get("Effect") != "Allow" or "sts:assumerole" not in [str(a).lower() for a in _list(s.get("Action"))]:
            continue
        aws = _list((s.get("Principal") or {}).get("AWS") if isinstance(s.get("Principal"), dict) else s.get("Principal"))
        for p in aws:
            p = str(p)
            if p in ("*", principal.arn, account, f"arn:aws:iam::{account}:root"):
                return True
    return False


def paths_from(principals: Dict[str, Principal], start: str) -> List[Path]:
    """Every capability the principal reaches, by the shortest chain of assumed roles."""
    if start not in principals:
        return []
    roles = [p for p in principals.values() if p.kind == "role"]
    out: List[Path] = []
    seen_caps: Set[str] = set()
    queue = deque([(start, [])])
    visited = {start}
    while queue:
        arn, via = queue.popleft()
        p = principals[arn]
        for name, severity, patterns in CAPABILITIES:
            if name in seen_caps:
                continue
            for action in patterns:
                grant = _grants(p, action)
                if grant:
                    out.append(Path(start, via, name, severity, *grant))
                    seen_caps.add(name)
                    break
        if len(via) >= MAX_DEPTH:
            continue
        for role in roles:
            if role.arn not in visited and _trusts(role, p) and allowed(p, "sts:AssumeRole", role.arn):
                visited.add(role.arn)
                queue.append((role.arn, via + [role.arn]))
    order = {c[0]: i for i, c in enumerate(CAPABILITIES)}
    return sorted(out, key=lambda x: (order[x.capability], len(x.via)))


def principal_for(principals: Dict[str, Principal], handle: str) -> Optional[str]:
    """The ARN an alert's handle names: an ARN, a user or role name, or an access key id."""
    handle = (handle or "").strip()
    if handle in principals:
        return handle
    if ":assumed-role/" in handle:  # arn:aws:sts::acct:assumed-role/Role/session -> the role
        role = handle.split(":assumed-role/", 1)[1].split("/", 1)[0]
        handle = role
    for p in principals.values():
        if handle == p.name or handle in p.access_keys:
            return p.arn
    return None
