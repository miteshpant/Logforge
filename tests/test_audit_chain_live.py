"""
Immutable audit log against ClickHouse and MinIO with Object Lock (migration 058, apps/api/audit_chain.py):
sealed segments can't be deleted, the chain verifies, and changing the database afterwards, or a
row arriving late, is reported. Skipped without LOGFORGE_TEST_CLICKHOUSE, unless LOGFORGE_REQUIRE_CLICKHOUSE.
"""

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from test_logql_pipeline_live import _client

AUDIT_COLUMNS = ["id", "user_id", "tenant_id", "action_type", "resource_type", "resource_id", "details", "ip_address",
                 "user_agent", "timestamp", "customer_id"]


@pytest.fixture(scope="module")
def chain():
    client = _client()
    if client is None or not client.query("EXISTS TABLE audit_segments_mt").result_rows[0][0]:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse with migration 058 is required")
        pytest.skip("ClickHouse with migration 058 not reachable")
    os.environ.setdefault("LOGFORGE_S3_ENDPOINT", "http://localhost:9003")
    os.environ.setdefault("LOGFORGE_S3_ACCESS_KEY", "minio")
    os.environ.setdefault("LOGFORGE_S3_SECRET_KEY", "minio123")
    import audit_chain as ac

    ac.RETENTION_DAYS = 1  # test objects stay locked for a day only
    bucket = ac.LockedBucket("logforge-audit-test")
    try:
        bucket.ensure()
    except Exception as e:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            raise
        pytest.skip(f"object storage with Object Lock is not reachable: {e}")
    return client, ac, bucket


def _rows(tenant, n, at):
    return [[uuid.uuid4().hex, f"user-{i}", tenant, "update", "rule", f"r{i}", f'{{"n": {i}}}', "10.0.0.1", "ua",
             at + timedelta(seconds=i), tenant] for i in range(n)]


def test_seal_verify_and_tamper(chain):
    client, ac, bucket = chain
    tenant = f"audit-{uuid.uuid4().hex[:8]}"
    ten_min_ago = datetime.now(timezone.utc) - timedelta(minutes=10)
    client.insert("enterprise_audit_logs_mt", _rows(tenant, 5, ten_min_ago), column_names=AUDIT_COLUMNS)
    c = ac.AuditChain(client, bucket)
    assert tenant in c.tenants_with_new_rows()
    first = c.seal(tenant)
    assert first.seq == 1 and first.rows == 5 and first.prev_sha256 == ac.GENESIS
    assert c.seal(tenant) is None  # nothing new
    client.insert("enterprise_audit_logs_mt", _rows(tenant, 3, ten_min_ago + timedelta(minutes=1)),
                  column_names=AUDIT_COLUMNS)
    second = c.seal(tenant)
    assert second.seq == 2 and second.rows == 3 and second.prev_sha256 == first.sha256
    report = c.verify(tenant)
    assert report["ok"], report["problems"]
    assert report["segments"] == 2 and report["rows"] == 8 and report["head_sha256"] == second.sha256

    # the object can't be removed or overwritten in place
    with pytest.raises(Exception, match="WORM|AccessDenied|InvalidRequest"):
        bucket.s3.delete_object(Bucket=bucket.bucket, Key=first.object_key, VersionId=first.version_id)

    # someone edits the database afterwards
    client.command("ALTER TABLE enterprise_audit_logs_mt UPDATE details = '{\"n\": 999}' "
                   "WHERE customer_id = {t:String} AND resource_id = 'r1' SETTINGS mutations_sync = 2",
                   parameters={"t": tenant})
    problems = c.verify(tenant)["problems"]
    assert {p["problem"] for p in problems} == {"database_changed", "unsealed"}
    assert {p["seq"] for p in problems} == {1, 2}  # r1 is in both segments' windows of rows

    # a row arriving late, older than what's sealed
    client.insert("enterprise_audit_logs_mt", _rows(tenant, 1, ten_min_ago - timedelta(minutes=5)),
                  column_names=AUDIT_COLUMNS)
    late = [p for p in c.verify(tenant)["problems"] if p["problem"] == "unsealed" and p["seq"] == 1]
    assert late and "2 row(s)" in late[0]["detail"]

    # a forged index entry pointing at another object breaks the chain
    client.insert("audit_segments_mt", [[tenant, 3, first.object_key, first.version_id, first.first_ts, first.last_ts,
                                         first.last_id, first.rows, first.sha256, "f" * 64, first.retain_until]],
                  column_names=ac.SEGMENT_COLUMNS)
    assert "chain_broken" in {p["problem"] for p in c.verify(tenant)["problems"] if p["seq"] == 3}
