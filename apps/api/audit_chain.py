"""
Immutable audit log (enterprise plan Phase 6, docs/enterprise.md#immutable-audit-log).

The audit log (enterprise_audit_logs_mt) lives in ClickHouse, where an administrator of the
database could change or delete rows. So every few minutes its new rows are sealed, per tenant,
into **segments**: JSON Lines objects written to an object-storage bucket with **Object Lock in
compliance mode** (S3, MinIO and compatible stores). Until its retention date no one, not the
bucket owner and not root, can delete or overwrite a locked object version.

Each segment begins with a header naming the SHA-256 of the segment before it, so the segments
form a chain: removing, reordering or replacing one breaks it. verify() walks the chain and
reports:

- a segment whose bytes don't hash to what the index recorded, or whose header doesn't name the
  previous segment (the chain is broken);
- a segment that isn't under compliance-mode retention;
- audit rows in ClickHouse that differ from, or are missing compared to, the sealed copy
  (someone changed the database after the fact).

Rows are sealed once they are SEAL_LAG old, in (timestamp, id) order; a row written later with
an earlier timestamp than the last sealed one is reported by verify() as "unsealed", not lost
silently.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

BUCKET = os.getenv("LOGFORGE_AUDIT_BUCKET", "logforge-audit")
RETENTION_DAYS = int(os.getenv("LOGFORGE_AUDIT_RETENTION_DAYS", "400"))
SEAL_LAG = timedelta(minutes=2)
MAX_ROWS = 50_000
GENESIS = "0" * 64
FIELDS = ["id", "user_id", "tenant_id", "action_type", "resource_type", "resource_id", "details", "ip_address",
          "user_agent", "timestamp", "customer_id"]


def _iso(t: Any) -> str:
    if isinstance(t, datetime):
        t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        return t.astimezone(timezone.utc).isoformat(timespec="milliseconds")
    return str(t)


def _ch(t: datetime) -> str:
    """A time as ClickHouse text, in the server's (UTC) clock, with milliseconds."""
    if t.tzinfo is not None:
        t = t.astimezone(timezone.utc).replace(tzinfo=None)
    return t.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def canonical(row: Dict[str, Any]) -> str:
    """One audit row as a stable line: sorted keys, times in UTC ISO 8601 with milliseconds."""
    return json.dumps({k: (_iso(v) if k == "timestamp" else (v if v is None else str(v))) for k, v in row.items()},
                      sort_keys=True, ensure_ascii=False, separators=(",", ":"))


@dataclass
class Segment:
    customer_id: str
    seq: int
    object_key: str
    version_id: str
    first_ts: datetime
    last_ts: datetime
    last_id: str
    rows: int
    sha256: str
    prev_sha256: str
    retain_until: datetime

    def public(self) -> Dict[str, Any]:
        out = asdict(self)
        for k in ("first_ts", "last_ts", "retain_until"):
            out[k] = _iso(out[k])
        return out


def build(customer_id: str, seq: int, prev_sha: str, rows: List[Dict[str, Any]], now: datetime) -> tuple:
    """(body bytes, sha256) of a segment."""
    header = {"logforge_audit_segment": 1, "customer_id": customer_id, "seq": seq, "prev_sha256": prev_sha,
              "rows": len(rows), "first": _iso(rows[0]["timestamp"]), "last": _iso(rows[-1]["timestamp"]),
              "sealed_at": _iso(now)}
    body = (json.dumps(header, sort_keys=True, separators=(",", ":")) + "\n"
            + "".join(canonical(r) + "\n" for r in rows)).encode()
    return body, hashlib.sha256(body).hexdigest()


def parse(body: bytes) -> tuple:
    lines = body.decode().splitlines()
    return json.loads(lines[0]), lines[1:]


