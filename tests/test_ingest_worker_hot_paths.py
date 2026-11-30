"""
The ingest worker's per-event work (docs/benchmarks/README.md, ingest speed): a field name's mapping is worked
out once (the configuration doesn't change after loading) and gives what working it out each time gives; the
alert processor converts a batch's logs once, not once per alert rule, and not at all for a tenant without
alert rules.
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

from field_mapper import FieldMapper  # noqa: E402


NAMES = ["src_ip", "SourceIP", "log_user", "usr", "dst_port", "event_msg", "cmd_line", "proc_name", "Message",
         "hostname", "whatever_field", "audit_action", "x"]


def test_memoized_field_names_map_as_before():
    mapper = FieldMapper()
    fresh = {(n, h): mapper._map_field_name(n, h) for n in NAMES for h in (None, "windows", "nginx")}
    for _ in range(2):
        assert {(n, h): mapper._map_single_field(n, h) for n in NAMES for h in (None, "windows", "nginx")} == fresh
    assert len(mapper._name_memo) == len(fresh)


def test_the_name_memo_is_bounded():
    mapper = FieldMapper()
    mapper._NAME_MEMO_MAX = 10
    for i in range(25):
        mapper._map_single_field(f"field_{i}")
    assert len(mapper._name_memo) <= 10


def test_event_types_are_detected_with_the_precompiled_patterns():
    mapper = FieldMapper()
    patterns = mapper.value_mappings.get("event_type_patterns") or {}
    assert patterns and [t for t, _ in mapper._event_patterns] == list(patterns)
    event_type, regexes = next(iter(patterns.items()))
    import re

    sample = next(p for p in regexes if re.fullmatch(r"[a-z ]+", p)) if any(
        re.fullmatch(r"[a-z ]+", p) for p in regexes) else None
    if sample:
        out = mapper.normalize_log_entry({"message": f"xx {sample} yy"}).mapped_fields
        assert out["event_type"] == event_type


class _Cache:
    def __init__(self, rules):
        self.rules = rules

    async def get_customer_rules(self, customer_id):
        return self.rules


def _processor(rules):
    from events.management.processors.alert_processor import AlertProcessor

    p = AlertProcessor.__new__(AlertProcessor)
    p.cache_manager = _Cache(rules)
    return p


def test_no_alert_rules_no_conversion():
    p = _processor([])
    calls = []

    async def prepare(logs):
        calls.append(logs)
        return []

    p._prepare_logs = prepare
    assert asyncio.run(p.process_log_batch({"customer_id": "t", "logs": [{"message": "a"}]})) is True
    assert calls == []


def test_logs_are_converted_once_per_batch_not_per_rule():
    p = _processor([{"id": "r1"}, {"id": "r2"}, {"id": "r3"}])
    conversions, seen = [], []

    async def prepare(logs):
        return list(logs)

    def to_dict(log):
        conversions.append(log)
        return dict(log)

    async def single(rule, logs, customer_id, log_dicts=None):
        seen.append(log_dicts)
        return False

    p._prepare_logs, p._logentry_to_dict, p._process_single_rule = prepare, to_dict, single
    logs = [{"message": "a"}, {"message": "b"}]
    assert asyncio.run(p.process_log_batch({"customer_id": "t", "logs": logs})) is True
    assert len(conversions) == 2 and len(seen) == 3 and all(s is seen[0] for s in seen)


def test_session_activity_is_written_at_most_every_five_minutes():
    from services import user_service as us

    us._activity_written.clear()
    assert us._activity_due("tok", now=1000.0) is True
    assert us._activity_due("tok", now=1000.0 + us.SESSION_ACTIVITY_EVERY_S - 1) is False
    assert us._activity_due("other", now=1001.0) is True
    assert us._activity_due("tok", now=1000.0 + us.SESSION_ACTIVITY_EVERY_S) is True


def test_quota_sync_lists_tenants_from_recent_ingestion_stats_not_a_log_scan(monkeypatch):
    import importlib
    import types
    from datetime import datetime, timedelta, timezone

    # The module builds a global service at import, which connects to ClickHouse: stub what it builds.
    stub = types.SimpleNamespace(DatabaseLayer=lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "database_layer", stub)
    tenant_stub = types.SimpleNamespace(TenantService=lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "services.tenant_service", tenant_stub)
    monkeypatch.delitem(sys.modules, "services.storage_quota_sync_service", raising=False)
    module = importlib.import_module("services.storage_quota_sync_service")
    monkeypatch.delitem(sys.modules, "services.storage_quota_sync_service")
    StorageQuotaSyncService = module.StorageQuotaSyncService

    seen = []

    class Db:
        async def execute_query(self, query, params):
            seen.append((" ".join(query.split()), params))
            return []

    svc = StorageQuotaSyncService.__new__(StorageQuotaSyncService)
    svc.db = Db()
    old = datetime.now(timezone.utc) - timedelta(days=9)
    svc._last_refresh_times = {"t1": old, "t2": datetime.now(timezone.utc)}
    asyncio.run(svc.sync_all_tenant_storage_quotas())
    (query, params), = seen
    assert "FROM ingestion_stats_mt" in query and "logs_raw_mt" not in query
    assert params["since"] == old  # never later than a tenant's own last refresh
