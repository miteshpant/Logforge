"""
Time (and profile) the Sigma detection stage on one batch, outside the worker.

    # once: save a tenant's rules from the running stack
    CLICKHOUSE_HOST=localhost CLICKHOUSE_PORT=8124 \
      python tests/bench/sigma_batch_profile.py --dump-rules rules.json --tenant <id>
    # then, as often as needed
    python tests/bench/sigma_batch_profile.py --rules rules.json [--events 500] [--profile]

Events look like the ingest benchmark's (tests/bench/ingest_bench.py), already
normalized, as the worker's detection stage receives them. Detections are not
published. Results: docs/benchmarks/profiles/.
"""

import argparse
import asyncio
import cProfile
import json
import logging
import os
import pstats
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "apps", "api"))


async def dump_rules(path: str, tenant: str) -> None:
    from events.management.cache.sigma_rule_cache import SigmaRuleCache

    rules = await SigmaRuleCache().get_customer_rules(tenant, include_defaults=True)
    with open(path, "w") as f:
        json.dump(rules, f, default=str)
    print(f"{len(rules)} rules -> {path}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--rules")
    p.add_argument("--dump-rules")
    p.add_argument("--tenant", default="d1aad1f4-7def-4dbd-8d89-56b19d01ec98")
    p.add_argument("--events", type=int, default=500)
    p.add_argument("--profile", action="store_true")
    a = p.parse_args()
    if a.dump_rules:
        asyncio.run(dump_rules(a.dump_rules, a.tenant))
        return
    logging.disable(logging.WARNING)

    from correlation import CorrelationStore
    from services.high_performance_normalizer import normalize_log_fast
    from sigma_engine import SigmaConditionEvaluator, SigmaRuleEngine

    rules = json.load(open(a.rules))
    logs = [normalize_log_fast({
        "timestamp": "2026-11-28T18:14:54.993690+00:00", "hostname": f"host-{i % 8}", "service": "bench-0",
        "level": "info", "message": f"GET /api/orders/{i} 200 12ms user=u{i % 5}",
        "attrs": {"path": "/api/orders", "status": 200}}, a.tenant) for i in range(a.events)]

    engine = SigmaRuleEngine.__new__(SigmaRuleEngine)  # no database
    engine.condition_evaluator = SigmaConditionEvaluator()
    engine.correlation_store = CorrelationStore()

    async def publish(_):
        pass

    engine._publish_detection_event = publish

    def run():
        return asyncio.run(engine.evaluate_logs_against_rules(logs, rules, a.tenant, logs_normalized=True))

    run()  # warm caches
    began = time.perf_counter()
    run()
    print(f"{a.events} events x {len(rules)} rules: {time.perf_counter() - began:.3f} s")
    if a.profile:
        prof = cProfile.Profile()
        prof.enable()
        run()
        prof.disable()
        pstats.Stats(prof).sort_stats("cumulative").print_stats(28)


if __name__ == "__main__":
    main()
