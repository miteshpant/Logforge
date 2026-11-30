"""
Azure IAM for attack paths (exposure/attack_paths.py): principals and what they can do, from

    {"roleDefinitions": `az role definition list`,
     "roleAssignments": `az role assignment list --all --include-inherited`,
     "groupMembers": {"<group object id>": ["<member object id>", ...]},     (optional)
     "managedIdentities": [{"principalId": "...", "resourceId": "<the VM's id>", "name": "..."}]}  (optional)

A role assignment gives its principal the role's actions and data actions (minus its not-actions) at
the assignment's scope and everything under it; a group's assignments apply to its members. A
principal that can run commands on a VM that has a managed identity can act as that identity, so its
paths continue through the identity's own assignments. Assignments with a condition (ABAC) are
followed and marked conditional. Deny assignments aren't read.
"""

from __future__ import annotations

from typing import Any, Dict, List

from .attack_paths import Principal

KIND = {"user": "user", "serviceprincipal": "service_principal", "group": "group",
        "managedidentity": "managed_identity"}
RUN_AS = ["ctl:Microsoft.Compute/virtualMachines/runCommand/action", "ctl:Microsoft.Compute/virtualMachines/extensions/write"]


def _scope_patterns(scope: str) -> List[str]:
    scope = scope.rstrip("/") or "/"
    return ["*"] if scope == "/" else [scope, scope + "/*"]


def load(data: Dict[str, Any]) -> Dict[str, Principal]:
    definitions: Dict[str, List[Dict[str, Any]]] = {}
    for d in data.get("roleDefinitions") or []:
        perms = []
        for p in d.get("permissions") or []:
            # control-plane actions and data actions are separate: actions "*" (Contributor) reads no
            # secrets or blobs. Prefixed so one never matches the other.
            perms.append({"Action": [f"ctl:{a}" for a in p.get("actions") or []] +
                                    [f"data:{a}" for a in p.get("dataActions") or []],
                          "NotAction": [f"ctl:{a}" for a in p.get("notActions") or []] +
                                       [f"data:{a}" for a in p.get("notDataActions") or []]})
        for key in (d.get("id"), d.get("name"), d.get("roleName")):
            if key:
                definitions[str(key).lower()] = perms
                definitions[str(key).lower().rsplit("/", 1)[-1]] = perms

    out: Dict[str, Principal] = {}

    def principal(pid: str, name: str = "", kind: str = "user") -> Principal:
        if pid not in out:
            out[pid] = Principal(pid, name or pid, kind, provider="azure", aliases=[name] if name else [])
        elif name and name not in out[pid].aliases:
            out[pid].aliases.append(name)
            out[pid].name = out[pid].name if out[pid].name != pid else name
        return out[pid]

    grants: Dict[str, List[Dict[str, Any]]] = {}
    for a in data.get("roleAssignments") or []:
        pid = str(a.get("principalId") or "")
        if not pid:
            continue
        principal(pid, str(a.get("principalName") or ""), KIND.get(str(a.get("principalType") or "").lower(), "user"))
        role = str(a.get("roleDefinitionId") or a.get("roleDefinitionName") or "").lower()
        perms = definitions.get(role) or definitions.get(role.rsplit("/", 1)[-1]) or \
            definitions.get(str(a.get("roleDefinitionName") or "").lower()) or []
        for perm in perms:
            statement = {"Effect": "Allow", "Action": perm["Action"], "NotAction": perm["NotAction"],
                         "Resource": _scope_patterns(str(a.get("scope") or "/")),
                         "Sid": a.get("roleDefinitionName") or role}
            if a.get("condition"):
                statement["Condition"] = a["condition"]
            grants.setdefault(pid, []).append(statement)

    members: Dict[str, List[str]] = {}
    for group, ids in (data.get("groupMembers") or {}).items():
        for m in ids or []:
            members.setdefault(str(m), []).append(str(group))
            principal(str(m))
    for pid, p in out.items():
        p.statements = list(grants.get(pid, []))
        for group in members.get(pid, []):
            p.statements += grants.get(group, [])

    for mi in data.get("managedIdentities") or []:
        pid, resource = str(mi.get("principalId") or ""), str(mi.get("resourceId") or "")
        if pid and resource:
            p = principal(pid, str(mi.get("name") or ""), "managed_identity")
            p.kind = "managed_identity"  # role assignments list it as a ServicePrincipal
            p.become_actions, p.become_resource = RUN_AS, resource
    return out
