"""
Purge on request against ClickHouse and object storage (migration 057; apps/api/privacy/purge.py):
a subject's log lines, entities, alerts and an archived Parquet day go, everyone else's stay, the
tenant boundary holds, cases are reported not deleted, and the identifiers are forgotten when done.
Skipped without LOGFORGE_TEST_CLICKHOUSE, unless LOGFORGE_REQUIRE_CLICKHOUSE is set.
"""

import os
import time as _time
import uuid
from datetime import date, datetime, time, timedelta, timezone

import pytest
from test_logql_pipeline_live import _client
from test_storage_tiers_live import COLUMNS

SUBJECT = "dana.privacy@acme.test"


@pytest.fixture(scope="module")
def stack():
    client = _client()
    if client is None or not client.query("EXISTS TABLE privacy_purges_mt").result_rows[0][0]:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            pytest.fail("ClickHouse with migration 057 is required")
        pytest.skip("ClickHouse with migration 057 not reachable")
    os.environ.setdefault("LOGFORGE_S3_ENDPOINT", "http://localhost:9003")
    os.environ.setdefault("LOGFORGE_S3_ACCESS_KEY", "minio")
    os.environ.setdefault("LOGFORGE_S3_SECRET_KEY", "minio123")
    import storage_tiers as st
    import tier_manager as tm

    cfg = st.load_config()
    objects = tm.S3Objects(cfg.archive_bucket)
    try:
        objects.ensure_buckets(cfg.archive_bucket)
    except Exception as e:
        if os.getenv("LOGFORGE_REQUIRE_CLICKHOUSE"):
            raise
        pytest.skip(f"object storage is not reachable: {e}")
    return client, objects, tm.TierManager(client, objects, cfg), cfg


def _delete(client, table, where, params):
    """A test cleanup bound to the partitions it touches (a whole-table mutation rewrites everyone's parts)."""
    for (pid,) in client.query(f"SELECT DISTINCT _partition_id FROM {table} WHERE {where}", parameters=params).result_rows:
        client.command(f"ALTER TABLE {table} DELETE IN PARTITION ID '{pid}' WHERE {where} SETTINGS mutations_sync = 2",
                       parameters=params)


def _line(tenant, at, msg, user="", attrs="{}", ip="10.0.0.1"):
    return [at, "h1", "api", "info", msg, "", "", attrs, 200, ip, user, at, 6, 16, "v1", tenant]


def test_purge_end_to_end(stack):
    from privacy import purge as pg

    client, objects, mgr, cfg = stack
    tenant, other = f"purge-{uuid.uuid4().hex[:8]}", f"purge-other-{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = date.today() - timedelta(days=200)
    at_old = datetime.combine(old, time(12), tzinfo=timezone.utc)
    client.insert("logs_raw_mt", [
        _line(tenant, now, f"login ok for {SUBJECT}"),
        _line(tenant, now, "password change", user=SUBJECT),
        _line(tenant, now, "api call", attrs=f'{{"actor": "{SUBJECT}"}}'),
        _line(tenant, now, "login ok for sam@acme.test"),
        _line(tenant, now, f"attrs mention {SUBJECT}x but not exactly", attrs=f'{{"actor": "{SUBJECT}x"}}'),
        _line(other, now, f"login ok for {SUBJECT}"),
        _line(tenant, at_old, f"archived line for {SUBJECT}"),
        _line(tenant, at_old, "archived line for someone else"),
    ], column_names=COLUMNS)
    # archive the old day the way retention does, then remove it from the hot table
    assert mgr.archive_day(tenant, cfg.data_types["logs"], old, 2) == 2
    _delete(client, "logs_raw_mt", "customer_id = {t:String} AND toDate(ts) = {d:Date}", {"t": tenant, "d": old.isoformat()})
    client.insert("entities_mt", [[tenant, "user", SUBJECT, now, now, 3], [tenant, "user", "sam@acme.test", now, now, 1]],
                  column_names=["customer_id", "entity_type", "value", "first_seen", "last_seen", "events"])
    case_id = uuid.uuid4().hex
    client.insert("cases_mt", [[tenant, case_id, "Suspicious login", f"Seen for {SUBJECT}"]],
                  column_names=["tenant_id", "id", "title", "description"])

    store = pg.PurgeStore(client)
    service = pg.Purges(store, pg.Purger(client, objects))
    with pytest.raises(pg.PurgeError, match="too short"):
        service.plan(tenant, "admin1", ["dana"], "DSAR-2026-114 erasure request")
    plan = service.plan(tenant, "admin1", [SUBJECT.upper()], "DSAR-2026-114 erasure request")
    assert plan.before["logs_raw_mt"] == 3 and plan.before["entities_mt"] >= 1  # also written by the entity view
    assert list(plan.archives.values()) == [1]
    assert plan.reported == {"cases_mt": [case_id]}
    raw = client.query("SELECT sealed_terms, term_hashes FROM privacy_purges_mt WHERE id = {id:String}",
                       parameters={"id": plan.id}).result_rows[0]
    assert SUBJECT not in raw[0] and raw[1]

    with pytest.raises(pg.PurgeError, match="second person"):
        service.approve(tenant, plan.id, "admin1")
    running = service.approve(tenant, plan.id, "admin2")
    assert running.status == "running", running.error
    deadline = _time.time() + 600  # mutations run in ClickHouse's background pool, after any queued before them
    while True:
        done = service.check(tenant, plan.id)
        if done.status == "completed" or _time.time() > deadline:
            break
        _time.sleep(2)
    assert done.status == "completed", done.after
    assert not any(done.after.values())

    left = [r[0] for r in client.query("SELECT msg FROM logs_raw_mt WHERE customer_id = {t:String} ORDER BY msg",
                                       parameters={"t": tenant}).result_rows]
    assert left == ["attrs mention dana.privacy@acme.testx but not exactly", "login ok for sam@acme.test"]
    assert client.query("SELECT count() FROM logs_raw_mt WHERE customer_id = {t:String}",
                        parameters={"t": other}).result_rows[0][0] == 1  # another tenant's data is untouched
    key = next(iter(plan.archives))
    archived = [r[0] for r in client.query(f"SELECT msg FROM s3(logforge_archive, filename = '{key}', "
                                           "format = 'Parquet')").result_rows]
    assert archived == ["archived line for someone else"]
    assert client.query("SELECT count() FROM cases_mt WHERE tenant_id = {t:String}",
                        parameters={"t": tenant}).result_rows[0][0] == 1  # reported, not deleted
    final = store.get(tenant, plan.id)
    assert final.sealed_terms == "" and final.approved_by == "admin2" and final.term_hashes == plan.term_hashes

    for t in (tenant, other):
        _delete(client, "logs_raw_mt", "customer_id = {t:String}", {"t": t})
        _delete(client, "entities_mt", "customer_id = {t:String}", {"t": t})
    _delete(client, "cases_mt", "tenant_id = {t:String}", {"t": tenant})
    objects.delete(key)
