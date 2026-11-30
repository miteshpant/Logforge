"""
Detection lifecycle (enterprise plan 3.2, migration 048, docs/detection-lifecycle.md).

    draft -> testing -> staged -> enabled        (and back; any -> disabled)

- testing: the rule's fixtures pass the same gate as a new or synced rule
  (detection_as_code._gate).
- staged: a backtest of the rule ran in the last BACKTEST_DAYS days. A
  staged rule runs on live events, but what it matches is counted per day
  (rule_staged_matches_mt), not raised as an alert: its real noise is seen
  before anyone is paged.
- enabled: it alerts. Leaving draft needs an owner.
- draft, testing, disabled: the rule raises nothing.

Every change (and every backtest) is appended to rule_lifecycle_mt with who
made it, so a rule's history is its rows. A rule with no rows is enabled,
which is how every rule behaved before.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

STAGES = ("draft", "testing", "staged", "enabled", "disabled")
TRANSITIONS = {
    "draft": {"testing", "disabled"},
    "testing": {"draft", "staged", "disabled"},
    "staged": {"testing", "enabled", "disabled"},
    "enabled": {"staged", "disabled"},
    "disabled": {"draft", "testing"},
}
BACKTEST_DAYS = 7
CACHE_SECONDS = 30
COLUMNS = ["customer_id", "rule_id", "stage", "action", "owner", "review_by", "note", "evidence", "changed_by",
           "changed_at"]


class LifecycleError(ValueError):
    """A transition that isn't allowed, or whose gate failed."""


def _row(r) -> Dict[str, Any]:
    out = dict(zip(COLUMNS, r))
    out["evidence"] = json.loads(out["evidence"] or "{}")
    for k in ("changed_at",):
        v = out[k]
        out[k] = (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).isoformat() if v else None
    out["review_by"] = out["review_by"].isoformat() if out["review_by"] else None
    return out


class LifecycleStore:
    def __init__(self, client):
        self.client = client

    def history(self, tenant_id: str, rule_id: str) -> List[Dict[str, Any]]:
        rows = self.client.query(
            f"SELECT {', '.join(COLUMNS)} FROM rule_lifecycle_mt WHERE customer_id = {{t:String}} "
            "AND rule_id = {r:String} ORDER BY changed_at", parameters={"t": tenant_id, "r": rule_id}).result_rows
        return [_row(r) for r in rows]

    def current(self, tenant_id: str, rule_id: str) -> Optional[Dict[str, Any]]:
        history = self.history(tenant_id, rule_id)
        return history[-1] if history else None

    def all_current(self, tenant_id: str) -> Dict[str, Dict[str, Any]]:
        rows = self.client.query(
            "SELECT " + ", ".join(f"argMax({c}, changed_at)" if c not in ("customer_id", "rule_id") else c
                                  for c in COLUMNS)
            + " FROM rule_lifecycle_mt WHERE customer_id = {t:String} GROUP BY customer_id, rule_id",
            parameters={"t": tenant_id}).result_rows
        return {r[1]: _row(r) for r in rows}

    def record(self, tenant_id: str, rule_id: str, stage: str, action: str, user: str, owner: str = "",
               review_by: Optional[date] = None, note: str = "", evidence: Optional[Dict[str, Any]] = None) -> None:
        self.client.insert("rule_lifecycle_mt", [[tenant_id, rule_id, stage, action, owner or "", review_by,
                                                  note or "", json.dumps(evidence or {}, default=str), user or "",
                                                  datetime.now(timezone.utc)]], column_names=COLUMNS)
        _cache.pop(tenant_id, None)

    def staged_matches(self, tenant_id: str, days: int = 14) -> Dict[str, Dict[str, Any]]:
        rows = self.client.query(
            "SELECT rule_id, sum(m), max(lm), groupArray((toString(day), m)) FROM ("
            "SELECT rule_id, day, sum(matches) AS m, max(last_match) AS lm FROM rule_staged_matches_mt "
            "WHERE customer_id = {t:String} AND day >= today() - {d:UInt32} GROUP BY rule_id, day ORDER BY day) "
            "GROUP BY rule_id", parameters={"t": tenant_id, "d": days}).result_rows
        return {r[0]: {"matches": int(r[1]), "last_match": r[2].isoformat() if r[2] else None,
                       "per_day": [{"day": d, "matches": int(m)} for d, m in r[3]]} for r in rows}

    def add_staged(self, counts: Dict[Tuple[str, str], Tuple[int, datetime]]) -> None:
        if not counts:
            return
        today = datetime.now(timezone.utc).date()
        self.client.insert("rule_staged_matches_mt",
                           [[t, r, today, n, last] for (t, r), (n, last) in counts.items()],
                           column_names=["customer_id", "rule_id", "day", "matches", "last_match"])


