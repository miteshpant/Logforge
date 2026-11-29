"""
GCP IAM for attack paths (exposure/attack_paths.py): members and what they can do, from

    {"policies": `gcloud asset search-all-iam-policies --scope=organizations/ORG --format=json`,
     "roles": [custom roles: `gcloud iam roles list --project P --format=json` (name, includedPermissions)]}

(or the policies list alone; "projects": {"<number>": "<id>"} if no service account's own policy
shows the mapping). A binding gives its members the role's permissions on the policy's
resource and everything under it. Predefined roles are known by the permissions that matter here
(PREDEFINED); a custom role by its includedPermissions. A member that can mint tokens for, act as, or
create keys for a service account can become it, so its paths continue through the service
account's own bindings. Bindings with an IAM condition are followed and marked conditional. Group
membership isn't read: a group's bindings stay on the group.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List

from .attack_paths import Principal

# The permissions of predefined roles that matter for the capabilities (not the full lists).
PREDEFINED: Dict[str, Dict[str, List[str]]] = {
    "roles/owner": {"Action": ["*"]},
    "roles/editor": {"Action": ["*"], "NotAction": ["*.setIamPolicy", "iam.roles.*",
                                                    "resourcemanager.*.setIamPolicy"]},
    "roles/viewer": {"Action": ["*.get", "*.list"], "NotAction": ["secretmanager.versions.access", "storage.objects.get"]},
    "roles/resourcemanager.projectIamAdmin": {"Action": ["resourcemanager.projects.setIamPolicy",
                                                         "resourcemanager.projects.getIamPolicy"]},
    "roles/resourcemanager.organizationAdmin": {"Action": ["resourcemanager.organizations.setIamPolicy",
                                                           "resourcemanager.projects.setIamPolicy"]},
    "roles/iam.securityAdmin": {"Action": ["*.setIamPolicy", "iam.serviceAccountKeys.create", "iam.roles.update"]},
    "roles/iam.serviceAccountTokenCreator": {"Action": ["iam.serviceAccounts.getAccessToken",
                                                        "iam.serviceAccounts.signJwt", "iam.serviceAccounts.implicitDelegation"]},
    "roles/iam.serviceAccountUser": {"Action": ["iam.serviceAccounts.actAs"]},
    "roles/iam.serviceAccountKeyAdmin": {"Action": ["iam.serviceAccountKeys.create", "iam.serviceAccountKeys.delete"]},
    "roles/iam.workloadIdentityUser": {"Action": ["iam.serviceAccounts.getAccessToken"]},
    "roles/secretmanager.secretAccessor": {"Action": ["secretmanager.versions.access"]},
    "roles/secretmanager.admin": {"Action": ["secretmanager.*"]},
    "roles/storage.objectViewer": {"Action": ["storage.objects.get", "storage.objects.list"]},
    "roles/storage.admin": {"Action": ["storage.*"]},
    "roles/bigquery.dataViewer": {"Action": ["bigquery.tables.getData", "bigquery.tables.list"]},
    "roles/logging.admin": {"Action": ["logging.*"]},
    "roles/logging.configWriter": {"Action": ["logging.sinks.*", "logging.buckets.*"]},
    "roles/compute.admin": {"Action": ["compute.*"]},
    "roles/compute.instanceAdmin.v1": {"Action": ["compute.instances.*"]},
}
BECOME = ["iam.serviceAccounts.getAccessToken", "iam.serviceAccounts.signJwt", "iam.serviceAccounts.actAs",
          "iam.serviceAccountKeys.create"]
_SA = re.compile(r"projects/([^/]+)/serviceAccounts/([^/]+@[^/]+)$")


def _resource(name: str) -> str:
    """//cloudresourcemanager.googleapis.com/projects/p -> projects/p (one namespace for scopes)."""
    name = re.sub(r"^//[^/]+/", "", str(name or ""))
    return name.rstrip("/")


def _kind(member: str) -> str:
    prefix = member.split(":", 1)[0]
    return {"user": "user", "serviceAccount": "service_account", "group": "group"}.get(prefix, prefix or "user")


def load(data: Any) -> Dict[str, Principal]:
    if isinstance(data, list):
        data = {"policies": data}
    roles: Dict[str, Dict[str, List[str]]] = dict(PREDEFINED)
    for r in data.get("roles") or []:
        roles[str(r.get("name"))] = {"Action": list(r.get("includedPermissions") or [])}

    # Cloud Asset names projects by number (projects/1234567), service accounts by project id
    # (projects/acme-prod/serviceAccounts/...): learn number -> id from the entries that have both,
    # so a project-level grant covers that project's service accounts.
    project_ids: Dict[str, str] = {str(k): str(v) for k, v in (data.get("projects") or {}).items()}
    for entry in data.get("policies") or []:
        m = _SA.search(_resource(entry.get("resource")))
        number = str(entry.get("project") or "").rsplit("/", 1)[-1]
        if m and number:
            project_ids.setdefault(number, m.group(1))

    out: Dict[str, Principal] = {}

    def principal(member: str) -> Principal:
        if member not in out:
            email = member.split(":", 1)[-1]
            out[member] = Principal(member, email, _kind(member), provider="gcp", aliases=[email])
        return out[member]

    for entry in data.get("policies") or []:
        resource = _resource(entry.get("resource"))
        scopes = [resource, resource + "/*"] if resource else ["*"]
        number = re.fullmatch(r"projects/(\d+)", resource)
        if number and number.group(1) in project_ids:
            scopes.append(f"projects/{project_ids[number.group(1)]}/*")
        for binding in (entry.get("policy") or {}).get("bindings") or []:
            perms = roles.get(str(binding.get("role")))
            if not perms:
                continue
            for member in binding.get("members") or []:
                statement = {"Effect": "Allow", "Action": list(perms.get("Action") or []),
                             "NotAction": list(perms.get("NotAction") or []), "Resource": scopes,
                             "Sid": binding.get("role")}
                if binding.get("condition"):
                    statement["Condition"] = binding["condition"]
                principal(str(member)).statements.append(statement)

    # service accounts can be become by whoever holds BECOME on them (or on their project)
    for entry in data.get("policies") or []:
        m = _SA.search(_resource(entry.get("resource")))
        if m:
            principal(f"serviceAccount:{m.group(2)}")
    for member, p in out.items():
        if p.kind == "service_account":
            email = member.split(":", 1)[1]
            project = email.split("@", 1)[1].split(".", 1)[0] if "@" in email else ""
            p.become_actions, p.become_resource = BECOME, f"projects/{project}/serviceAccounts/{email}"
    return out
