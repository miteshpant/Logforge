"""
The playbook library (enterprise plan Phase 4, packages/playbooks/, docs/response.md#playbook-library).

One playbook per use case (UC1 to UC5), written against roles rather than
products: `integration: $identity` and `operation: $identity.revoke_sessions`.
Installing one maps each role to one of the tenant's integrations, and each
role operation to that product's operation (Okta's revoke_sessions, Google
Workspace's sign_out ...). Roles a tenant has no integration for are:

- required (identity, edr, cloud, egress: the containment): installation is refused;
- optional (chat, ticket): their notify entries and steps are left out.

An installed playbook is saved disabled, to be reviewed and enabled.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

LIBRARY_DIR = Path(__file__).resolve().parents[3] / "packages" / "playbooks"
OPTIONAL_ROLES = ("chat", "ticket")

# role -> {operation in the library: {integration kind: that kind's operation}}
OPERATIONS: Dict[str, Dict[str, Dict[str, str]]] = {
    "identity": {
        "revoke_sessions": {"okta": "revoke_sessions", "entra_id": "revoke_sessions", "google_workspace": "sign_out"},
        "reset_mfa": {"okta": "reset_mfa", "entra_id": "force_password_reset", "google_workspace": "sign_out"},
        "suspend_user": {"okta": "suspend_user", "entra_id": "disable_user", "google_workspace": "suspend_user"},
    },
    "edr": {"isolate_host": {"crowdstrike": "contain_host", "defender_endpoint": "isolate_host",
                             "sentinelone": "disconnect_host", "velociraptor": "quarantine_host"}},
    "cloud": {"disable_access_key": {"aws": "disable_access_key", "gcp": "disable_service_account_key"},
              "start_logging": {"aws": "start_logging"},
              "block_public_access": {"aws": "block_public_access"}},
    "egress": {"block_ip": {"panos": "block_ip", "fortinet": "block_ip", "cloudflare": "block_ip"}},
}
ROLE_KINDS = {"chat": ("slack", "teams"),
              "ticket": ("jira_issue", "github_issue", "servicenow_incident", "linear_issue", "jsm_request")}


class LibraryError(ValueError):
    pass


def _path(library_id: str, root: Path) -> Path:
    path = root / f"{library_id}.yml"
    if not library_id or "/" in library_id or ".." in library_id or not path.is_file():
        raise LibraryError(f"no library playbook {library_id!r}")
    return path


def roles_used(doc: Dict[str, Any]) -> List[str]:
    found = set()

    def walk(value):
        if isinstance(value, str) and value.startswith("$"):
            found.add(value[1:].split(".")[0])
        elif isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)

    walk(doc)
    return sorted(found)


def catalogue(root: Path = LIBRARY_DIR) -> List[Dict[str, Any]]:
    out = []
    for path in sorted(root.glob("*.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        roles = roles_used(doc)
        out.append({"id": path.stem, "name": doc["name"], "description": doc.get("description", ""),
                    "trigger": doc.get("trigger"), "roles": roles,
                    "required_roles": [r for r in roles if r not in OPTIONAL_ROLES],
                    "kinds": {r: sorted({k for op in OPERATIONS.get(r, {}).values() for k in op}) or list(ROLE_KINDS.get(r, ()))
                              for r in roles}})
    return out


def render(library_id: str, mapping: Dict[str, str], integrations: Dict[str, Dict[str, Any]],
           root: Path = LIBRARY_DIR) -> str:
    """The playbook's YAML with roles replaced by the tenant's integrations. mapping: role -> integration name."""
    doc = yaml.safe_load(_path(library_id, root).read_text(encoding="utf-8"))
    kinds: Dict[str, str] = {}
    for role in roles_used(doc):
        name = mapping.get(role)
        if not name:
            if role in OPTIONAL_ROLES:
                continue
            raise LibraryError(f"{doc['name']} needs a {role} integration ({', '.join(catalogue_kinds(role))})")
        integration = integrations.get(name)
        if integration is None:
            raise LibraryError(f"no integration named {name!r}")
        allowed = catalogue_kinds(role)
        if integration["kind"] not in allowed:
            raise LibraryError(f"{name} ({integration['kind']}) cannot be the {role} integration ({', '.join(allowed)})")
        kinds[role] = integration["kind"]

    def replace(value):
        if isinstance(value, str) and value.startswith("$"):
            role, _, op = value[1:].partition(".")
            if role not in kinds:
                return None
            if not op:
                return mapping[role]
            operation = OPERATIONS[role][op].get(kinds[role])
            if operation is None:
                raise LibraryError(f"{mapping[role]} ({kinds[role]}) has no equivalent of {op}")
            return operation
        if isinstance(value, dict):
            return {k: replace(v) for k, v in value.items()}
        if isinstance(value, list):
            return [v for v in (replace(x) for x in value) if v is not None]
        return value

    out = replace(copy.deepcopy(doc))
    steps = []
    for step in out["steps"]:
        action = step.get("action")
        if isinstance(action, dict) and action.get("integration") is None:
            continue  # an optional role (ticket) the tenant doesn't have
        approval = step.get("approval")
        if isinstance(approval, dict) and not approval.get("notify"):
            approval.pop("notify", None)
        steps.append(step)
    out["steps"] = steps
    out.pop("description", None)
    return yaml.safe_dump(out, sort_keys=False, allow_unicode=True, width=120)


def catalogue_kinds(role: str) -> List[str]:
    if role in OPERATIONS:
        return sorted({k for op in OPERATIONS[role].values() for k in op})
    return list(ROLE_KINDS.get(role, ()))
