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


def test_quiet_rule_evaluations_are_written_once_a_minute_with_their_count(monkeypatch):
    import types

    from events.management.processors import alert_processor as ap

    writes, states = [], {}

    class Dao:
        async def get_rule_state(self, rule_id, customer_id):  # parses state_data, as AlertDAO does
            import json

            state = states.get(rule_id)
            return dict(state, state_data=json.loads(state["state_data"])) if state else None

        async def update_rule_state(self, state):
            writes.append(state)
            states[state["rule_id"]] = state
            return True

    monkeypatch.setitem(sys.modules, "dao.alert_dao", types.SimpleNamespace(AlertDAO=Dao))
    ap._rule_state_pending.clear()
    p = ap.AlertProcessor.__new__(ap.AlertProcessor)
    clock = [1000.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])

    async def evaluate(**kw):
        await p._update_rule_state("r", "t", kw.get("triggered", False), kw.get("ok", True))

    asyncio.run(evaluate())                      # first: written (nothing written before)
    for _ in range(4):
        clock[0] += 1
        asyncio.run(evaluate())                  # quiet, within the minute: held back
    assert len(writes) == 1 and writes[0]["evaluation_count"] == 1
    clock[0] += 1
    asyncio.run(evaluate(triggered=True))        # a trigger: written now, with the held-back evaluations
    assert len(writes) == 2 and writes[1]["evaluation_count"] == 6 and writes[1]["trigger_count"] == 1
    clock[0] += ap.RULE_STATE_EVERY_S
    asyncio.run(evaluate())                      # a minute later: written
    assert len(writes) == 3 and writes[2]["evaluation_count"] == 7


def test_null_fields_are_written_as_empty_not_failing_the_batch():
    """A pipeline sets fields it can't fill to null (the windows pack: src_ip for an event without an IP). The
    columns aren't Nullable: one None failed the whole batch's insert, and after the retry budget the batch
    was skipped."""
    from events.management.processors import log_processor as lp
    from models import LogEntry

    rows = []

    class Client:
        def insert(self, table, data, column_names=None, settings=None):
            rows.extend(dict(zip(column_names, r)) for r in data)

    log = LogEntry(msg="Process Create", service="windows", host="WS1", src_ip=None, user_id=None)
    assert log.src_ip is None
    asyncio.run(lp.process_log_batch_internal([log], Client(), "t"))
    assert rows[0]["src_ip"] == "" and rows[0]["user_id"] == ""
    assert lp._str(None) == "" and lp._str("10.0.0.1") == "10.0.0.1" and lp._num(None) == 0 and lp._num(7) == 7


def test_a_message_skipped_after_its_retry_budget_is_kept(tmp_path, monkeypatch):
    import json
    import types

    from events.subscribers import park_skipped_message

    monkeypatch.setenv("LOGFORGE_DLQ_DIR", str(tmp_path))
    message = types.SimpleNamespace(topic="log-events", partition=3, offset=42, value=b'{"logs": [1]}')
    path = park_skipped_message(message, "log_subscriber")
    record = json.loads(open(path).read())
    assert (record["topic"], record["partition"], record["offset"], record["value"]) == \
        ("log-events", 3, 42, '{"logs": [1]}')


def test_rule_lists_are_kept_locally_for_a_few_seconds_and_dropped_on_invalidation(monkeypatch):
    from events.management.cache import sigma_rule_cache as src

    reads = []

    class Redis:
        async def get(self, key, default=None):
            reads.append(key)
            return [{"id": "r1", "detection": {"sel": {"a": 1}, "condition": "sel"}}] if "default" not in key else []

        async def delete(self, key):
            return 1

    cache = src.SigmaRuleCache.__new__(src.SigmaRuleCache)
    cache.redis_manager = Redis()
    cache.cache_prefix, cache.default_rules_key = "sigma:", "sigma:default"
    src._LOCAL.clear()
    clock = [100.0]
    monkeypatch.setattr(src.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(src, "LOCAL_TTL_S", 5.0)

    first = asyncio.run(cache.get_customer_rules("t"))
    assert asyncio.run(cache.get_customer_rules("t")) is first and len(reads) == 2  # one Redis read of each key
    clock[0] += 5
    assert asyncio.run(cache.get_customer_rules("t")) is not first  # expired: read again
    second = asyncio.run(cache.get_customer_rules("t"))
    asyncio.run(cache.invalidate_customer_cache("t"))
    assert asyncio.run(cache.get_customer_rules("t")) is not second  # invalidated here: read at once
    monkeypatch.setattr(src, "LOCAL_TTL_S", 0.0)
    src._LOCAL.clear()
    a = asyncio.run(cache.get_customer_rules("t"))
    assert asyncio.run(cache.get_customer_rules("t")) is not a  # 0 turns it off


def test_the_engine_prepares_a_rule_list_once():
    from sigma_engine import SigmaConditionEvaluator, SigmaRuleEngine

    engine = SigmaRuleEngine.__new__(SigmaRuleEngine)
    engine.condition_evaluator = SigmaConditionEvaluator()
    rules = [{"id": "r", "title": "t", "detection": {"sel": {"x|contains": "y"}, "condition": "sel"}}]
    one = engine._prepare_rules(rules)
    assert engine._prepare_rules(rules) is one
    copy = [dict(rules[0], title="changed")]
    other = engine._prepare_rules(copy)
    assert other is not one and other[3][0][1].title == "changed"
