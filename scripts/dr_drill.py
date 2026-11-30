#!/usr/bin/env python3
"""
Disaster-recovery drill (enterprise plan Phase 6, reliability; docs/deployment.md#disaster-recovery):
lose the whole database while events arrive, restore the latest backup into a new one, and measure
what the plan promises: RPO <= 5 minutes (events lost) and RTO <= 1 hour (time back to serving).

  1. A drill database gets the log table's schema; a loader inserts numbered events continuously.
  2. A full backup, then an incremental one every `--interval` seconds (logforge_backups in S3), the
     way the backup CronJob runs.
  3. After `--duration` seconds the site is lost: loading stops, the database is dropped.
  4. The newest backup is restored into a new database and verified against its manifest.

RPO is the time between the loss and the newest event the restore holds; RTO is from the loss to a
verified restore (restore and verify; detection of the outage and a new stack aren't timed here).
A monthly workflow runs it (.github/workflows/dr-drill.yml); `tests/test_dr_drill_live.py` runs a
short one in CI.

    python scripts/dr_drill.py [--interval 60] [--duration 600] [--out result.json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "apps" / "api"))

RPO_TARGET_S = 300
RTO_TARGET_S = 3600


def _loader(client, database: str, stop: threading.Event, acked: Dict[str, Any], rate: float) -> None:
    """Insert one numbered event every 1/rate seconds; `acked` holds the newest acknowledged one."""
    seq = 0
    while not stop.is_set():
        seq += 1
        now = datetime.now(timezone.utc)
        try:
            client.insert(f"{database}.logs_raw_mt",
                          [[now, "dr-host", "dr", "info", f"drill event {seq}", "", "", "{}", 0, "", "", now, 6, 16,
                            "v1", "dr-drill"]],
                          column_names=["ts", "host", "service", "level", "msg", "trace_id", "span_id", "attrs",
                                        "status", "src_ip", "user_id", "ingested_at", "severity_num", "facility",
                                        "parser_version", "customer_id"])
            acked.update(seq=seq, at=now)
        except Exception as e:  # noqa: BLE001 - the drill counts failed writes
            acked["errors"] = acked.get("errors", 0) + 1
            acked["last_error"] = str(e)[:200]
        stop.wait(1 / rate)


def drill(client, objects, interval_s: float = 60, duration_s: float = 600, rate: float = 20,
          database: str = "", source_table: str = "logforge.logs_raw_mt", loader_client=None) -> Dict[str, Any]:
    """`loader_client`: a second client for the loader thread (a client is one session, not thread-safe)."""
    import backup

    database = database or f"dr_drill_{uuid.uuid4().hex[:8]}"
    restored = f"{database}_restored"
    run = uuid.uuid4().hex[:8]
    client.command(f"CREATE DATABASE {database}")
    client.command(f"CREATE TABLE {database}.logs_raw_mt AS {source_table}")
    stop, acked = threading.Event(), {"seq": 0, "at": None}
    loader = threading.Thread(target=_loader, args=(loader_client or client, database, stop, acked, rate),
                              daemon=True)
    backups, base = [], None
    began = time.monotonic()
    try:
        loader.start()
        time.sleep(min(interval_s, 2))
        while True:
            name = f"dr-{run}-{len(backups):03d}"
            t0 = time.monotonic()
            backup.create(client, objects, database, name, base=base)
            backups.append({"name": name, "incremental": base is not None, "seconds": round(time.monotonic() - t0, 2),
                            "at": datetime.now(timezone.utc).isoformat()})
            base = name
            if time.monotonic() - began + interval_s > duration_s:
                break
            time.sleep(interval_s)
        time.sleep(max(0.0, duration_s - (time.monotonic() - began)))
        # the site is lost
        stop.set()
        loader.join(5)
        lost_at = datetime.now(timezone.utc)
        lost_clock = time.monotonic()
        last_acked = dict(acked)
        client.command(f"DROP DATABASE {database} SYNC")
        # recovery: the newest backup into a new database
        result = backup.restore(client, objects, backups[-1]["name"], as_database=restored)
        check = backup.verify(client, objects, backups[-1]["name"], database=restored)
        rto = time.monotonic() - lost_clock
        newest, count = client.query(f"SELECT max(ts), count() FROM {restored}.logs_raw_mt").result_rows[0]
        newest = newest.replace(tzinfo=timezone.utc) if newest.tzinfo is None else newest
        rpo = (lost_at - newest).total_seconds()
        return {
            "interval_s": interval_s, "duration_s": duration_s, "rate_per_s": rate, "backups": backups,
            "acknowledged_events": last_acked["seq"], "write_errors": last_acked.get("errors", 0),
            "restored_events": int(count), "events_lost": int(last_acked["seq"] - count),
            "restore_status": result["status"], "verified": check["ok"],
            "rpo_s": round(rpo, 1), "rto_s": round(rto, 1),
            "rpo_ok": rpo <= RPO_TARGET_S, "rto_ok": rto <= RTO_TARGET_S,
            "targets": {"rpo_s": RPO_TARGET_S, "rto_s": RTO_TARGET_S},
        }
    finally:
        stop.set()
        for db in (database, restored):
            client.command(f"DROP DATABASE IF EXISTS {db} SYNC")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--interval", type=float, default=60, help="seconds between incremental backups")
    parser.add_argument("--duration", type=float, default=600, help="seconds of load before the loss")
    parser.add_argument("--rate", type=float, default=20, help="events per second")
    parser.add_argument("--out")
    args = parser.parse_args()
    import clickhouse_connect

    import backup

    host, _, port = os.getenv("LOGFORGE_TEST_CLICKHOUSE", "localhost:8123").partition(":")

    def connect():
        return clickhouse_connect.get_client(host=host, port=int(port or 8123),
                                             username=os.getenv("CLICKHOUSE_USER", "logforge"),
                                             password=os.getenv("CLICKHOUSE_PASSWORD", "logforge123"))

    objects = backup.S3Manifests()
    from tier_manager import S3Objects

    S3Objects(objects.bucket).ensure_buckets(objects.bucket)
    result = drill(connect(), objects, args.interval, args.duration, args.rate, loader_client=connect())
    text = json.dumps(result, indent=2, default=str)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n")
    return 0 if result["verified"] and result["rpo_ok"] and result["rto_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
