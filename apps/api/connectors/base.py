"""
Pull connectors (enterprise plan 2.1): the contract every connector meets,
and the HTTP helper they share.

A connector fetches one page at a time from where its checkpoint says it
stopped, and returns the events, the checkpoint after them, and whether
more pages are waiting. The runner (connectors/runner.py) queues the
events for ingest and saves the checkpoint only once the broker holds
them, so a crash between the two re-reads a page (at least once) rather
than skipping one.
"""

from __future__ import annotations

import email.utils
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx


class ConnectorError(RuntimeError):
    """A run failed; `retry_after` (seconds) when the source said when to come back."""

    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class Page:
    events: List[Dict[str, Any]]           # LogEntry-shaped dicts
    checkpoint: Dict[str, Any]
    more: bool = False
    # Called once the broker holds the events, for sources that are told what
    # was read rather than remembering it (an SQS queue deletes its messages).
    ack: Optional[Callable[[], Awaitable[None]]] = None


@dataclass
class Field_:
    name: str
    label: str
    secret: bool = False
    required: bool = True
    default: Any = None
    help: str = ""


@dataclass
class Context:
    config: Dict[str, Any]
    secrets: Dict[str, str]
    http: httpx.AsyncClient
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class Connector:
    kind: str = ""
    title: str = ""
    description: str = ""
    fields: List[Field_] = []
    service: str = ""                       # the `service` its events are stored under

    def validate(self, config: Dict[str, Any], secrets: Dict[str, str]) -> None:
        missing = [f.label for f in self.fields
                   if f.required and not (secrets if f.secret else config).get(f.name)]
        if missing:
            raise ValueError(f"{self.title}: missing {', '.join(missing)}")

    async def fetch(self, ctx: Context, checkpoint: Dict[str, Any]) -> Page:  # pragma: no cover
        raise NotImplementedError

    def describe(self) -> Dict[str, Any]:
        return {"kind": self.kind, "title": self.title, "description": self.description, "service": self.service,
                "fields": [{"name": f.name, "label": f.label, "secret": f.secret, "required": f.required,
                            "default": f.default, "help": f.help} for f in self.fields]}


def _get(obj: Any, path: str) -> Any:
    for part in [p for p in (path or "").split(".") if p]:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


def _retry_after(response: httpx.Response) -> Optional[float]:
    value = response.headers.get("Retry-After")
    if value:
        if value.isdigit():
            return float(value)
        try:
            return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError):
            pass
    reset = response.headers.get("X-Rate-Limit-Reset") or response.headers.get("X-RateLimit-Reset")
    if reset and reset.isdigit():  # epoch seconds (Okta, GitHub)
        return max(0.0, int(reset) - time.time())
    return None


async def get_json(ctx: Context, url: str, *, headers: Optional[Dict[str, str]] = None,
                   params: Optional[Dict[str, Any]] = None) -> Tuple[Any, httpx.Response]:
    """GET a JSON document. 429 and 5xx raise ConnectorError with the source's
    retry hint (the runner backs off); other errors say what the source said.

    Every URL, including `next` links a source hands back, is checked first:
    connectors may not reach private, loopback or link-local addresses (the
    tenant chose the URL; this would otherwise reach ClickHouse or a cloud
    metadata service) unless LOGFORGE_ALLOW_PRIVATE_INTEGRATIONS=true.
    Redirects aren't followed."""
    import asyncio

    from integrations.actions import ActionError, check_url

    try:
        await asyncio.to_thread(check_url, url)
    except ActionError as e:
        raise ConnectorError(str(e).replace("integrations", "connectors")) from None
    try:
        response = await ctx.http.get(url, headers=headers, params=params, timeout=30)
    except httpx.HTTPError as e:
        raise ConnectorError(f"{type(e).__name__} reaching {httpx.URL(url).host}: {e}") from None
    if response.status_code == 429 or response.status_code >= 500:
        raise ConnectorError(f"HTTP {response.status_code} from {response.url.host}", _retry_after(response))
    if response.status_code >= 400:
        raise ConnectorError(f"HTTP {response.status_code} from {response.url.host}: {response.text[:200]}")
    try:
        return response.json(), response
    except ValueError:
        raise ConnectorError(f"{response.url.host} did not return JSON") from None


def next_link(response: httpx.Response) -> Optional[str]:
    """The rel="next" URL of an RFC 8288 Link header (Okta, GitHub)."""
    for part in response.headers.get("Link", "").split(","):
        match = re.match(r'\s*<([^>]+)>\s*;\s*rel="?next"?', part)
        if match:
            return match.group(1)
    return None


async def _post(ctx: Context, url: str, **kwargs) -> httpx.Response:
    """POST with get_json's URL check; 429 and 5xx raise with the retry hint."""
    import asyncio

    from integrations.actions import ActionError, check_url

    try:
        await asyncio.to_thread(check_url, url)
    except ActionError as e:
        raise ConnectorError(str(e).replace("integrations", "connectors")) from None
    try:
        response = await ctx.http.post(url, timeout=30, **kwargs)
    except httpx.HTTPError as e:
        raise ConnectorError(f"{type(e).__name__} reaching {httpx.URL(url).host}: {e}") from None
    if response.status_code == 429 or response.status_code >= 500:
        raise ConnectorError(f"HTTP {response.status_code} from {response.url.host}", _retry_after(response))
    return response


async def post_form(ctx: Context, url: str, data: Dict[str, str]) -> Any:
    """POST a form (OAuth token endpoints), with get_json's URL check and errors."""
    response = await _post(ctx, url, data=data)
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code >= 400:
        reason = body.get("error_description") or body.get("error") or response.text[:200]
        raise ConnectorError(f"sign-in to {response.url.host} refused (HTTP {response.status_code}): {reason}")
    return body
