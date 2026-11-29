"""
A short disaster-recovery drill (scripts/dr_drill.py): events arrive, a full backup then incremental
ones every 5 s, the database is lost, the newest backup is restored into a new one. What's restored
is exactly what the newest backup held, the RPO is at most an interval (plus the backup's own time),
and the restore is verified. The monthly workflow runs the full-length drill. Needs ClickHouse and
object storage (LOGFORGE_TEST_CLICKHOUSE).
"""

import os
import sys

import pytest

sys.path[:0] = [os.path.join(os.path.dirname(__file__), "..", "scripts"), os.path.dirname(__file__)]

from test_backup_live import stack  # noqa: E402,F401 - the fixture


def test_a_short_drill_meets_its_rpo_and_restores_what_was_backed_up(stack):  # noqa: F811
    client, objects, _backup = stack
    import dr_drill
    from test_logql_pipeline_live import _client

    r = dr_drill.drill(client, objects, interval_s=5, duration_s=14, rate=20, loader_client=_client())
    assert r["verified"] and r["restore_status"] in ("RESTORED", "done", "")  # verify compared to the manifest
    assert len(r["backups"]) >= 2 and not r["backups"][0]["incremental"] and r["backups"][1]["incremental"]
    assert r["acknowledged_events"] > 100 and r["write_errors"] == 0
    assert 0 < r["restored_events"] <= r["acknowledged_events"]
    # at most one interval of events (plus the newest backup's own run and the tail after it) is lost
    assert r["rpo_s"] <= 5 + r["backups"][-1]["seconds"] + 5, r
    assert r["rpo_ok"] and r["rto_ok"]
    assert client.query("SELECT count() FROM system.databases WHERE name LIKE 'dr_drill_%'").result_rows[0][0] == 0
