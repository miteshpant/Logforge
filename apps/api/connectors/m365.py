"""
Microsoft 365 unified audit log (enterprise plan 2.2), through the Office 365
Management Activity API: Exchange, SharePoint and OneDrive, Teams, Entra ID
and DLP activity, one stream per content type.

The API doesn't return events directly. A subscription per content type
(started on the first run) makes Microsoft publish *content blobs*; listing
`subscriptions/content` for a time range (at most 24 hours, within the last
7 days) returns the blobs created in it, and each blob is a JSON array of
audit records. Per content type, the checkpoint keeps the start of the range
being read and the ids of the blobs already ingested in it, so each blob is
ingested once even when listing it again. A blob's `contentCreated` is when
it became available, so the range only moves past times no new blob can
appear in: its end once that is LAG behind now, otherwise the newest blob
read.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, Dict, List, Optional

from . import window
from .base import Connector, ConnectorError, Context, Field_, Page, _post, get_json, post_form

CONTENT_TYPES = ["Audit.AzureActiveDirectory", "Audit.Exchange", "Audit.SharePoint", "Audit.General", "DLP.All"]
DEFAULT_TYPES = CONTENT_TYPES[:4]
BLOBS_PER_FETCH = 10          # per content type; the runner fetches again while `more`
MAX_LIST_PAGES = 20
LAG = timedelta(minutes=15)   # blobs for the last minutes can still be listed late
RANGE = timedelta(hours=24)   # the API's longest listing range


def _hosts(config: Dict[str, Any]) -> Dict[str, str]:
    """Commercial cloud by default; GCC High and DoD have their own hosts."""
    cloud = (config.get("cloud") or "commercial").lower()
    if cloud == "gcc_high":
        return {"api": "https://manage.office365.us", "login": "https://login.microsoftonline.us"}
    if cloud == "dod":
        return {"api": "https://manage.protection.apps.mil", "login": "https://login.microsoftonline.us"}
    if cloud == "gcc":
        return {"api": "https://manage-gcc.office.com", "login": "https://login.microsoftonline.com"}
    return {"api": "https://manage.office.com", "login": "https://login.microsoftonline.com"}


def _ip(value: Any) -> str:
    """ClientIP comes as 1.2.3.4, 1.2.3.4:port, [v6]:port or v6."""
    text = str(value or "").strip()
    if text.startswith("["):
        return text[1:text.index("]")] if "]" in text else text.strip("[]")
    if text.count(":") == 1:
        return text.split(":")[0]
    return text


class Microsoft365(Connector):
    kind, title, service = "m365_audit", "Microsoft 365 audit log", "m365"
    description = ("Exchange, SharePoint/OneDrive, Teams, Entra ID and DLP activity from the Microsoft 365 "
                   "unified audit log (Office 365 Management Activity API).")
    fields = [
        Field_("directory_id", "Directory (tenant) ID"),
        Field_("client_id", "Application (client) ID"),
        Field_("client_secret", "Client secret", secret=True,
               help="An app registration with the Office 365 Management APIs permission ActivityFeed.Read "
                    "(and ActivityFeed.ReadDlp for DLP.All), admin-consented. Auditing must be on in Purview."),
        Field_("content_types", "Content types", required=False, default=",".join(DEFAULT_TYPES),
               help=", ".join(CONTENT_TYPES)),
        Field_("cloud", "Cloud", required=False, default="commercial", help="commercial, gcc, gcc_high or dod"),
        Field_("start_days", "Days of history on first run (at most 7)", required=False, default=1),
    ]

    def validate(self, config, secrets) -> None:
        super().validate(config, secrets)
        self.content_types(config)
        if (config.get("cloud") or "commercial").lower() not in ("commercial", "gcc", "gcc_high", "dod"):
            raise ValueError("Microsoft 365: cloud must be commercial, gcc, gcc_high or dod")

    @staticmethod
    def content_types(config: Dict[str, Any]) -> List[str]:
        names = [s.strip() for s in str(config.get("content_types") or "").split(",") if s.strip()] or DEFAULT_TYPES
        unknown = [s for s in names if s not in CONTENT_TYPES]
        if unknown:
            raise ConnectorError(f"unknown content type(s) {unknown}; choose from {CONTENT_TYPES}")
        return names

    async def token(self, ctx: Context, hosts: Dict[str, str]) -> str:
        body = await post_form(ctx, f"{hosts['login']}/{ctx.config['directory_id']}/oauth2/v2.0/token", {
            "grant_type": "client_credentials", "client_id": ctx.config["client_id"],
            "client_secret": ctx.secrets["client_secret"], "scope": f"{hosts['api']}/.default"})
        if not body.get("access_token"):
            raise ConnectorError("Microsoft didn't return an access token")
        return body["access_token"]

    async def subscribe(self, ctx: Context, feed: str, headers: Dict[str, str], content_type: str) -> None:
        response = await _post(ctx, f"{feed}/subscriptions/start", params={"contentType": content_type},
                               headers=headers)
        if response.status_code < 400:
            return
        text = response.text
        if "AF20024" in text or "already enabled" in text.lower():  # started before: fine
            return
        raise ConnectorError(f"starting the {content_type} subscription failed (HTTP {response.status_code}): "
                             f"{text[:200]}")

    async def fetch(self, ctx: Context, checkpoint: Dict[str, Any]) -> Page:
        hosts = _hosts(ctx.config)
        feed = f"{hosts['api']}/api/v1.0/{ctx.config['directory_id']}/activity/feed"
        headers = {"Authorization": f"Bearer {await self.token(ctx, hosts)}"}
        oldest = ctx.now - timedelta(days=7) + timedelta(minutes=5)
        start_days = min(float(ctx.config.get("start_days") or 1), 7)
        events: List[Dict[str, Any]] = []
        out, more = dict(checkpoint), False
        for content_type in self.content_types(ctx.config):
            state = dict(checkpoint.get(content_type) or {})
            if not state.get("subscribed"):
                await self.subscribe(ctx, feed, headers, content_type)
                state = {"subscribed": True, "since": window.fmt(ctx.now - timedelta(days=start_days)), "done": []}
            since = max(window.parse_ts(state["since"]) or oldest, oldest)  # older than 7 days can't be listed
            end = min(since + RANGE, ctx.now)
            blobs = await self.list_content(ctx, feed, headers, content_type, since, end)
            done = set(state.get("done") or [])
            todo = sorted((b for b in blobs if b.get("contentId") not in done),
                          key=lambda b: window.parse_ts(b.get("contentCreated")) or since)
            for blob in todo[:BLOBS_PER_FETCH]:
                records = await self.read_blob(ctx, hosts, headers, blob)
                events += [self.event(r) for r in records if isinstance(r, dict)]
                done.add(blob["contentId"])
            if len(todo) > BLOBS_PER_FETCH:
                more = True
                state["since"], state["done"] = window.fmt(since), sorted(done)
            else:
                newest = max((window.parse_ts(b.get("contentCreated")) for b in blobs
                              if window.parse_ts(b.get("contentCreated"))), default=since)
                moved = end if end <= ctx.now - LAG else max(since, newest)
                state["since"] = window.fmt(moved)
                state["done"] = sorted(b["contentId"] for b in blobs if b.get("contentId") in done
                                       and (window.parse_ts(b.get("contentCreated")) or since) >= moved)
                more = more or end < ctx.now  # still catching up: the next range is waiting
            out[content_type] = state
        return Page(events, out, more)

    async def list_content(self, ctx, feed, headers, content_type, since, end) -> List[Dict[str, Any]]:
        url: Optional[str] = f"{feed}/subscriptions/content"
        params: Optional[Dict[str, Any]] = {"contentType": content_type, "startTime": window.fmt(since)[:19],
                                            "endTime": window.fmt(end)[:19]}
        blobs: List[Dict[str, Any]] = []
        for _ in range(MAX_LIST_PAGES):
            if not url:
                break
            if not url.startswith(feed + "/"):
                raise ConnectorError("the Management Activity API returned a next page on another host")
            body, response = await get_json(ctx, url, headers=headers, params=params)
            if not isinstance(body, list):
                raise ConnectorError(f"{content_type}: listing content didn't return a list")
            blobs += [b for b in body if isinstance(b, dict) and b.get("contentId") and b.get("contentUri")]
            url, params = response.headers.get("NextPageUri"), None
        return blobs

    async def read_blob(self, ctx, hosts, headers, blob) -> List[Any]:
        uri = blob["contentUri"]
        if not uri.startswith(hosts["api"] + "/"):
            raise ConnectorError("a content blob is on another host")
        body, _ = await get_json(ctx, uri, headers=headers)
        if not isinstance(body, list):
            raise ConnectorError("a content blob isn't a list of records")
        return body

    @staticmethod
    def event(r: Dict[str, Any]) -> Dict[str, Any]:
        ts = r.get("CreationTime") or ""
        if ts and not ts.endswith("Z") and "+" not in ts[10:]:
            ts += "Z"  # the API's times are UTC without a zone
        status = str(r.get("ResultStatus") or "")
        failed = status.lower() in ("failed", "failure", "false", "partiallysucceeded")
        user = str(r.get("UserId") or "")
        operation = r.get("Operation") or "activity"
        target = r.get("ObjectId") or r.get("MailboxOwnerUPN") or ""
        return {
            "ts": ts, "service": "m365", "host": f"m365-{(r.get('Workload') or 'unknown').lower()}",
            "level": "warn" if failed else "info",
            "msg": json.dumps(r, separators=(",", ":"), default=str),  # the raw record, for the m365 pack
            "user_id": user if "@" in user else "", "src_ip": _ip(r.get("ClientIP") or r.get("ActorIpAddress")),
            "attrs": {"source": "m365", "workload": r.get("Workload"), "operation": operation,
                      "record_type": r.get("RecordType"), "result_status": status or None,
                      "organization_id": r.get("OrganizationId"), "record_id": r.get("Id"),
                      "summary": f"{operation} by {user or 'unknown'}" + (f" on {target}" if target else "")
                                 + (f" ({status})" if failed else "")},
        }
