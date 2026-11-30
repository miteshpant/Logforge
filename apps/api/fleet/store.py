"""
Fleet storage (ClickHouse, migration 046): enrollment tokens, collectors,
heartbeats and per-group configuration.

Tokens and collector keys are shown once and stored as SHA-256 hashes, like
SCIM tokens. A collector key is only good for its own heartbeats and for
sending logs to its own tenant (routers/fleet_api.py); revoking the
collector revokes the key.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ENROLL_PREFIX = "lfenroll_"
KEY_PREFIX = "lfcol_"
HEARTBEAT_SECONDS = 30
ONLINE_SECONDS = 3 * HEARTBEAT_SECONDS      # missed two heartbeats: no longer online
STALE_SECONDS = 15 * 60                     # beyond this: offline
KEY_CACHE_SECONDS = 30                      # a revoked key stops working within this
DEFAULT_CONFIG = (Path(__file__).with_name("default_config.toml")).read_text()


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def config_hash(agent: str, config: str) -> str:
    return hashlib.sha256(f"{agent}\n{config}".encode()).hexdigest()[:16]


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    return str(value)


def health(last_seen: Optional[datetime], now: Optional[datetime] = None) -> str:
    if last_seen is None:
        return "never_seen"
    now = now or datetime.now(timezone.utc)
    last_seen = last_seen if last_seen.tzinfo else last_seen.replace(tzinfo=timezone.utc)
    age = (now - last_seen).total_seconds()
    if age <= ONLINE_SECONDS:
        return "online"
    return "stale" if age <= STALE_SECONDS else "offline"


class FleetStore:
    def __init__(self, client):
        self.client = client
        self._key_cache: Dict[str, Tuple[float, Optional[Tuple[str, str]]]] = {}

    # -- enrollment tokens --------------------------------------------------
    def _tokens(self, where: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        rows = self.client.query(
            "SELECT customer_id, id, argMax(name, updated_at), argMax(token_hash, updated_at), "
            "argMax(group_name, updated_at), argMax(expires_at, updated_at), argMax(revoked, updated_at), "
            "argMax(created_by, updated_at), min(updated_at) "
            f"FROM fleet_enrollment_tokens_mt {where} GROUP BY customer_id, id ORDER BY min(updated_at)",
            parameters=params).result_rows
        keys = ["tenant_id", "id", "name", "token_hash", "group", "expires_at", "revoked", "created_by", "created_at"]
        return [dict(zip(keys, r)) for r in rows]

    def create_token(self, tenant_id: str, name: str, group: str, days: float, user_id: str) -> Dict[str, Any]:
        plain = ENROLL_PREFIX + secrets.token_urlsafe(32)
        tid = uuid.uuid4().hex
        expires = datetime.now(timezone.utc) + timedelta(days=days)
        self._insert_token(tenant_id, tid, name, digest(plain), group, expires, 0, user_id)
        return {"id": tid, "name": name, "group": group, "expires_at": expires.isoformat(), "token": plain}

    def _insert_token(self, tenant_id, tid, name, token_hash, group, expires, revoked, user_id) -> None:
        self.client.insert("fleet_enrollment_tokens_mt", [[tenant_id, tid, name, token_hash, group, expires,
                                                           int(revoked), user_id or ""]],
                           column_names=["customer_id", "id", "name", "token_hash", "group_name", "expires_at",
                                         "revoked", "created_by"])

    def list_tokens(self, tenant_id: str) -> List[Dict[str, Any]]:
        now = datetime.now(timezone.utc)
        out = []
        for r in self._tokens("WHERE customer_id = {tenant:String}", {"tenant": tenant_id}):
            if r["revoked"]:
                continue
            expires = r["expires_at"].replace(tzinfo=timezone.utc)
            out.append({"id": r["id"], "name": r["name"], "group": r["group"], "expires_at": expires.isoformat(),
                        "expired": expires <= now, "created_by": r["created_by"], "created_at": _iso(r["created_at"])})
        return out

    def revoke_token(self, tenant_id: str, token_id: str) -> bool:
        rows = [r for r in self._tokens("WHERE customer_id = {tenant:String} AND id = {id:String}",
                                        {"tenant": tenant_id, "id": token_id}) if not r["revoked"]]
        if not rows:
            return False
        r = rows[0]
        self._insert_token(tenant_id, token_id, r["name"], r["token_hash"], r["group"], r["expires_at"], 1,
                           r["created_by"])
        return True

    def resolve_token(self, token: str) -> Optional[Dict[str, Any]]:
        """The enrollment token's tenant and group, if it is live."""
        if not token.startswith(ENROLL_PREFIX):
            return None
        hashed = digest(token)
        now = datetime.now(timezone.utc)
        for r in self._tokens("WHERE token_hash = {hash:String}", {"hash": hashed}):
            if (not r["revoked"] and hmac.compare_digest(r["token_hash"], hashed)
                    and r["expires_at"].replace(tzinfo=timezone.utc) > now):
                return r
        return None

    # -- collectors -----------------------------------------------------------
    COLLECTOR_KEYS = ["tenant_id", "id", "hostname", "os", "arch", "agent", "group", "labels", "key_hash",
                      "enrolled_with", "revoked", "enrolled_at"]

    def _collectors(self, where: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        rows = self.client.query(
            "SELECT customer_id, id, argMax(hostname, updated_at), argMax(os, updated_at), argMax(arch, updated_at), "
            "argMax(agent, updated_at), argMax(group_name, updated_at), argMax(labels, updated_at), "
            "argMax(key_hash, updated_at), argMax(enrolled_with, updated_at), argMax(revoked, updated_at), "
            f"min(enrolled_at) FROM fleet_collectors_mt {where} GROUP BY customer_id, id ORDER BY customer_id, id",
            parameters=params).result_rows
        out = []
        for r in rows:
            row = dict(zip(self.COLLECTOR_KEYS, r))
            row["labels"] = json.loads(row["labels"] or "{}")
            out.append(row)
        return out

    def _write_collector(self, row: Dict[str, Any]) -> None:
        self.client.insert("fleet_collectors_mt", [[
            row["tenant_id"], row["id"], row["hostname"], row.get("os") or "", row.get("arch") or "",
            row.get("agent") or "vector", row.get("group") or "default", json.dumps(row.get("labels") or {}),
            row["key_hash"], row.get("enrolled_with") or "", int(row.get("revoked") or 0),
            row.get("enrolled_at") or datetime.now(timezone.utc)]],
            column_names=["customer_id", "id", "hostname", "os", "arch", "agent", "group_name", "labels", "key_hash",
                          "enrolled_with", "revoked", "enrolled_at"])

    def enroll(self, token_row: Dict[str, Any], info: Dict[str, Any]) -> Dict[str, Any]:
        key = KEY_PREFIX + secrets.token_urlsafe(32)
        row = {"tenant_id": token_row["tenant_id"], "id": "col_" + uuid.uuid4().hex[:16],
               "hostname": str(info.get("hostname") or "unknown")[:255], "os": str(info.get("os") or "")[:64],
               "arch": str(info.get("arch") or "")[:32], "agent": str(info.get("agent") or "vector")[:32],
               "group": token_row["group"] or "default", "labels": dict(info.get("labels") or {}),
               "key_hash": digest(key), "enrolled_with": token_row["id"], "revoked": 0}
        self._write_collector(row)
        return {"collector_id": row["id"], "collector_key": key, "group": row["group"]}

    def resolve_key(self, key: str) -> Optional[Tuple[str, str]]:
        """(tenant, collector id) for a live collector key; cached for KEY_CACHE_SECONDS."""
        if not key.startswith(KEY_PREFIX):
            return None
        hashed = digest(key)
        cached = self._key_cache.get(hashed)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        found = None
        for r in self._collectors("WHERE key_hash = {hash:String}", {"hash": hashed}):
            if not r["revoked"] and hmac.compare_digest(r["key_hash"], hashed):
                found = (r["tenant_id"], r["id"])
        self._key_cache[hashed] = (time.monotonic() + KEY_CACHE_SECONDS, found)
        return found

    def get_collector(self, tenant_id: str, collector_id: str) -> Optional[Dict[str, Any]]:
        rows = [r for r in self._collectors("WHERE customer_id = {tenant:String} AND id = {id:String}",
                                            {"tenant": tenant_id, "id": collector_id}) if not r["revoked"]]
        return rows[0] if rows else None

    def update_collector(self, tenant_id: str, collector_id: str, group: Optional[str] = None,
                         labels: Optional[Dict[str, str]] = None, revoked: bool = False) -> Optional[Dict[str, Any]]:
        row = self.get_collector(tenant_id, collector_id)
        if row is None:
            return None
        if group is not None:
            row["group"] = group
        if labels is not None:
            row["labels"] = labels
        row["revoked"] = int(revoked)
        self._write_collector(row)
        if revoked:
            self._key_cache.pop(row["key_hash"], None)
        return row

    def list_collectors(self, tenant_id: str, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        beats = self.heartbeats(tenant_id)
        configs = {c["group"]: c for c in self.list_configs(tenant_id)}
        out = []
        for r in self._collectors("WHERE customer_id = {tenant:String}", {"tenant": tenant_id}):
            if r["revoked"]:
                continue
            out.append(self.public(r, beats.get(r["id"]), configs.get(r["group"]), now))
        return out

    def public(self, r: Dict[str, Any], beat: Optional[Dict[str, Any]], config: Optional[Dict[str, Any]],
               now: Optional[datetime] = None) -> Dict[str, Any]:
        want = config["config_hash"] if config else config_hash("vector", DEFAULT_CONFIG)
        have = (beat or {}).get("config_hash") or ""
        if beat and beat.get("status") == "config_error":
            config_state = "failed"
        else:
            config_state = "current" if have == want else ("pending" if beat else "unknown")
        return {"id": r["id"], "hostname": r["hostname"], "os": r["os"], "arch": r["arch"], "agent": r["agent"],
                "group": r["group"], "labels": r["labels"], "enrolled_at": _iso(r["enrolled_at"]),
                "health": health((beat or {}).get("last_seen"), now), "last_seen": _iso((beat or {}).get("last_seen")),
                "agent_version": (beat or {}).get("agent_version") or None,
                "supervisor_version": (beat or {}).get("supervisor_version") or None,
                "status": (beat or {}).get("status"), "error": (beat or {}).get("error") or None,
                "restarts": (beat or {}).get("restarts", 0), "events_sent": (beat or {}).get("events_sent", 0),
                "config": {"state": config_state, "applied": have or None, "wanted": want,
                           "revision": config["revision"] if config else 0},
                "remote_ip": (beat or {}).get("remote_ip") or None}

    # -- heartbeats ---------------------------------------------------------
    def heartbeat(self, tenant_id: str, collector_id: str, beat: Dict[str, Any], remote_ip: str = "") -> None:
        self.client.insert("fleet_heartbeats_mt", [[
            tenant_id, collector_id, str(beat.get("agent_version") or "")[:64],
            str(beat.get("supervisor_version") or "")[:32], str(beat.get("config_hash") or "")[:64],
            str(beat.get("status") or "running")[:32], str(beat.get("error") or "")[:2000],
            int(beat.get("restarts") or 0), int(beat.get("events_sent") or 0), remote_ip[:64]]],
            column_names=["customer_id", "id", "agent_version", "supervisor_version", "config_hash", "status", "error",
                          "restarts", "events_sent", "remote_ip"])

    def heartbeats(self, tenant_id: str) -> Dict[str, Dict[str, Any]]:
        cols = ["agent_version", "supervisor_version", "config_hash", "status", "error", "restarts", "events_sent",
                "remote_ip"]
        rows = self.client.query(
            "SELECT id, max(updated_at), " + ", ".join(f"argMax({c}, updated_at)" for c in cols)
            + " FROM fleet_heartbeats_mt WHERE customer_id = {tenant:String} GROUP BY id",
            parameters={"tenant": tenant_id}).result_rows
        out = {}
        for r in rows:
            beat = dict(zip(cols, r[2:]))
            beat["last_seen"] = r[1] if r[1].tzinfo else r[1].replace(tzinfo=timezone.utc)
            out[r[0]] = beat
        return out

    # -- configuration ------------------------------------------------------
    def list_configs(self, tenant_id: str) -> List[Dict[str, Any]]:
        rows = self.client.query(
            "SELECT group_name, argMax(agent, updated_at), argMax(config, updated_at), argMax(config_hash, updated_at), "
            "argMax(revision, updated_at), argMax(updated_by, updated_at), max(updated_at) FROM fleet_configs_mt "
            "WHERE customer_id = {tenant:String} GROUP BY group_name HAVING argMax(deleted, updated_at) = 0 "
            "ORDER BY group_name", parameters={"tenant": tenant_id}).result_rows
        return [{"group": r[0], "agent": r[1], "config": r[2], "config_hash": r[3], "revision": int(r[4]),
                 "updated_by": r[5], "updated_at": _iso(r[6])} for r in rows]

    def get_config(self, tenant_id: str, group: str) -> Dict[str, Any]:
        """The group's configuration, or the built-in default."""
        for c in self.list_configs(tenant_id):
            if c["group"] == group:
                return c
        return {"group": group, "agent": "vector", "config": DEFAULT_CONFIG,
                "config_hash": config_hash("vector", DEFAULT_CONFIG), "revision": 0, "default": True}

    def get_osquery(self, tenant_id: str, group: str) -> Optional[Dict[str, Any]]:
        """The group's osquery configuration (stored as "<group>#osquery"), or None: osqueryd off."""
        for c in self.list_configs(tenant_id):
            if c["group"] == f"{group}#osquery":
                return {**c, "group": group}
        return None

    def put_config(self, tenant_id: str, group: str, agent: str, config: str, user_id: str,
                   deleted: bool = False) -> Dict[str, Any]:
        current = self.get_config(tenant_id, group)
        revision = int(current.get("revision") or 0) + 1
        h = config_hash(agent, config)
        self.client.insert("fleet_configs_mt", [[tenant_id, group, agent, config, h, revision, int(deleted),
                                                 user_id or ""]],
                           column_names=["customer_id", "group_name", "agent", "config", "config_hash", "revision",
                                         "deleted", "updated_by"])
        return {"group": group, "agent": agent, "config_hash": h, "revision": revision}
