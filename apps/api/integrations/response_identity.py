"""
Identity response actions (enterprise plan Phase 4, docs/response.md#identity).

| Provider | Operation | Undo |
|---|---|---|
| Okta | suspend_user | unsuspend_user |
| Okta | revoke_sessions, reset_mfa, expire_password | irreversible |
| Entra ID | disable_user | enable_user |
| Entra ID | revoke_sessions, force_password_reset | irreversible |
| Google Workspace | suspend_user | unsuspend_user |
| Google Workspace | sign_out | irreversible |

A dry run reads the user (and so checks the credentials and that the user
exists) and changes nothing. The target is the user's login (Okta), UPN or
object id (Entra ID) or primary email (Google).
"""

from __future__ import annotations

from typing import Any, Dict
from urllib.parse import quote

from .response import OpResult, Operation, Provider, ResponseError, call, client_credentials, register


# -- Okta (API token, https://developer.okta.com/docs/api/openapi/okta-management/) --------------

def _okta(config, secrets):
    base = str(config["org_url"]).rstrip("/")
    return base, {"Authorization": f"SSWS {secrets['api_token']}", "Accept": "application/json"}


async def _okta_user(http, config, secrets, target) -> Dict[str, Any]:
    base, headers = _okta(config, secrets)
    return (await call(http, "GET", f"{base}/api/v1/users/{quote(target, safe='')}", headers=headers)).json()


def _okta_lifecycle(path: str, verb: str = "POST", label: str = ""):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            user = await _okta_user(http, config, secrets, target)
            out = {"user_id": user.get("id"), "status_before": user.get("status")}
            if dry_run:
                return OpResult(True, {**out, "would": label})
            base, headers = _okta(config, secrets)
            await call(http, verb, f"{base}/api/v1/users/{user['id']}{path}", headers=headers)
            return OpResult(True, out, undo_state={"user_id": user["id"]})
        except ResponseError as e:
            return OpResult(False, error=str(e))
    return run


register(Provider("okta", "Okta", ("org_url",), ("api_token",), {o.name: o for o in [
    Operation("suspend_user", "user", "Suspend the user", _okta_lifecycle("/lifecycle/suspend", label="suspend"),
              undo="unsuspend_user", note="The user cannot sign in until unsuspended; sessions stay valid: "
                                         "revoke them too."),
    Operation("unsuspend_user", "user", "Unsuspend the user", _okta_lifecycle("/lifecycle/unsuspend",
                                                                             label="unsuspend"),
              undo="suspend_user"),
    Operation("revoke_sessions", "user", "Revoke all sessions", _okta_lifecycle("/sessions", "DELETE",
                                                                               "revoke sessions"),
              note="Signs the user out everywhere; cannot be undone."),
    Operation("reset_mfa", "user", "Reset all MFA factors", _okta_lifecycle("/lifecycle/reset_factors",
                                                                          label="reset factors"),
              note="The user must enrol again; cannot be undone."),
    Operation("expire_password", "user", "Force a password change", _okta_lifecycle("/lifecycle/expire_password",
                                                                                  label="expire password"),
              note="The user must set a new password at next sign-in; cannot be undone."),
]}))


# -- Entra ID (Microsoft Graph, app with User.ReadWrite.All / User.RevokeSessions.All) -------------

GRAPH = "https://graph.microsoft.com/v1.0"


async def _graph_headers(http, config, secrets) -> Dict[str, str]:
    token = await client_credentials(http, f"https://login.microsoftonline.com/{config['tenant_id']}/oauth2/v2.0/token",
                                     config["client_id"], secrets["client_secret"],
                                     scope="https://graph.microsoft.com/.default")
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _entra(method: str, path: str, body=None, label: str = ""):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            headers = await _graph_headers(http, config, secrets)
            user = (await call(http, "GET", f"{GRAPH}/users/{quote(target, safe='@')}"
                                            "?$select=id,userPrincipalName,accountEnabled", headers=headers)).json()
            out = {"user_id": user.get("id"), "account_enabled_before": user.get("accountEnabled")}
            if dry_run:
                return OpResult(True, {**out, "would": label})
            await call(http, method, f"{GRAPH}/users/{user['id']}{path}", headers=headers,
                       **({"json": body} if body is not None else {}))
            return OpResult(True, out, undo_state={"user_id": user["id"]})
        except ResponseError as e:
            return OpResult(False, error=str(e))
    return run


register(Provider("entra_id", "Microsoft Entra ID", ("tenant_id", "client_id"), ("client_secret",),
                  {o.name: o for o in [
    Operation("disable_user", "user", "Block sign-in", _entra("PATCH", "", {"accountEnabled": False}, "disable"),
              undo="enable_user", note="Blocks new sign-ins; existing tokens last until they expire: revoke "
                                       "sessions too."),
    Operation("enable_user", "user", "Allow sign-in", _entra("PATCH", "", {"accountEnabled": True}, "enable"),
              undo="disable_user"),
    Operation("revoke_sessions", "user", "Revoke sessions and refresh tokens",
              _entra("POST", "/revokeSignInSessions", None, "revoke sessions"),
              note="Every refresh token is invalidated; cannot be undone."),
    Operation("force_password_reset", "user", "Require a new password at next sign-in",
              _entra("PATCH", "", {"passwordProfile": {"forceChangePasswordNextSignIn": True}}, "force reset"),
              note="Cannot be undone."),
]}))


# -- Google Workspace (Admin SDK Directory API, service account with domain-wide delegation) -------

DIRECTORY = "https://admin.googleapis.com/admin/directory/v1"
SCOPE = "https://www.googleapis.com/auth/admin.directory.user"


async def _google_headers(http, config, secrets) -> Dict[str, str]:
    from connectors.base import Context
    from connectors.gcp import google_token

    ctx = Context(config=config, secrets=secrets, http=http)
    return {"Authorization": f"Bearer {await google_token(ctx, secrets['service_account_json'], SCOPE, subject=config['admin_email'])}"}


def _google(method: str, path: str, body=None, label: str = ""):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            headers = await _google_headers(http, config, secrets)
            user = (await call(http, "GET", f"{DIRECTORY}/users/{quote(target, safe='@')}", headers=headers)).json()
            out = {"user_id": user.get("id"), "suspended_before": user.get("suspended")}
            if dry_run:
                return OpResult(True, {**out, "would": label})
            await call(http, method, f"{DIRECTORY}/users/{user['id']}{path}", headers=headers,
                       **({"json": body} if body is not None else {}))
            return OpResult(True, out, undo_state={"user_id": user["id"]})
        except Exception as e:  # ConnectorError from the token, ResponseError from the call
            return OpResult(False, error=str(e))
    return run


register(Provider("google_workspace", "Google Workspace", ("admin_email",), ("service_account_json",),
                  {o.name: o for o in [
    Operation("suspend_user", "user", "Suspend the user", _google("PUT", "", {"suspended": True}, "suspend"),
              undo="unsuspend_user", note="Signs the user out and blocks sign-in until unsuspended."),
    Operation("unsuspend_user", "user", "Unsuspend the user", _google("PUT", "", {"suspended": False}, "unsuspend"),
              undo="suspend_user"),
    Operation("sign_out", "user", "Sign out of every session", _google("POST", "/signOut", None, "sign out"),
              note="Cannot be undone."),
]}))
