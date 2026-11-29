"""The connectors that ship (enterprise plan 2.1): Okta System Log, GitHub
organization audit log, and a generic paged JSON API."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from .base import Connector, ConnectorError, Context, Field_, Page, _get, get_json, next_link

PAGE_LIMIT = 1000


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _https_base(value: str, what: str) -> str:
    url = value.strip().rstrip("/")
    if not url.startswith("https://"):
        url = "https://" + url.split("://", 1)[-1]
    if not urlparse(url).hostname:
        raise ConnectorError(f"{what} isn't a host name: {value!r}")
    return url


class OktaSystemLog(Connector):
    """Okta System Log (/api/v1/logs), polled with Okta's own cursor: the
    `next` link of the last page, which Okta returns even when no newer
    events exist yet."""

    kind, title, service = "okta", "Okta System Log", "okta"
    description = "Sign-ins, MFA, admin and lifecycle events from an Okta org (read-only API token)."
    fields = [
        Field_("domain", "Okta domain", help="e.g. acme.okta.com"),
        Field_("api_token", "API token", secret=True, help="An Okta API token with read access to the System Log."),
        Field_("start_days", "Days of history on first run", required=False, default=1),
    ]

    async def fetch(self, ctx: Context, checkpoint: Dict[str, Any]) -> Page:
        base = _https_base(ctx.config["domain"], "Okta domain")
        url = checkpoint.get("next")
        if url and urlparse(url).hostname != urlparse(base).hostname:
            url = None  # the domain changed: don't follow a cursor to another host
        params = None
        if not url:
            since = ctx.now - timedelta(days=float(ctx.config.get("start_days") or 1))
            url, params = f"{base}/api/v1/logs", {"since": _iso(since), "limit": PAGE_LIMIT, "sortOrder": "ASCENDING"}
        items, response = await get_json(ctx, url, params=params, headers={
            "Authorization": f"SSWS {ctx.secrets['api_token']}", "Accept": "application/json"})
        if not isinstance(items, list):
            raise ConnectorError("Okta returned something other than a list of events")
        events = [self.event(e) for e in items]
        following = next_link(response) or url
        # A full page means more may be waiting now; a short one means caught up.
        return Page(events, {"next": following}, more=len(items) >= PAGE_LIMIT)

    @staticmethod
    def event(e: Dict[str, Any]) -> Dict[str, Any]:
        outcome = (_get(e, "outcome.result") or "").lower()
        severity = (e.get("severity") or "INFO").upper()
        return {
            "ts": e.get("published"), "service": "okta", "host": "okta",
            "level": {"ERROR": "error", "WARN": "warn", "DEBUG": "debug"}.get(severity, "info"),
            # The raw event, as the identity pack's pipeline expects (it maps it to
            # OCSF and rewrites msg); the fields below work without the pack.
            "msg": json.dumps(e, separators=(",", ":"), default=str),
            "user_id": _get(e, "actor.alternateId") or "",
            "src_ip": _get(e, "client.ipAddress") or "",
            "attrs": {"source": "okta", "event_type": e.get("eventType"), "outcome": outcome or None,
                      "outcome_reason": _get(e, "outcome.reason"), "uuid": e.get("uuid"),
                      "country": _get(e, "client.geographicalContext.country"),
                      "user_agent": _get(e, "client.userAgent.rawUserAgent"),
                      "display_message": e.get("displayMessage")},
        }


class GitHubAudit(Connector):
    """GitHub organization audit log (/orgs/{org}/audit-log), oldest first
    from the last event seen. Needs GitHub Enterprise Cloud and a token with
    read:audit_log."""

    kind, title, service = "github_audit", "GitHub audit log", "github"
    description = "Repository, member, permission and settings changes in a GitHub organization."
    fields = [
        Field_("org", "Organization"),
        Field_("token", "Token", secret=True, help="A token with read:audit_log."),
        Field_("api_url", "API URL", required=False, default="https://api.github.com",
               help="For GitHub Enterprise Server: https://HOST/api/v3"),
        Field_("start_days", "Days of history on first run", required=False, default=1),
    ]

    async def fetch(self, ctx: Context, checkpoint: Dict[str, Any]) -> Page:
        api = _https_base(ctx.config.get("api_url") or "https://api.github.com", "API URL")
        after_ms = checkpoint.get("after_ms")
        if after_ms is None:
            after_ms = int((ctx.now - timedelta(days=float(ctx.config.get("start_days") or 1))).timestamp() * 1000)
        seen = set(checkpoint.get("seen") or [])
        since = datetime.fromtimestamp(after_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        url = checkpoint.get("next") or f"{api}/orgs/{ctx.config['org']}/audit-log"
        params = None if checkpoint.get("next") else {"phrase": f"created:>={since}", "order": "asc",
                                                      "per_page": 100, "include": "all"}
        items, response = await get_json(ctx, url, params=params, headers={
            "Authorization": f"Bearer {ctx.secrets['token']}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"})
        if not isinstance(items, list):
            raise ConnectorError("GitHub returned something other than a list of events")
        # The search is by second: events at the boundary come back again.
        fresh = [e for e in items if e.get("_document_id") not in seen]
        newest = max([int(e.get("@timestamp") or 0) for e in items] + [after_ms])
        boundary = [e.get("_document_id") for e in items if int(e.get("@timestamp") or 0) == newest]
        following = next_link(response)
        checkpoint = {"after_ms": newest, "seen": boundary if newest != after_ms else sorted(seen | set(boundary)),
                      **({"next": following} if following else {})}
        return Page([self.event(e) for e in fresh], checkpoint, more=bool(following))

    @staticmethod
    def event(e: Dict[str, Any]) -> Dict[str, Any]:
        ts = datetime.fromtimestamp(int(e.get("@timestamp") or 0) / 1000, tz=timezone.utc).isoformat()
        return {
            "ts": ts, "service": "github", "host": "github", "level": "info",
            "msg": json.dumps(e, separators=(",", ":"), default=str),  # for the github pack
            "user_id": e.get("actor") or "", "src_ip": e.get("actor_ip") or "",
            "attrs": {"source": "github_audit", "action": e.get("action"), "org": e.get("org"),
                      "repo": e.get("repo"), "country": _get(e, "actor_location.country_code"),
                      "summary": f"{e.get('action', 'audit')} by {e.get('actor', 'unknown')}"
                                 + (f" on {e['repo']}" if e.get("repo") else "")},
        }


class HttpJson(Connector):
    """Any JSON API that returns a list of events and accepts a 'newer than'
    parameter: Logforge asks for events after the newest it has stored."""

    kind, title, service = "http_json", "JSON API", "http_json"
    description = "Poll any HTTPS API that returns a JSON list of events and filters by time."
    fields = [
        Field_("url", "URL", help="https://… ; events newer than the checkpoint are requested"),
        Field_("items_path", "Path to the list", required=False, default="",
               help="Dotted path to the array in the response, empty if the response is the array."),
        Field_("time_field", "Time field", help="Dotted path to each event's timestamp (ISO 8601)."),
        Field_("since_param", "'Newer than' parameter", default="since"),
        Field_("message_field", "Message field", required=False, default="message"),
        Field_("service", "Stored as service", required=False, default="http_json"),
        Field_("auth_header", "Authorization header", secret=True, required=False,
               help="Sent as-is, e.g. 'Bearer …'."),
        Field_("start_days", "Days of history on first run", required=False, default=1),
    ]

    def validate(self, config: Dict[str, Any], secrets: Dict[str, str]) -> None:
        super().validate(config, secrets)
        url = urlparse(config.get("url") or "")
        if url.scheme not in ("https", "http") or not url.hostname:
            raise ValueError("JSON API: the URL must be http(s)://host/…")

    async def fetch(self, ctx: Context, checkpoint: Dict[str, Any]) -> Page:
        c = ctx.config
        since = checkpoint.get("since") or _iso(ctx.now - timedelta(days=float(c.get("start_days") or 1)))
        headers = {"Accept": "application/json"}
        if ctx.secrets.get("auth_header"):
            headers["Authorization"] = ctx.secrets["auth_header"]
        body, _ = await get_json(ctx, c["url"], headers=headers, params={c.get("since_param") or "since": since})
        items = _get(body, c.get("items_path") or "") if c.get("items_path") else body
        if not isinstance(items, list):
            raise ConnectorError(f"no list at {c.get('items_path') or 'the top level'} of the response")
        seen = set(checkpoint.get("seen") or [])
        events: List[Dict[str, Any]] = []
        newest, at_newest = since, set(seen)
        for item in items:
            ts = str(_get(item, c["time_field"]) or "")
            key = f"{ts}|{hash_item(item)}"
            if not ts or ts < since or key in seen:
                continue
            if ts > newest:
                newest, at_newest = ts, set()
            if ts == newest:
                at_newest.add(key)
            events.append({"ts": ts, "service": c.get("service") or "http_json", "host": urlparse(c["url"]).hostname,
                           "level": "info", "msg": str(_get(item, c.get("message_field") or "message") or "event"),
                           "attrs": {"source": "http_json", **(item if isinstance(item, dict) else {"value": item})}})
        return Page(events, {"since": newest, "seen": sorted(at_newest)[-500:]}, more=False)


def hash_item(item: Any) -> str:
    import hashlib
    import json

    return hashlib.sha256(json.dumps(item, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _all() -> Dict[str, Connector]:
    from .aws import CloudTrail
    from .aws_sqs import S3Sqs
    from .gcp import PubSub
    from .identity import EntraId, GoogleWorkspace
    from .m365 import Microsoft365

    return {c.kind: c for c in (OktaSystemLog(), EntraId(), GoogleWorkspace(), Microsoft365(), CloudTrail(), S3Sqs(), PubSub(), GitHubAudit(), HttpJson())}


CONNECTORS: Dict[str, Connector] = _all()


def get(kind: str) -> Optional[Connector]:
    return CONNECTORS.get(kind)