class LockedBucket:
    """The write-once bucket (boto3). Created with Object Lock on first use."""

    def __init__(self, bucket: str = BUCKET, client=None):
        self.bucket = bucket
        if client is None:
            import boto3

            endpoint = os.getenv("LOGFORGE_S3_ENDPOINT") or f"http://{os.getenv('MINIO_ENDPOINT', 'minio:9000')}"
            client = boto3.client("s3", endpoint_url=endpoint, region_name=os.getenv("LOGFORGE_S3_REGION", "us-east-1"),
                                  aws_access_key_id=os.getenv("LOGFORGE_S3_ACCESS_KEY") or os.getenv("MINIO_ACCESS_KEY"),
                                  aws_secret_access_key=os.getenv("LOGFORGE_S3_SECRET_KEY") or os.getenv("MINIO_SECRET_KEY"))
        self.s3 = client

    def ensure(self) -> None:
        try:
            self.s3.head_bucket(Bucket=self.bucket)
        except Exception:
            self.s3.create_bucket(Bucket=self.bucket, ObjectLockEnabledForBucket=True)
        lock = self.s3.get_object_lock_configuration(Bucket=self.bucket).get("ObjectLockConfiguration", {})
        if lock.get("ObjectLockEnabled") != "Enabled":
            raise RuntimeError(f"bucket {self.bucket} has no Object Lock: audit segments would not be immutable")

    def put(self, key: str, body: bytes, retain_until: datetime) -> str:
        r = self.s3.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType="application/x-ndjson",
                               ObjectLockMode="COMPLIANCE", ObjectLockRetainUntilDate=retain_until,
                               ChecksumAlgorithm="SHA256")
        return r.get("VersionId", "")

    def get(self, key: str, version_id: str) -> bytes:
        kwargs = {"VersionId": version_id} if version_id else {}
        return self.s3.get_object(Bucket=self.bucket, Key=key, **kwargs)["Body"].read()

    def retention(self, key: str, version_id: str) -> Dict[str, Any]:
        kwargs = {"VersionId": version_id} if version_id else {}
        return self.s3.get_object_retention(Bucket=self.bucket, Key=key, **kwargs).get("Retention", {})


SEGMENT_COLUMNS = ["customer_id", "seq", "object_key", "version_id", "first_ts", "last_ts", "last_id", "rows",
                   "sha256", "prev_sha256", "retain_until"]


