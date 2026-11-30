"""
Persistent field catalogue (enterprise plan 2.3, migration 047).

field_index_mt holds, per tenant, day, field path, type and service, how many
events had the field and when it was first and last seen. It is filled by a
materialized view on every insert into logs_raw_mt, so it covers every event
(not a sample) and keeps 400 days of type history.

merge() combines it with the sampled catalogue (field_catalogue.build_catalogue),
which still supplies example values, cardinality and the derived ocsf.* fields:
every field the index knows is listed, with exact counts, first and last
seen, and every type it has had.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

TABLE = "field_index_mt"


def index_sql(tenant_id: str, start: datetime, end: datetime, service: Optional[str] = None) -> Tuple[str, Dict]:
    where = "customer_id = %(tenant_id)s AND day >= %(start_day)s AND day <= %(end_day)s"
    params: Dict[str, Any] = {"tenant_id": tenant_id, "start_day": start.date(), "end_day": end.date()}
    if service:
        where += " AND service = %(service)s"
        params["service"] = service
    return (f"SELECT field, type, sum(events) AS events, min(first_seen) AS first_seen, max(last_seen) AS last_seen, "
            f"groupUniqArray(5)(service) AS services FROM {TABLE} WHERE {where} GROUP BY field, type", params)


def history_sql(tenant_id: str, field: str, start: datetime, end: datetime,
                service: Optional[str] = None) -> Tuple[str, Dict]:
    where = ("customer_id = %(tenant_id)s AND field IN (%(field)s, '*') AND day >= %(start_day)s "
             "AND day <= %(end_day)s")
    params: Dict[str, Any] = {"tenant_id": tenant_id, "field": field, "start_day": start.date(), "end_day": end.date()}
    if service:
        where += " AND service = %(service)s"
        params["service"] = service
    return (f"SELECT day, field, type, sum(events) AS events FROM {TABLE} WHERE {where} "
            "GROUP BY day, field, type ORDER BY day, field, type", params)


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    return str(value)


def merge(index_rows: Iterable[Dict[str, Any]], sampled: Dict[str, Any]) -> Dict[str, Any]:
    """The catalogue: every indexed field with exact counts and type history,
    plus what the sample adds (examples, cardinality, ocsf.* fields)."""
    by_field: Dict[str, List[Dict[str, Any]]] = {}
    total = 0
    for r in index_rows:
        if r["field"] == "*":
            total += int(r["events"])
            continue
        by_field.setdefault(r["field"], []).append(r)
    sample_fields = {f["name"]: f for f in sampled.get("fields") or []}
    out = []
    for name, rows in by_field.items():
        rows.sort(key=lambda r: -int(r["events"]))
        events = sum(int(r["events"]) for r in rows)
        services = sorted({s for r in rows for s in (r.get("services") or []) if s})[:5]
        sample = sample_fields.pop(name, None) or {}
        out.append({
            "name": name,
            "type": rows[0]["type"],
            "types": [{"type": r["type"], "events": int(r["events"]), "first_seen": _iso(r["first_seen"]),
                       "last_seen": _iso(r["last_seen"])} for r in rows],
            "type_changed": len(rows) > 1,
            "schema": name.startswith("ocsf."),
            "events": events,
            "present": events,
            "presence_pct": round(100.0 * events / total, 1) if total else 0.0,
            "first_seen": _iso(min(r["first_seen"] for r in rows)),
            "last_seen": _iso(max(r["last_seen"] for r in rows)),
            "cardinality": sample.get("cardinality"),
            "cardinality_capped": sample.get("cardinality_capped", False),
            "examples": sample.get("examples") or [],
            "services": services or sample.get("services") or [],
            "indexed": True,
        })
    # Fields only the sample has: derived ocsf.* fields, and anything stored
    # before the index existed (until scripts/backfill_field_index.py runs).
    for name, f in sample_fields.items():
        out.append({**f, "types": [{"type": f["type"]}], "type_changed": False, "events": None,
                    "first_seen": None, "last_seen": None, "indexed": False})
    out.sort(key=lambda f: (f["schema"], -(f["events"] if f["events"] is not None else f.get("present", 0)), f["name"]))
    return {"events": total, "sampled_events": sampled.get("sampled_events", 0), "fields": out}


def history(rows: Iterable[Dict[str, Any]], field: str) -> Dict[str, Any]:
    """Per day: events in total, events with the field, and each type's count."""
    days: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        day = r["day"].isoformat() if isinstance(r["day"], (date, datetime)) else str(r["day"])
        entry = days.setdefault(day, {"day": day, "events": 0, "with_field": 0, "types": {}})
        if r["field"] == "*":
            entry["events"] += int(r["events"])
        else:
            entry["with_field"] += int(r["events"])
            entry["types"][r["type"]] = entry["types"].get(r["type"], 0) + int(r["events"])
    ordered = [days[d] for d in sorted(days)]
    changes = []
    previous = None
    for entry in ordered:
        if not entry["types"]:
            continue
        main = max(entry["types"].items(), key=lambda kv: kv[1])[0]
        if previous is not None and main != previous:
            changes.append({"day": entry["day"], "from": previous, "to": main})
        previous = main
    return {"field": field, "days": ordered, "type_changes": changes}
