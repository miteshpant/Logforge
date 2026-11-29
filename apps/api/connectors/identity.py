"""
Identity connectors (enterprise plan 2.2): Microsoft Entra ID sign-ins and
directory audits (Microsoft Graph), and Google Workspace login and admin
activity (Admin SDK Reports API). Each reads several streams, each with its
own window (connectors/window.py), one page per stream per fetch.
"""

from __future__ import annotations

import json
import time
from datetime import timedelta
from typing import Any, Dict, List

from . import window
from .base import Connector, ConnectorError, Context, Field_, Page, _get, get_json, post_form

GRAPH = "https://graph.microsoft.com/v1.0"


def _streams(value: Any, allowed: List[str], default: List[str]) -> List[str]:
    names = [s.strip() for s in str(value or "").split(",") if s.strip()] or default
    unknown = [s for s in names if s not in allowed]
    if unknown:
        raise ConnectorError(f"unknown stream(s) {unknown}; choose from {allowed}")
    return names


def _start(ctx: Context) -> str:
    return window.fmt(ctx.now - timedelta(days=float(ctx.config.get("start_days") or 1)))


class EntraId(Connector):
    kind, title, service = "entra_id", "Microsoft Entra ID", "entra_id"
    description = "Sign-ins and directory audit events from Microsoft Entra ID (Azure AD), through Microsoft Graph."
    fields = [
        Field_("directory_id", "Directory (tenant) ID"),
        Field_("client_id", "Application (client) ID"),
        Field_("client_secret", "Client secret", secret=True,
               help="An app registration with AuditLog.Read.All and Directory.Read.All (application permissions)."),
        Field_("streams", "Streams", required=False, default="signIns,directoryAudits",
               help="signIns, directoryAudits (sign-ins need Entra ID P1 or P2)."),
        Field_("start_days", "Days of history on first run", required=False, default=1),
    ]
    TIME = {"signIns": "createdDateTime", "directoryAudits": "activityDateTime"}

    async def token(self, ctx: Context) -> str:
        body = await post_form(ctx, f"https://login.microsoftonline.com/{ctx.config['directory_id']}/oauth2/v2.0/token", {
            "grant_type": "client_credentials", "client_id": ctx.config["client_id"],
            "client_secret": ctx.secrets["client_secret"], "scope": "https://graph.microsoft.com/.default"})
        if not body.get("access_token"):
            raise ConnectorError("Microsoft didn't return an access token")
        return body["access_token"]

    async def fetch(self, ctx: Context, checkpoint: Dict[str, Any]) -> Page:
        streams = _streams(ctx.config.get("streams"), list(self.TIME), list(self.TIME))
        headers = {"Authorization": f"Bearer {await self.token(ctx)}"}
        events, out, more = [], dict(checkpoint), False
        for stream in streams:
            state = checkpoint.get(stream) or {"since": _start(ctx)}
            field = self.TIME[stream]
            if state.get("next"):
                url, params = state["next"], None
            else:
                url = f"{GRAPH}/auditLogs/{stream}"
                params = {"$filter": f"{field} ge {state['since']}", "$top": 999}
            if not url.startswith(GRAPH + "/"):
                raise ConnectorError("Graph returned a next link to another host")
            body, _ = await get_json(ctx, url, headers=headers, params=params)
            items = body.get("value") if isinstance(body, dict) else None
            if not isinstance(items, list):
                raise ConnectorError(f"Graph {stream}: no value list")
            fresh, out[stream] = window.step(state, items, lambda i: i.get(field), lambda i: i.get("id"),
                                             body.get("@odata.nextLink"))
            events += [self.sign_in(i) if stream == "signIns" else self.audit(i) for i in fresh]
            more = more or bool(body.get("@odata.nextLink"))
        return Page(events, out, more)

    @staticmethod
    def sign_in(e: Dict[str, Any]) -> Dict[str, Any]:
        code = _get(e, "status.errorCode")
        ok = code in (0, None)
        user = e.get("userPrincipalName") or ""
        return {
            "ts": e.get("createdDateTime"), "service": "entra_id", "host": "entra_id",
            "level": "info" if ok else "warn",
            "msg": json.dumps(e, separators=(",", ":"), default=str),  # for the entra pack
            "user_id": user, "src_ip": e.get("ipAddress") or "",
            "attrs": {"source": "entra_id", "event_type": "signIn", "outcome": "success" if ok else "failure",
                      "outcome_reason": _get(e, "status.failureReason"), "error_code": code,
                      "country": _get(e, "location.countryOrRegion"), "app": e.get("appDisplayName"),
                      "client_app": e.get("clientAppUsed"), "risk_level": e.get("riskLevelDuringSignIn"),
                      "conditional_access": e.get("conditionalAccessStatus"),
                      "summary": f"Sign-in {'succeeded' if ok else 'failed'} for {user} to {e.get('appDisplayName') or 'an app'}"
                                 + ("" if ok else f": {_get(e, 'status.failureReason') or code}")},
        }

    @staticmethod
    def audit(e: Dict[str, Any]) -> Dict[str, Any]:
        actor = _get(e, "initiatedBy.user.userPrincipalName") or _get(e, "initiatedBy.app.displayName") or "unknown"
        ok = (e.get("result") or "").lower() == "success"
        targets = [t.get("userPrincipalName") or t.get("displayName") for t in e.get("targetResources") or []]
        return {
            "ts": e.get("activityDateTime"), "service": "entra_id", "host": "entra_id",
            "level": "info" if ok else "warn",
            "msg": json.dumps(e, separators=(",", ":"), default=str),  # for the entra pack
            "user_id": actor if "@" in actor else "", "src_ip": _get(e, "initiatedBy.user.ipAddress") or "",
            "attrs": {"source": "entra_id", "event_type": "directoryAudit", "action": e.get("activityDisplayName"),
                      "category": e.get("category"), "outcome": "success" if ok else "failure",
                      "outcome_reason": e.get("resultReason"),
                      "summary": f"{e.get('activityDisplayName') or 'Directory change'} by {actor}"
                                 + (f" on {', '.join(t for t in targets if t)}" if any(targets) else "")},
        }