class AuditChain:
    def __init__(self, client, bucket: LockedBucket, now=lambda: datetime.now(timezone.utc)):
        self.client, self.bucket, self.now = client, bucket, now

    def segments(self, customer_id: str) -> List[Segment]:
        rows = self.client.query(f"SELECT {', '.join(SEGMENT_COLUMNS)} FROM audit_segments_mt "
                                 "WHERE customer_id = {c:String} ORDER BY seq", parameters={"c": customer_id}).result_rows
        return [Segment(*r) for r in rows]

    def tenants_with_new_rows(self) -> List[str]:
        rows = self.client.query(
            "SELECT DISTINCT a.customer_id FROM enterprise_audit_logs_mt AS a LEFT JOIN "
            "(SELECT customer_id, max(last_ts) AS sealed FROM audit_segments_mt GROUP BY customer_id) AS s "
            "ON a.customer_id = s.customer_id WHERE a.timestamp > s.sealed AND a.timestamp < toDateTime64({cut:String}, 3)",
            parameters={"cut": _ch(self.now() - SEAL_LAG)}).result_rows
        return [r[0] for r in rows]

    def _rows(self, customer_id: str, after_ts: Optional[datetime], after_id: str, until: Optional[datetime] = None,
              limit: int = MAX_ROWS) -> List[Dict[str, Any]]:
        where = ["customer_id = {c:String}"]
        params: Dict[str, Any] = {"c": customer_id, "limit": limit}
        if after_ts is not None:
            # as text: a DateTime64 parameter loses its milliseconds on the way (clickhouse-connect)
            where.append("(timestamp > toDateTime64({ts:String}, 3) OR (timestamp = toDateTime64({ts:String}, 3) "
                         "AND id > {id:String}))")
            params.update(ts=_ch(after_ts), id=after_id)
        if until is not None:
            where.append("timestamp < toDateTime64({until:String}, 3)")
            params["until"] = _ch(until)
        rows = self.client.query(f"SELECT {', '.join(FIELDS)} FROM enterprise_audit_logs_mt WHERE {' AND '.join(where)} "
                                 "ORDER BY timestamp, id LIMIT {limit:UInt32}", parameters=params).result_rows
        return [dict(zip(FIELDS, r)) for r in rows]

    def seal(self, customer_id: str) -> Optional[Segment]:
        """Seal the tenant's next segment, if it has rows old enough. One segment per call."""
        done = self.segments(customer_id)
        last = done[-1] if done else None
        rows = self._rows(customer_id, last.last_ts if last else None, last.last_id if last else "",
                          until=self.now() - SEAL_LAG)
        if not rows:
            return None
        seq = (last.seq + 1) if last else 1
        prev = last.sha256 if last else GENESIS
        now = self.now()
        body, sha = build(customer_id, seq, prev, rows, now)
        key = f"{customer_id}/{seq:010d}-{sha[:12]}.jsonl"
        retain = now + timedelta(days=RETENTION_DAYS)
        version = self.bucket.put(key, body, retain)
        seg = Segment(customer_id, seq, key, version, rows[0]["timestamp"], rows[-1]["timestamp"], rows[-1]["id"],
                      len(rows), sha, prev, retain)
        self.client.insert("audit_segments_mt", [[getattr(seg, c) for c in SEGMENT_COLUMNS]],
                           column_names=SEGMENT_COLUMNS)
        return seg

    def seal_all(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for tenant in self.tenants_with_new_rows():
            while (seg := self.seal(tenant)) is not None:
                out[tenant] = out.get(tenant, 0) + seg.rows
                if seg.rows < MAX_ROWS:
                    break
        return out

    def verify(self, customer_id: str) -> Dict[str, Any]:
        problems: List[Dict[str, Any]] = []
        prev, checked_rows = GENESIS, 0
        segs = self.segments(customer_id)
        for i, seg in enumerate(segs):
            where = {"seq": seg.seq, "key": seg.object_key}
            try:
                body = self.bucket.get(seg.object_key, seg.version_id)
            except Exception as e:  # noqa: BLE001
                problems.append({**where, "problem": "missing", "detail": type(e).__name__})
                prev = seg.sha256
                continue
            sha = hashlib.sha256(body).hexdigest()
            header, lines = parse(body)
            if sha != seg.sha256:
                problems.append({**where, "problem": "altered", "detail": "the object doesn't hash to the index"})
            if header.get("prev_sha256") != prev or seg.prev_sha256 != prev or header.get("seq") != i + 1:
                problems.append({**where, "problem": "chain_broken", "detail": "it doesn't follow the previous segment"})
            retention = self.bucket.retention(seg.object_key, seg.version_id)
            if retention.get("Mode") != "COMPLIANCE":
                problems.append({**where, "problem": "not_locked", "detail": f"retention {retention or 'none'}"})
            # the database against the sealed copy
            before = segs[i - 1] if i else None
            live = self._rows(customer_id, before.last_ts if before else None, before.last_id if before else "",
                              limit=MAX_ROWS + 1)
            live = [r for r in live if (r["timestamp"], r["id"]) <= (seg.last_ts, seg.last_id)]
            sealed = set(lines)
            now_lines = {canonical(r) for r in live}
            if sealed - now_lines:
                problems.append({**where, "problem": "database_changed",
                                 "detail": f"{len(sealed - now_lines)} sealed row(s) changed or deleted in ClickHouse"})
            if now_lines - sealed:
                problems.append({**where, "problem": "unsealed",
                                 "detail": f"{len(now_lines - sealed)} row(s) in ClickHouse that this segment lacks"})
            checked_rows += len(lines)
            prev = seg.sha256
        return {"customer_id": customer_id, "segments": len(segs), "rows": checked_rows, "ok": not problems,
                "problems": problems, "head_sha256": prev, "verified_at": _iso(self.now())}
