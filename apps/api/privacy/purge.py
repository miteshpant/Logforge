"""
Purge on request (GDPR article 17; enterprise plan Phase 6, docs/enterprise.md#purge-on-request).

A tenant admin names a data subject by identifiers (e-mail addresses, user names, user ids,
IP addresses). The purge:

1. **Plans**: counts, per table and per archived day, the tenant's rows that mention any of them.
   Nothing is changed.
2. **Is approved** by a second person with settings:write: deletion can't be undone.
3. **Runs**: an ALTER TABLE ... DELETE (a ClickHouse mutation, which rewrites the parts, so the
   rows are physically gone, not just hidden) on each table with matches, always bound to the
   tenant; and each archived Parquet day with matches is rewritten without them (written to a
   temporary object, copied back over the original, the temporary object deleted).
4. **Is verified**: the same counts are taken again. It is complete only when every one is zero
   and ClickHouse reports the mutations done; the record keeps the counts before and after.

What is matched (TARGETS): log lines whose user, address, message or attributes contain an
identifier (attributes as an exact JSON string value), traces' attributes, the entity tables
(an entity is the identifier), and alerts. Each identifier must be at least 6 characters:
shorter ones match too much of other people's data.

Not deleted, and reported instead:
- cases and their history that mention the subject (an investigation's record may have its own
  legal basis to be kept; review them and close or edit them);
- the audit log (it records who did what, including this purge);
- backups, which age out with their retention (docs/operations.md#backups).

The identifiers themselves are personal data: the purge record keeps them sealed
(LOGFORGE_SECRETS_KEY) while the purge is open, and only their SHA-256 hashes once it is done.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

MIN_TERM = 6
MAX_TERMS = 20
ARCHIVE_COLLECTION = "logforge_archive"


class PurgeError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _any_in(column: str) -> str:
    # IN, not has(): has() with a query parameter breaks index analysis on tables with skip indexes
    return f"{column} IN {{terms:Array(String)}}"


def _contains(column: str) -> str:
    # the identifier as a whole word: "dana@acme.test" matches "login for dana@acme.test", not "...@acme.testx"
    return f"multiMatchAny({column}, {{patterns:Array(String)}})"


def _json_value(column: str) -> str:
    return f"arrayExists(t -> position({column}, concat('\"', t, '\"')) > 0, {{terms:Array(String)}})"


# table -> (tenant column, [(column, matcher)])
TARGETS: Dict[str, tuple] = {
    "logs_raw_mt": ("customer_id", [("user_id", _any_in), ("src_ip", _any_in), ("msg", _contains),
                                    ("attrs", _json_value)]),
    "logs_normalized_mt": ("customer_id", [("user_id", _any_in), ("src_ip", _any_in), ("msg", _contains)]),
    "traces_mt": ("customer_id", [("attributes", _json_value), ("status_message", _contains)]),
    "entities_mt": ("customer_id", [("value", _any_in)]),
    "entity_edges_mt": ("customer_id", [("a", _any_in), ("b", _any_in)]),
    "entity_activity_hourly_mt": ("customer_id", [("value", _any_in)]),
    "entity_risk_daily_mt": ("customer_id", [("value", _any_in)]),
    "security_events_mt": ("customer_id", [("raw_log_data", _contains), ("title", _contains),
                                           ("description", _contains), ("enrichment_data", _contains)]),
    "alert_instances_mt": ("customer_id", [("trigger_data", _contains)]),
}
REPORTED: Dict[str, tuple] = {
    "cases_mt": ("tenant_id", "id", [("title", _contains), ("description", _contains),
                                     ("entities", _contains)]),
    "case_events_mt": ("tenant_id", "case_id", [("data", _contains)]),
}


def normalise_terms(terms: List[str]) -> List[str]:
    named = {str(t).strip().lower() for t in terms or [] if str(t).strip()}
    if len(named) > MAX_TERMS:
        raise PurgeError(f"at most {MAX_TERMS} identifiers per purge")
    out: List[str] = []
    for raw in terms or []:
        term = str(raw).strip()
        if not term:
            continue
        try:
            term = str(ipaddress.ip_address(term))
        except ValueError:
            pass
        if len(term) < MIN_TERM:
            raise PurgeError(f"{term!r} is too short: identifiers need {MIN_TERM}+ characters, or they match "
                             "other people's data")
        for variant in (term, term.lower()):
            if variant not in out:
                out.append(variant)
    if not out:
        raise PurgeError("name at least one identifier (an e-mail address, user name, user id or IP address)")
    return out




def patterns(terms: List[str]) -> List[str]:
    """Case-insensitive, word-bounded regular expressions for free text (Hyperscan, via multiMatchAny)."""
    import re

    return sorted({rf"(?i)(?:^|[^\w.@+%-]){re.escape(t)}(?:$|[^\w.@+%-])" for t in terms})


def hashes(terms: List[str]) -> List[str]:
    return sorted({hashlib.sha256(t.lower().encode()).hexdigest() for t in terms})


def predicate(matchers: List[tuple], columns: set) -> Optional[str]:
    parts = [m(col) for col, m in matchers if col in columns or "(" in col]
    return "(" + " OR ".join(parts) + ")" if parts else None


@dataclass
class Purge:
    tenant_id: str
    id: str
    status: str  # planned | approved | running | completed | failed | cancelled
    requested_by: str
    reason: str
    term_hashes: List[str]
    sealed_terms: str = ""
    approved_by: str = ""
    before: Dict[str, int] = field(default_factory=dict)
    after: Dict[str, int] = field(default_factory=dict)
    archives: Dict[str, int] = field(default_factory=dict)  # object key -> matching rows (before)
    reported: Dict[str, List[str]] = field(default_factory=dict)  # table -> case ids to review
    mutations: List[str] = field(default_factory=list)
    error: str = ""
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    def public(self) -> Dict[str, Any]:
        out = asdict(self)
        out.pop("sealed_terms")
        for k in ("created_at", "updated_at"):
            out[k] = out[k].isoformat() if out[k] else None
        out["identifiers"] = len(self.term_hashes)
        return out


COLUMNS = ["customer_id", "id", "status", "requested_by", "reason", "term_hashes", "sealed_terms", "approved_by",
           "details", "error"]


class PurgeStore:
    """privacy_purges_mt: one row per state change; the latest wins."""

    def __init__(self, client):
        self.client = client

    def save(self, p: Purge) -> None:
        details = json.dumps({"before": p.before, "after": p.after, "archives": p.archives, "reported": p.reported,
                              "mutations": p.mutations})
        self.client.insert("privacy_purges_mt", [[p.tenant_id, p.id, p.status, p.requested_by, p.reason,
                                                  p.term_hashes, p.sealed_terms, p.approved_by, details, p.error]],
                           column_names=COLUMNS)

    def _rows(self, where: str, params: Dict[str, Any]) -> List[Purge]:
        latest = ", ".join(f"argMax({c}, updated_at)" for c in COLUMNS[2:])
        rows = self.client.query(f"SELECT customer_id, id, {latest}, min(updated_at), max(updated_at) "
                                 f"FROM privacy_purges_mt {where} GROUP BY customer_id, id ORDER BY min(updated_at) DESC",
                                 parameters=params).result_rows
        out = []
        for r in rows:
            data = dict(zip(COLUMNS, r[:len(COLUMNS)]))
            details = json.loads(data.pop("details") or "{}")
            out.append(Purge(tenant_id=data.pop("customer_id"), term_hashes=list(data.pop("term_hashes")), **data,
                             **details, created_at=r[-2], updated_at=r[-1]))
        return out

    def get(self, tenant_id: str, purge_id: str) -> Optional[Purge]:
        found = self._rows("WHERE customer_id = {t:String} AND id = {id:String}", {"t": tenant_id, "id": purge_id})
        return found[0] if found else None

    def list(self, tenant_id: str) -> List[Purge]:
        return self._rows("WHERE customer_id = {t:String}", {"t": tenant_id})


class Purger:
    """The work, over a ClickHouse client and the archive bucket (S3Objects, for deletes)."""

    def __init__(self, client, objects=None, archive_tables: Optional[Dict[str, str]] = None, box=None):
        self.client, self.objects = client, objects
        self.archive_tables = archive_tables if archive_tables is not None else _archive_tables()
        self._box = box

    @property
    def box(self):
        if self._box is None:
            from integrations.secrets import SecretBox

            self._box = SecretBox.from_env()
        return self._box

    def _columns(self, table: str) -> set:
        rows = self.client.query("SELECT name FROM system.columns WHERE database = currentDatabase() "
                                 "AND table = {t:String}", parameters={"t": table}).result_rows
        return {r[0] for r in rows}

    def _where(self, table: str, tenant_col: str, matchers) -> Optional[str]:
        pred = predicate(matchers, self._columns(table))
        return f"{tenant_col} = {{tenant:String}} AND {pred}" if pred else None

    def counts(self, tenant_id: str, terms: List[str]) -> Dict[str, int]:
        out = {}
        for table, (tenant_col, matchers) in TARGETS.items():
            where = self._where(table, tenant_col, matchers)
            if where:
                out[table] = int(self.client.query(f"SELECT count() FROM {table} WHERE {where}",
                                                   parameters={"tenant": tenant_id, "terms": terms, "patterns": patterns(terms)}).result_rows[0][0])
        return out

    def archive_counts(self, tenant_id: str, terms: List[str]) -> Dict[str, int]:
        """Archived objects (by key) holding matching rows."""
        out: Dict[str, int] = {}
        keys = self.client.query(
            "SELECT data_type, argMax(object_key, updated_at) FROM archive_manifest_mt WHERE customer_id = {t:String} "
            "GROUP BY data_type, day HAVING argMax(status, updated_at) = 'archived'", parameters={"t": tenant_id}
        ).result_rows if self.archive_tables else []
        for data_type, key in keys:
            table = self.archive_tables.get(data_type)
            if table not in TARGETS:
                continue
            pred = predicate(TARGETS[table][1], self._columns(table))
            n = int(self.client.query(
                f"SELECT count() FROM s3({ARCHIVE_COLLECTION}, filename = {{key:String}}, format = 'Parquet') "
                f"WHERE {pred}", parameters={"key": key, "terms": terms, "patterns": patterns(terms)}).result_rows[0][0])
            if n:
                out[key] = n
        return out

    def reported(self, tenant_id: str, terms: List[str]) -> Dict[str, List[str]]:
        out = {}
        for table, (tenant_col, id_col, matchers) in REPORTED.items():
            where = self._where(table, tenant_col, matchers)
            if where:
                ids = [r[0] for r in self.client.query(f"SELECT DISTINCT {id_col} FROM {table} WHERE {where} LIMIT 500",
                                                       parameters={"tenant": tenant_id, "terms": terms, "patterns": patterns(terms)}).result_rows]
                if ids:
                    out[table] = ids
        return out

    def terms_of(self, p: Purge) -> List[str]:
        return list(self.box.open(p.sealed_terms).get("terms") or []) if p.sealed_terms else []

    def plan(self, tenant_id: str, user_id: str, identifiers: List[str], reason: str) -> Purge:
        if len((reason or "").strip()) < 10:
            raise PurgeError("say why (at least 10 characters), e.g. the request's reference")
        terms = normalise_terms(identifiers)
        p = Purge(tenant_id, uuid.uuid4().hex, "planned", user_id, reason.strip()[:1000], hashes(terms),
                  sealed_terms=self.box.seal({"terms": terms}))
        p.before = self.counts(tenant_id, terms)
        p.archives = self.archive_counts(tenant_id, terms)
        p.reported = self.reported(tenant_id, terms)
        return p

    def run(self, p: Purge) -> Purge:
        """Start the deletes and rewrite the archives; verify() finishes it."""
        terms = self.terms_of(p)
        if not terms:
            raise PurgeError("this purge no longer holds its identifiers", 409)
        for table, n in p.before.items():
            if not n:
                continue
            tenant_col, matchers = TARGETS[table]
            where = self._where(table, tenant_col, matchers)
            params = {"tenant": p.tenant_id, "terms": terms, "patterns": patterns(terms)}
            # Only the partitions holding matches are rewritten: a mutation over a whole large table
            # would rewrite every part, everyone's, and queue behind or ahead of other mutations.
            partitions = [r[0] for r in self.client.query(
                f"SELECT DISTINCT _partition_id FROM {table} WHERE {where}", parameters=params).result_rows]
            for partition in partitions:
                if not re.fullmatch(r"[A-Za-z0-9_-]+", str(partition)):  # ClickHouse wants a literal here
                    raise PurgeError(f"unexpected partition id {partition!r}", 500)
                self.client.command(f"ALTER TABLE {table} DELETE IN PARTITION ID '{partition}' WHERE {where}",
                                    parameters=params)
            p.mutations.append(table)
        for key in p.archives:
            self._rewrite(key, terms)
        p.status = "running"
        return p

    def _rewrite(self, key: str, terms: List[str]) -> None:
        data_type = key.split("/")[1]
        table = self.archive_tables[data_type]
        pred = predicate(TARGETS[table][1], self._columns(table))
        temp = key + ".purge-" + uuid.uuid4().hex[:8]
        src = f"s3({ARCHIVE_COLLECTION}, filename = {{key:String}}, format = 'Parquet')"
        self.client.command(
            f"INSERT INTO FUNCTION s3({ARCHIVE_COLLECTION}, filename = {{temp:String}}, format = 'Parquet') "
            f"SELECT * FROM {src} WHERE NOT {pred} SETTINGS s3_truncate_on_insert = 1",
            parameters={"key": key, "temp": temp, "terms": terms, "patterns": patterns(terms)})
        self.client.command(
            f"INSERT INTO FUNCTION s3({ARCHIVE_COLLECTION}, filename = {{key:String}}, format = 'Parquet') "
            f"SELECT * FROM s3({ARCHIVE_COLLECTION}, filename = {{temp:String}}, format = 'Parquet') "
            "SETTINGS s3_truncate_on_insert = 1", parameters={"key": key, "temp": temp})
        if self.objects is not None:
            self.objects.delete(temp)

    def pending_mutations(self, tables: List[str]) -> int:
        if not tables:
            return 0
        return int(self.client.query("SELECT count() FROM system.mutations WHERE database = currentDatabase() "
                                     "AND table IN {t:Array(String)} AND NOT is_done",
                                     parameters={"t": tables}).result_rows[0][0])

    def verify(self, p: Purge) -> Purge:
        terms = self.terms_of(p)
        if not terms:
            return p
        p.after = self.counts(p.tenant_id, terms)
        left_archives = self.archive_counts(p.tenant_id, terms)
        p.after.update({f"archive:{k}": v for k, v in left_archives.items()})
        if self.pending_mutations(p.mutations) == 0 and not any(p.after.values()):
            p.status, p.sealed_terms = "completed", ""  # forget the identifiers: only their hashes stay
        return p


def _archive_tables() -> Dict[str, str]:
    try:
        import storage_tiers as st

        return {name: t.table for name, t in st.load_config().data_types.items()}
    except Exception:  # noqa: BLE001 - no storage tier config: nothing archived
        return {}


class Purges:
    """The request lifecycle, with the second person's approval."""

    def __init__(self, store: PurgeStore, purger: Purger, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.store, self.purger, self.now = store, purger, now

    def _get(self, tenant_id: str, purge_id: str) -> Purge:
        p = self.store.get(tenant_id, purge_id)
        if not p:
            raise PurgeError("No such purge", 404)
        return p

    def plan(self, tenant_id: str, user_id: str, identifiers: List[str], reason: str) -> Purge:
        p = self.purger.plan(tenant_id, user_id, identifiers, reason)
        self.store.save(p)
        return p

    def approve(self, tenant_id: str, purge_id: str, user_id: str) -> Purge:
        p = self._get(tenant_id, purge_id)
        if p.status != "planned":
            raise PurgeError(f"this purge is {p.status}", 409)
        if user_id == p.requested_by:
            raise PurgeError("a second person approves a purge: it can't be undone", 403)
        p.approved_by, p.status = user_id, "approved"
        self.store.save(p)
        try:
            self.purger.run(p)
        except Exception as e:  # noqa: BLE001 - recorded, and shown; it can be retried by approving a new plan
            p.status, p.error = "failed", f"{type(e).__name__}: {str(e)[:300]}"
        self.store.save(p)
        return p

    def cancel(self, tenant_id: str, purge_id: str, user_id: str) -> Purge:
        p = self._get(tenant_id, purge_id)
        if p.status != "planned":
            raise PurgeError(f"this purge is {p.status}", 409)
        p.status, p.sealed_terms = "cancelled", ""
        self.store.save(p)
        return p

    def check(self, tenant_id: str, purge_id: str) -> Purge:
        p = self._get(tenant_id, purge_id)
        if p.status == "running":
            before = p.status
            self.purger.verify(p)
            if p.status != before or p.after:
                self.store.save(p)
        return p