def transition(store: LifecycleStore, tenant_id: str, rule_id: str, to: str, user: str, *,
               rule_document: Optional[Callable[[], Optional[Dict[str, Any]]]] = None, owner: Optional[str] = None,
               review_by: Optional[date] = None, note: str = "") -> Dict[str, Any]:
    """Move a rule to `to`, after checking the move is allowed and its gate passes."""
    if to not in STAGES:
        raise LifecycleError(f"stage must be one of {', '.join(STAGES)}")
    history = store.history(tenant_id, rule_id)
    now_row = history[-1] if history else None
    current = now_row["stage"] if now_row else "enabled"
    if to == current:
        raise LifecycleError(f"{rule_id} is already {to}")
    if to not in TRANSITIONS[current]:
        raise LifecycleError(f"{rule_id} can't go from {current} to {to} (allowed: "
                             f"{', '.join(sorted(TRANSITIONS[current]))})")
    owner = owner if owner is not None else (now_row or {}).get("owner", "")
    if to in ("testing", "staged", "enabled") and not owner:
        raise LifecycleError("a rule needs an owner before it is tested, staged or enabled")
    evidence: Dict[str, Any] = {}
    if to == "testing":
        document = rule_document() if rule_document else None
        if not document:
            raise LifecycleError(f"{rule_id}: no rule document to test")
        from detection_as_code import _gate

        _, rejected = _gate(tenant_id, [document])
        if rejected:
            raise LifecycleError(f"fixtures failed: {rejected[0]['reason']}")
        evidence["fixtures"] = "passed"
    if to == "staged":
        since = datetime.now(timezone.utc) - timedelta(days=BACKTEST_DAYS)
        backtests = [h for h in history if h["action"] == "backtest"
                     and datetime.fromisoformat(h["changed_at"]) >= since]
        if not backtests:
            raise LifecycleError(f"backtest the rule first (one in the last {BACKTEST_DAYS} days)")
        evidence["backtest"] = backtests[-1]["evidence"]
    review = review_by if review_by is not None else (
        date.fromisoformat(now_row["review_by"]) if now_row and now_row.get("review_by") else None)
    store.record(tenant_id, rule_id, to, "transition", user, owner, review, note, evidence)
    return {"rule_id": rule_id, "from": current, "to": to, "owner": owner, "evidence": evidence}


def record_backtest(store: LifecycleStore, tenant_id: str, rule_id: str, user: str, result: Dict[str, Any]) -> None:
    """A backtest is evidence for staging; kept in the rule's history."""
    current = store.current(tenant_id, rule_id)
    # run_backtest's result: `alerts` is the sample list; the count is alerts_total.
    summary = {k: result.get(k) for k in ("alerts_total", "alerts_suppressed", "events_scanned", "start", "end")
               if k in result}
    store.record(tenant_id, rule_id, (current or {}).get("stage", "enabled"), "backtest", user,
                 (current or {}).get("owner", ""),
                 date.fromisoformat(current["review_by"]) if current and current.get("review_by") else None,
                 "", summary)


# -- the runtime's view: what to do with a match -----------------------------------

_cache: Dict[str, Tuple[float, Dict[str, str]]] = {}
_pending: Dict[Tuple[str, str], Tuple[int, datetime]] = {}
_lock = threading.Lock()
_last_flush = [time.monotonic()]
FLUSH_SECONDS = 30
_store_factory: List[Optional[Callable[[], LifecycleStore]]] = [None]


def set_store_factory(factory: Optional[Callable[[], LifecycleStore]]) -> None:
    _store_factory[0] = factory
    _cache.clear()


def _store() -> Optional[LifecycleStore]:
    if _store_factory[0] is not None:
        return _store_factory[0]()
    try:
        from dependencies import get_clickhouse_client

        return LifecycleStore(get_clickhouse_client())
    except Exception:
        return None


def stages_for(tenant_id: str) -> Dict[str, str]:
    cached = _cache.get(tenant_id)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    store = _store()
    try:
        stages = {rid: row["stage"] for rid, row in store.all_current(tenant_id).items()} if store else {}
    except Exception as e:  # the lifecycle is optional: without it, rules alert as before
        logger.debug("rule lifecycle unavailable: %s", e)
        stages = {}
    _cache[tenant_id] = (time.monotonic() + CACHE_SECONDS, stages)
    return stages


def decision(tenant_id: str, rule_id: str) -> str:
    """'publish', 'staged' (count, don't alert) or 'drop'."""
    stage = stages_for(tenant_id).get(rule_id, "enabled")
    if stage == "enabled":
        return "publish"
    return "staged" if stage == "staged" else "drop"


def count_staged(tenant_id: str, rule_id: str, when: Optional[datetime] = None) -> None:
    when = when or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    with _lock:
        first = not _pending
        n, last = _pending.get((tenant_id, rule_id), (0, when))
        _pending[(tenant_id, rule_id)] = (n + 1, max(last, when))
        due = time.monotonic() - _last_flush[0] >= FLUSH_SECONDS
    if due:
        flush()
    elif first:  # written within FLUSH_SECONDS even if no further match comes
        timer = threading.Timer(FLUSH_SECONDS, flush)
        timer.daemon = True
        timer.start()


def flush() -> None:
    with _lock:
        counts = dict(_pending)
        _pending.clear()
        _last_flush[0] = time.monotonic()
    if not counts:
        return
    store = _store()
    try:
        if store:
            store.add_staged(counts)
    except Exception as e:
        logger.warning("could not record staged rule matches: %s", e)
