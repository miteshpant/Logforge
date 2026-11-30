"""Connector storage: configuration with sealed secrets (pull_connectors_mt)
and each connector's checkpoint and health (pull_connector_state_mt)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from cmk import KeyError_, open_for, seal_for
from integrations.secrets import SecretBox

STATE_COLUMNS = ["customer_id", "id", "checkpoint", "next_run_at", "last_run_at", "last_success_at", "last_error",
                 "consecutive_failures", "events_last_run", "events_total"]


class ConnectorStore:
    def __init__(self, client, box: Optional[SecretBox] = None):
        self.client = client
        self.box = box or SecretBox.from_env()

    # -- configuration ----------------------------------------------------
    def _rows(self, tenant_id: Optional[str], connector_id: Optional[str] = None) -> List[Dict[str, Any]]:
        where, params = [], {}
        if tenant_id is not None:
            where.append("customer_id = {tenant:String}")
            params["tenant"] = tenant_id
        if connector_id:
            where.append("id = {id:String}")
            params["id"] = connector_id
        rows = self.client.query(
            "SELECT customer_id, id, argMax(name, updated_at), argMax(kind, updated_at), argMax(config, updated_at), "
            "argMax(secrets, updated_at), argMax(interval_seconds, updated_at), argMax(enabled, updated_at), "
            "argMax(updated_by, updated_at), max(updated_at) FROM pull_connectors_mt "
            + (f"WHERE {' AND '.join(where)} " if where else "")
            + "GROUP BY customer_id, id HAVING argMax(deleted, updated_at) = 0 ORDER BY customer_id, id",
            parameters=params).result_rows
        return [{"tenant_id": r[0], "id": r[1], "name": r[2], "kind": r[3], "config": json.loads(r[4] or "{}"),
                 "_secrets": r[5], "interval_seconds": int(r[6]), "enabled": bool(r[7]), "updated_by": r[8],
                 "updated_at": str(r[9])} for r in rows]

    def public(self, row: Dict[str, Any]) -> Dict[str, Any]:
        out = {k: v for k, v in row.items() if not k.startswith("_") and k != "tenant_id"}
        try:
            out["secrets_set"] = sorted(open_for(row["tenant_id"], row["_secrets"], self.box))
        except KeyError_:
            out["secrets_set"] = ["(customer key unavailable)"]
        return out

    def list(self, tenant_id: str) -> List[Dict[str, Any]]:
        states = self.states(tenant_id)
        return [{**self.public(r), "state": states.get(r["id"])} for r in self._rows(tenant_id)]

    def get(self, tenant_id: str, connector_id: str, with_secrets: bool = False) -> Optional[Dict[str, Any]]:
        rows = self._rows(tenant_id, connector_id)
        if not rows:
            return None
        out = {**self.public(rows[0]), "state": self.states(tenant_id).get(connector_id)}
        if with_secrets:
            out["secrets"] = open_for(tenant_id, rows[0]["_secrets"], self.box)
        return out

    def all_enabled(self) -> List[Dict[str, Any]]:
        """Every tenant's enabled connectors, secrets opened (the runner)."""
        out = []
        for r in self._rows(None):
            if not r["enabled"]:
                continue
            try:
                out.append({**r, "secrets": open_for(r["tenant_id"], r["_secrets"], self.box)})
            except KeyError_ as e:  # that tenant's key is off: its connectors stop, the others run
                out.append({**r, "secrets": {}, "secrets_error": str(e)})
        return out

    def save(self, tenant_id: str, row: Dict[str, Any], secrets: Optional[Dict[str, str]], user_id: str,
             deleted: bool = False) -> Dict[str, Any]:
        """Create (no id) or update. Secrets: names given replace, "" removes, names left out are kept."""
        existing = self.get(tenant_id, row["id"], with_secrets=True) if row.get("id") else None
        merged = dict(existing["secrets"]) if existing else {}
        for name, value in (secrets or {}).items():
            if value:
                merged[name] = value
            else:
                merged.pop(name, None)
        row = {**(existing or {}), **row, "id": row.get("id") or str(uuid.uuid4())}
        self.client.insert("pull_connectors_mt", [[
            tenant_id, row["id"], row["name"], row["kind"], json.dumps(row.get("config") or {}),
            seal_for(tenant_id, merged, self.box), int(row.get("interval_seconds") or 300), int(row.get("enabled", True)),
            int(deleted), user_id or ""]],
            column_names=["customer_id", "id", "name", "kind", "config", "secrets", "interval_seconds", "enabled",
                          "deleted", "updated_by"])
        return row

    # -- checkpoint and health --------------------------------------------
    def states(self, tenant_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        where = "WHERE customer_id = {tenant:String} " if tenant_id is not None else ""
        rows = self.client.query(
            "SELECT customer_id, id, " + ", ".join(f"argMax({c}, updated_at)" for c in STATE_COLUMNS[2:])
            + f" FROM pull_connector_state_mt {where}GROUP BY customer_id, id",
            parameters={"tenant": tenant_id} if tenant_id is not None else {}).result_rows
        out = {}
        for r in rows:
            state = dict(zip(STATE_COLUMNS, r))
            state["checkpoint"] = json.loads(state["checkpoint"] or "{}")
            for k in ("next_run_at", "last_run_at", "last_success_at"):
                state[k] = state[k].replace(tzinfo=timezone.utc).isoformat() if state[k] else None
            out[(r[0], r[1]) if tenant_id is None else r[1]] = state
        return out

    def write_state(self, tenant_id: str, connector_id: str, state: Dict[str, Any]) -> None:
        def ts(v):
            if v is None or isinstance(v, datetime):
                return v
            return datetime.fromisoformat(str(v))

        self.client.insert("pull_connector_state_mt", [[
            tenant_id, connector_id, json.dumps(state.get("checkpoint") or {}), ts(state["next_run_at"]),
            ts(state.get("last_run_at")), ts(state.get("last_success_at")), state.get("last_error") or "",
            int(state.get("consecutive_failures") or 0), int(state.get("events_last_run") or 0),
            int(state.get("events_total") or 0)]], column_names=STATE_COLUMNS)
