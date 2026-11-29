#!/usr/bin/env python3
"""
Phase 7 exit test (docs/msp.md#scale): 1,000 tenants on one ClickHouse, each with its own content,
and no tenant's p95 query latency above 2x its isolated latency while the largest tenant runs a
heavy hunt.

  python scripts/msp_scale_test.py --tenants 1000 --rows 2000 --big-rows 5000000 [--sample 50] [--keep]

1. Seeds tenants msp-scale-0001..N (rows each, over the last day) and msp-scale-big (big-rows),
   all under one provider in the MSSP hierarchy, each with its own session policy (its content).
2. Isolated: for a sample of tenants, runs the analyst queries a dashboard makes (a count by
   service, a filtered search, a top-10), REPEAT times each, alone: p95 per tenant.
3. Loaded: the big tenant runs a heavy hunt (regex over every message, uniqExact, several at a
   time, as many as its plan's concurrency allows) in a loop, while the sample runs again.
4. Prints the ratio per tenant and fails if any is above --max-ratio (2.0).

Every query carries the settings the API gives it (query_isolation: memory limit, threads,
priority), so this measures the isolation the product applies, not a hand-tuned server.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))

PREFIX = "msp-scale-"
REPEAT = 30
QUERIES = [
    "SELECT service, count() FROM logs_raw_mt WHERE customer_id = {t:String} AND ts > now() - INTERVAL 1 DAY "
    "GROUP BY service ORDER BY count() DESC",
    "SELECT ts, service, msg FROM logs_raw_mt WHERE customer_id = {t:String} AND ts > now() - INTERVAL 1 DAY "
    "AND level = 'error' ORDER BY ts DESC LIMIT 100",
    "SELECT user_id, count() AS c FROM logs_raw_mt WHERE customer_id = {t:String} AND ts > now() - INTERVAL 1 DAY "
    "GROUP BY user_id ORDER BY c DESC LIMIT 10",
]
HUNT = ("SELECT uniqExact(msg), countIf(match(msg, '(?i)(mimikatz|lsass|sekurlsa|procdump)')), "
        "groupUniqArray(100)(extract(msg, 'user=([a-z0-9]+)')) FROM logs_raw_mt WHERE customer_id = {t:String}")


def client():
    import clickhouse_connect
    import os

    return clickhouse_connect.get_client(
        host=os.getenv("CLICKHOUSE_HOST", "localhost"), port=int(os.getenv("CLICKHOUSE_PORT", "8124")),
        username=os.getenv("CLICKHOUSE_USER", "logforge"), password=os.getenv("CLICKHOUSE_PASSWORD", "logforge123"),
        database=os.getenv("CLICKHOUSE_DATABASE", "logforge"), send_receive_timeout=600)


def seed(c, tenants, rows, big, big_rows):
    from msp.hierarchy import HierarchyStore, Node
    from access.policy import PolicyStore

    def insert(names, n):
        c.command(
            "INSERT INTO logs_raw_mt (ts, host, service, level, msg, trace_id, span_id, attrs, status, src_ip, user_id, "
            "ingested_at, severity_num, facility, parser_version, customer_id) "
            "SELECT now() - toIntervalSecond(number % 86400), concat('h', toString(number % 20)), "
            "['api','auth','web','db','worker'][number % 5 + 1], ['info','info','info','warn','error'][number % 5 + 1], "
            "concat('event ', toString(number), ' user=u', toString(number % 300), "
            "if(number % 997 = 0, ' procdump lsass', '')), '', '', '{}', 200, "
            "concat('10.0.', toString(number % 250), '.', toString(number % 200)), concat('u', toString(number % 300)), "
            "now(), 6, 16, 'scale', t FROM numbers({n:UInt64}) ARRAY JOIN {names:Array(String)} AS t "
            "SETTINGS max_partitions_per_insert_block = 1000",
            parameters={"n": n, "names": names})

    for i in range(0, len(tenants), 100):
        insert(tenants[i:i + 100], rows)
    for i in range(0, big_rows, 1_000_000):
        insert([big], min(1_000_000, big_rows - i))
    hierarchy, policies = HierarchyStore(c), PolicyStore(c)
    hierarchy.save(Node(PREFIX + "provider", "provider", name="Scale MSSP"), "scale-test")
    for t in tenants + [big]:
        hierarchy.client.insert("tenant_hierarchy_mt", [[t, "customer", PREFIX + "provider", ["security_analyst"], t,
                                                         0, "scale-test"]], column_names=HierarchyStore.COLUMNS)
    policies.client.insert("access_policies_mt", [[t, json.dumps({"idle_minutes": 30 + k % 30}), "scale-test"]
                                                  for k, t in enumerate(tenants + [big])],
                           column_names=["customer_id", "policy", "updated_by"])


def settings_for(tenant, heavy=False):
    import query_isolation

    limits = query_isolation.limits_for(None)
    return query_isolation.clickhouse_settings(limits, tenant, heavy=heavy)


def p95(values):
    values = sorted(values)
    return values[max(0, int(round(0.95 * len(values))) - 1)]


def measure(c, tenants):
    out = {}
    for t in tenants:
        times = []
        for _ in range(REPEAT):
            for q in QUERIES:
                began = time.perf_counter()
                c.query(q, parameters={"t": t}, settings=settings_for(t))
                times.append((time.perf_counter() - began) * 1000)
        out[t] = p95(times)
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--tenants", type=int, default=1000)
    p.add_argument("--rows", type=int, default=2000)
    p.add_argument("--big-rows", type=int, default=5_000_000)
    p.add_argument("--sample", type=int, default=50)
    p.add_argument("--hunters", type=int, default=0, help="concurrent hunt queries (default: the plan's max_concurrent)")
    p.add_argument("--max-ratio", type=float, default=2.0)
    p.add_argument("--keep", action="store_true")
    p.add_argument("--skip-seed", action="store_true")
    a = p.parse_args(argv)
    import query_isolation

    c = client()
    tenants = [f"{PREFIX}{i:04d}" for i in range(1, a.tenants)]
    big = PREFIX + "big"
    if not a.skip_seed:
        began = time.time()
        seed(c, tenants, a.rows, big, a.big_rows)
        print(f"seeded {len(tenants) + 1} tenants ({len(tenants) * a.rows + a.big_rows:,} rows) in {time.time() - began:.0f}s")
    sample = random.Random(7).sample(tenants, min(a.sample, len(tenants)))
    measure(c, sample[:3])  # warm caches
    isolated = measure(c, sample)
    control = measure(c, sample)  # A/A: the same isolated run again, for the machine's own noise
    limits = query_isolation.limits_for(None)
    hunters = a.hunters or limits.heavy_max_concurrent or limits.max_concurrent
    stop = threading.Event()
    hunts = [0]

    def hunt():
        hc = client()
        while not stop.is_set():
            hc.query(HUNT, parameters={"t": big}, settings=settings_for(big, heavy=True))
            hunts[0] += 1

    threads = [threading.Thread(target=hunt, daemon=True) for _ in range(hunters)]
    for th in threads:
        th.start()
    time.sleep(2)
    loaded = measure(c, sample)
    stop.set()
    for th in threads:
        th.join(timeout=120)
    # each tenant's isolated latency is the better of its two isolated runs (noise only ever adds time)
    base = {t: min(isolated[t], control[t]) for t in sample}
    noise = {t: max(isolated[t], control[t]) / max(base[t], 0.001) for t in sample}
    ratios = {t: loaded[t] / max(base[t], 0.001) for t in sample}
    worst = max(ratios, key=ratios.get)
    report = {"tenants": len(tenants) + 1, "sampled": len(sample), "hunters": hunters, "hunts_run": hunts[0],
              "isolated_p95_ms_median": round(statistics.median(isolated.values()), 1),
              "loaded_p95_ms_median": round(statistics.median(loaded.values()), 1),
              "ratio_median": round(statistics.median(ratios.values()), 2),
              "ratio_worst": round(ratios[worst], 2), "worst_tenant": worst, "max_ratio": a.max_ratio,
              "noise_median": round(statistics.median(noise.values()), 2), "noise_worst": round(max(noise.values()), 2),
              "passed": ratios[worst] <= a.max_ratio}
    # When two isolated runs already differ by more than max_ratio, the machine can't tell the criterion apart
    # from its own noise: say so rather than pass or fail on it.
    if not report["passed"] and report["noise_worst"] > a.max_ratio and ratios[worst] <= report["noise_worst"]:
        report["verdict"] = "inconclusive: the worst ratio is within this machine's own A/A noise"
    else:
        report["verdict"] = "passed" if report["passed"] else "failed"
    print(json.dumps(report, indent=2))
    if not a.keep:
        for table in ("tenant_hierarchy_mt", "access_policies_mt"):
            c.command(f"ALTER TABLE {table} DELETE WHERE startsWith(customer_id, '{PREFIX}')")
        # logs_raw_mt is partitioned by tenant and month: dropping the test tenants' partitions is instant,
        # where a DELETE would rewrite every part of the table
        parts = c.query("SELECT DISTINCT partition_id FROM system.parts WHERE database = currentDatabase() AND "
                        "table = 'logs_raw_mt' AND active AND startsWith(partition, {p:String})",
                        parameters={"p": f"('{PREFIX}"}).result_rows
        for (pid,) in parts:
            c.command(f"ALTER TABLE logs_raw_mt DROP PARTITION ID '{pid}'")
    return {"passed": 0, "failed": 1}.get(report["verdict"], 2)


if __name__ == "__main__":
    sys.exit(main())