class GoogleWorkspace(Connector):
    kind, title, service = "google_workspace", "Google Workspace", "gworkspace"
    description = "Login and admin console activity from Google Workspace (Admin SDK Reports API)."
    fields = [
        Field_("admin_email", "Admin to act as", help="A super admin the service account impersonates."),
        Field_("service_account_json", "Service account key (JSON)", secret=True,
               help="With domain-wide delegation of admin.reports.audit.readonly."),
        Field_("applications", "Applications", required=False, default="login,admin",
               help="login, admin, token, drive, saml, user_accounts …"),
        Field_("start_days", "Days of history on first run", required=False, default=1),
    ]
    SCOPE = "https://www.googleapis.com/auth/admin.reports.audit.readonly"
    APPS = ["login", "admin", "token", "drive", "saml", "user_accounts", "groups", "mobile", "rules", "chrome"]

    def validate(self, config, secrets) -> None:
        super().validate(config, secrets)
        try:
            key = json.loads(secrets.get("service_account_json") or "")
            assert key.get("client_email") and key.get("private_key")
        except (ValueError, AssertionError, AttributeError):
            raise ValueError("Google Workspace: the service account key must be the JSON file Google gives you") from None

    async def token(self, ctx: Context) -> str:
        import jwt

        key = json.loads(ctx.secrets["service_account_json"])
        token_uri = key.get("token_uri") or "https://oauth2.googleapis.com/token"
        now = int(time.time())
        assertion = jwt.encode({"iss": key["client_email"], "sub": ctx.config["admin_email"], "scope": self.SCOPE,
                                "aud": token_uri, "iat": now, "exp": now + 3600}, key["private_key"], algorithm="RS256")
        body = await post_form(ctx, token_uri, {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                                "assertion": assertion})
        if not body.get("access_token"):
            raise ConnectorError("Google didn't return an access token")
        return body["access_token"]

    async def fetch(self, ctx: Context, checkpoint: Dict[str, Any]) -> Page:
        apps = _streams(ctx.config.get("applications"), self.APPS, ["login", "admin"])
        headers = {"Authorization": f"Bearer {await self.token(ctx)}"}
        events, out, more = [], dict(checkpoint), False
        for app in apps:
            state = checkpoint.get(app) or {"since": _start(ctx)}
            params = {"startTime": state["since"], "maxResults": 1000}
            if state.get("next"):
                params["pageToken"] = state["next"]
            body, _ = await get_json(
                ctx, f"https://admin.googleapis.com/admin/reports/v1/activity/users/all/applications/{app}",
                headers=headers, params=params)
            items = (body or {}).get("items") or []
            fresh, out[app] = window.step(state, items, lambda i: _get(i, "id.time"),
                                          lambda i: f"{_get(i, 'id.uniqueQualifier')}", body.get("nextPageToken"))
            events += [self.event(app, i) for i in fresh]
            more = more or bool(body.get("nextPageToken"))
        return Page(events, out, more)

    @staticmethod
    def event(app: str, e: Dict[str, Any]) -> Dict[str, Any]:
        names = [x.get("name") for x in e.get("events") or [] if x.get("name")]
        actor = _get(e, "actor.email") or _get(e, "actor.profileId") or "unknown"
        outcome = None
        if app == "login":
            outcome = "failure" if "login_failure" in names else "success" if "login_success" in names else None
        params = {p.get("name"): p.get("value") or p.get("multiValue") or p.get("boolValue")
                  for x in e.get("events") or [] for p in x.get("parameters") or []}
        return {
            "ts": _get(e, "id.time"), "service": "gworkspace", "host": "google_workspace",
            "level": "warn" if outcome == "failure" else "info",
            # The raw activity, as the identity pack's pipeline expects.
            "msg": json.dumps(e, separators=(",", ":"), default=str),
            "user_id": actor if "@" in str(actor) else "", "src_ip": e.get("ipAddress") or "",
            "attrs": {"source": "google_workspace", "application": app, "event_type": names[0] if names else None,
                      "action": ",".join(names), "outcome": outcome, "parameters": params},
        }
