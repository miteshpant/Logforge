"""Detection cost per batch (enterprise plan 1.1): each rule is converted
and each condition parsed once, not once per event."""

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import sigma_condition  # noqa: E402
from correlation import CorrelationStore  # noqa: E402
from sigma_engine import SigmaConditionEvaluator, SigmaRuleEngine  # noqa: E402

RULES = [
    {"id": f"r{i}", "title": f"rule {i}", "description": "", "severity": "medium", "status": "active",
     "enabled": True, "attack_techniques": [], "tags": [],
     "detection": {"selection": {"service": f"svc-{i}"}, "filter": {"host": "skip"},
                   "condition": "selection and not filter"}}
    for i in range(20)
]


def test_rules_are_converted_once_per_batch_and_still_match(monkeypatch):
    engine = SigmaRuleEngine.__new__(SigmaRuleEngine)  # no subscription service / DB
    engine.condition_evaluator = SigmaConditionEvaluator()
    engine.correlation_store = CorrelationStore()

    async def publish(_):
        pass

    engine._publish_detection_event = publish
    calls = []
    real = engine._dict_to_sigma_rule
    monkeypatch.setattr(engine, "_dict_to_sigma_rule", lambda d: calls.append(d["id"]) or real(d))
    logs = [{"service": f"svc-{i % 20}", "host": "skip" if i == 3 else "h", "message": "x",
             "timestamp": "2026-11-28T10:00:00Z"} for i in range(100)]

    matches = asyncio.run(engine.evaluate_logs_against_rules(logs, RULES, "t", logs_normalized=True))
    assert len(calls) == len(RULES)  # was len(RULES) * len(logs)
    assert len(matches) == 99  # every event matches its rule, except the filtered one


def test_conditions_are_parsed_once():
    sigma_condition._parse_condition_cached.cache_clear()
    for _ in range(50):
        assert sigma_condition.evaluate_condition("selection and not filter", {"selection": True, "filter": False})
    info = sigma_condition._parse_condition_cached.cache_info()
    assert info.misses == 1 and info.hits == 49
