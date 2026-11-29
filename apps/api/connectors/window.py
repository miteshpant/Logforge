"""
Paged, time-windowed reading shared by connectors whose APIs filter by
"newer than" and hand back a next-page token (Microsoft Graph, Google
Reports): within a run, follow the pages; once the last page is read,
move the window's start to the newest event seen. Events at exactly the
start come back on the next query, so their ids are kept and skipped.
Timestamps are compared as times, never as text ("…00Z" sorts after
"…00.123Z" as text).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

MAX_SEEN = 1000


def parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    text = str(value).strip().replace("Z", "+00:00")
    if "." in text:  # Python wants at most 6 fractional digits (Graph sends 7)
        head, _, rest = text.partition(".")
        digits = "".join(c for c in rest if c.isdigit())
        tz = rest[len(digits):]
        text = f"{head}.{digits[:6]}{tz}"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fmt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def step(state: Dict[str, Any], items: Iterable[Any], ts_of: Callable[[Any], Any], id_of: Callable[[Any], str],
         next_token: Optional[str]) -> Tuple[List[Any], Dict[str, Any]]:
    """Filter one page against the window and return (new items, the window after the page)."""
    since = parse_ts(state["since"])
    high = parse_ts(state.get("high")) or since
    seen = set(state.get("seen") or [])
    high_seen = set(state.get("high_seen") or [])
    fresh = []
    for item in items:
        ts, key = parse_ts(ts_of(item)), str(id_of(item))
        if ts is None or ts < since or (ts == since and key in seen):
            continue
        fresh.append(item)
        if ts > high:
            high, high_seen = ts, {key}
        elif ts == high:
            high_seen.add(key)
    if next_token:
        return fresh, {"since": fmt(since), "seen": sorted(seen), "high": fmt(high), "high_seen": sorted(high_seen),
                       "next": next_token}
    done_seen = high_seen | (seen if high == since else set())
    return fresh, {"since": fmt(high), "seen": sorted(done_seen)[-MAX_SEEN:]}
