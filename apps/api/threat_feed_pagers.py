"""
Threat feeds that page (enterprise plan 3.4, docs/threat-intel.md#taxii-opencti-and-misp).

The other feed kinds are one request and one payload. These sources hand out
indicators page by page and are read incrementally: each run asks for what
was added since the last one, and the cursor is kept in the feed's options
(`options.cursor`), saved with the run.

- **taxii**: a TAXII 2.1 collection's objects endpoint
  (`https://server/api-root/collections/<id>/objects/`). Pages with `limit`
  and `next` while the envelope says `more`; `added_after` is the cursor.
  Commercial feeds (Mandiant, Recorded Future, Anomali ...) and MISP and
  OpenCTI themselves publish TAXII collections.
- **opencti**: an OpenCTI platform's GraphQL API (`https://host/graphql`):
  STIX indicators updated since the cursor, 500 at a time, with the score,
  labels and validity OpenCTI keeps.
- **misp_sync**: a MISP instance's `/attributes/restSearch`: attributes with
  to_ids, published or updated since the cursor (`timestamp`), page by page,
  with event and attribute tags. Warning-list hits are skipped
  (`enforceWarninglist`).

A run reads at most MAX_PAGES pages; the rest come on the next run (the
cursor only moves past what was read). Each cursor starts CURSOR_OVERLAP
early, so an object added while a run was reading is not lost; repeats are
merged.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

from threat_feeds import FeedParseError, dedupe, parse_feed
from threat_intel import Indicator

PAGED = ("taxii", "opencti", "misp_sync")
MAX_PAGES = 50
PAGE_SIZE = 500
CURSOR_OVERLAP = timedelta(minutes=5)
TAXII_MEDIA = "application/taxii+json;version=2.1"

Fetch = Callable[[Dict[str, Any]], Awaitable[Tuple[int, str]]]

_OPENCTI_QUERY = """
query Indicators($first: Int!, $after: ID, $filters: FilterGroup) {
  indicators(first: $first, after: $after, orderBy: updated_at, orderMode: asc, filters: $filters) {
    edges { node { id pattern pattern_type valid_until confidence x_opencti_score name updated_at
                   objectLabel { value } } }
    pageInfo { hasNextPage endCursor }
  }
}
""".strip()


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z"


def _parse_time(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _with_query(url: str, params: Dict[str, Any]) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    query.update({k: v for k, v in params.items() if v not in (None, "")})
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _json(text: str, what: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise FeedParseError(f"{what} did not return JSON ({e})")


async def _get(fetch: Fetch, request: Dict[str, Any], what: str) -> Any:
    status, text = await fetch(request)
    if status != 200:
        raise ValueError(f"HTTP {status} from {what}")
    return _json(text, what)


async def _taxii(feed, headers, fetch, since: Optional[datetime], source: str) -> Tuple[List[Indicator], bool]:
    headers = {**headers, "Accept": TAXII_MEDIA}
    found: List[Indicator] = []
    next_token: Optional[str] = None
    for _ in range(MAX_PAGES):
        params = {"limit": PAGE_SIZE, "added_after": _iso(since) if since else None, "next": next_token,
                  "match[type]": "indicator"}
        envelope = await _get(fetch, {"method": "GET", "url": _with_query(feed.url, params), "headers": headers},
                              "the TAXII server")
        if not isinstance(envelope, dict):
            raise FeedParseError("a TAXII envelope is a JSON object")
        found += parse_feed("stix", json.dumps({"objects": envelope.get("objects") or []}), source,
                            feed.confidence, feed.options)
        if not envelope.get("more"):
            return found, True
        next_token = envelope.get("next")
        if not next_token:  # more, but no way to ask for it
            return found, True
    return found, False


async def _opencti(feed, headers, fetch, since: Optional[datetime], source: str
                   ) -> Tuple[List[Indicator], bool, Optional[datetime]]:
    found: List[Indicator] = []
    after = None
    latest = since
    filters = None
    if since:
        filters = {"mode": "and", "filterGroups": [],
                   "filters": [{"key": "updated_at", "values": [_iso(since)], "operator": "gt"}]}
    for _ in range(MAX_PAGES):
        body = {"query": _OPENCTI_QUERY, "variables": {"first": PAGE_SIZE, "after": after, "filters": filters}}
        data = await _get(fetch, {"method": "POST", "url": feed.url, "headers": headers, "json": body},
                          "the OpenCTI API")
        if data.get("errors"):
            raise FeedParseError(f"OpenCTI: {data['errors'][0].get('message', 'error')}")
        page = ((data.get("data") or {}).get("indicators") or {})
        objects = []
        for edge in page.get("edges") or []:
            node = edge.get("node") or {}
            updated = _parse_time(node.get("updated_at"))
            if updated and (latest is None or updated > latest):
                latest = updated
            score = node.get("x_opencti_score")
            objects.append({"type": "indicator", "pattern": node.get("pattern"),
                            "pattern_type": node.get("pattern_type") or "stix", "valid_until": node.get("valid_until"),
                            "confidence": score if isinstance(score, int) else node.get("confidence", feed.confidence),
                            "name": node.get("name") or "",
                            "labels": [label.get("value") for label in node.get("objectLabel") or [] if label.get("value")]})
        found += parse_feed("stix", json.dumps({"objects": objects}), source, feed.confidence, feed.options)
        info = page.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return found, True, latest
        after = info.get("endCursor")
    return found, False, latest


async def _misp_sync(feed, headers, fetch, since: Optional[datetime], source: str) -> Tuple[List[Indicator], bool]:
    found: List[Indicator] = []
    for page in range(1, MAX_PAGES + 1):
        body = {"returnFormat": "json", "to_ids": True, "page": page, "limit": PAGE_SIZE, "includeEventTags": True,
                "enforceWarninglist": True, "deleted": False}
        if since:
            body["timestamp"] = int(since.timestamp())
        data = await _get(fetch, {"method": "POST", "url": feed.url, "headers": headers, "json": body},
                          "the MISP server")
        attributes = (data.get("response") or {}).get("Attribute") if isinstance(data, dict) else None
        if attributes is None:
            raise FeedParseError("a MISP restSearch response has response.Attribute")
        for row in attributes:  # event tags count as the attribute's own
            row["Tag"] = list(row.get("Tag") or []) + list((row.get("Event") or {}).get("Tag") or [])
        found += parse_feed("misp", json.dumps({"response": {"Attribute": attributes}}), source, feed.confidence,
                            feed.options)
        if len(attributes) < PAGE_SIZE:
            return found, True
    return found, False


async def collect(feed, headers: Dict[str, str], fetch: Fetch, now: datetime) -> List[Indicator]:
    """Everything added since the feed's cursor; moves the cursor (feed.options['cursor']) when the source has
    been read to the end, so an unfinished run is read again from the same place next time."""
    options = dict(feed.options or {})
    since = _parse_time(options.get("cursor"))
    source = feed.name
    if feed.kind == "taxii":
        indicators, complete = await _taxii(feed, headers, fetch, since, source)
        new_cursor = now - CURSOR_OVERLAP
    elif feed.kind == "opencti":
        headers = {**headers, "Content-Type": "application/json"}
        indicators, complete, latest = await _opencti(feed, headers, fetch, since, source)
        new_cursor = (latest - CURSOR_OVERLAP) if latest else since
        complete = complete or latest is not None  # OpenCTI pages in updated order: resume after the last one
    elif feed.kind == "misp_sync":
        headers = {**headers, "Content-Type": "application/json"}
        indicators, complete = await _misp_sync(feed, headers, fetch, since, source)
        new_cursor = now - CURSOR_OVERLAP
    else:
        raise FeedParseError(f"{feed.kind} is not a paged feed")
    if complete and new_cursor:
        options["cursor"] = _iso(new_cursor)
    options["last_pages_complete"] = complete
    feed.options = options
    return dedupe(indicators)
