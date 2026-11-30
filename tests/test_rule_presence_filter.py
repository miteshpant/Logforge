"""
The presence filter (sigma_engine._PresenceFilter) drops rules an event can't match for lack of fields, before
they're evaluated. It must never change what matches: these tests evaluate every rule we ship (packages/rules and
every pack) on every event we have (the SigmaHQ replay corpus, every rule fixture, edge cases), with and without
the index, and compare.
"""

import asyncio
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))

import sigmahq_import as si  # noqa: E402
import source_packs  # noqa: E402
from sigma_condition import parse_condition  # noqa: E402
from sigma_engine import (CountCondition, SigmaConditionEvaluator, SigmaRuleEngine, _kleene,  # noqa: E402
                          _PresenceFilter, _RuleIndex)


def _engine():
    engine = SigmaRuleEngine.__new__(SigmaRuleEngine)
    engine.condition_evaluator = SigmaConditionEvaluator()
    return engine


def _shipped_rules():
    rules = []
    for path in sorted((ROOT / "packages" / "rules").rglob("*.yml")):
        for doc in yaml.safe_load_all(path.read_text()):
            for r in (doc if isinstance(doc, list) else doc.get("rules", [doc]) if isinstance(doc, dict) else []):
                if isinstance(r, dict) and isinstance(r.get("detection"), dict):
                    rules.append(r)
    packs, _ = source_packs.load_catalogue(ROOT / "packages" / "packs")
    for pack in packs:
        rules += [r for r in pack.rules if isinstance(r.get("detection"), dict)]
    return [r for r in rules if not r.get("correlation")
            and not CountCondition.parse(str(r["detection"].get("condition", "selection")))]


def _events(rules):
    events = [e for evs in si.Corpus.load().events.values() for _, _, e in evs]
    for r in rules:
        fixtures = r.get("fixtures") or {}
        for kind in ("true_positive", "true_positives", "false_positive", "false_positives"):
            value = fixtures.get(kind)
            events += [v for v in (value if isinstance(value, list) else [value]) if isinstance(v, dict)]
    events += [  # edge cases: nothing, empty strings, nested-only fields, attrs-only fields
        {}, {"message": ""}, {"service": "nginx", "command_line": ""}, {"attrs": {"command_line": "certutil -urlcache"}},
        {"attrs": {"threat": {"matched": True, "threat_types": ["botnet_cc"]}}},
        {"msg": "GET /api/orders/1 200", "service": "bench-0", "attrs": {"path": "/api/orders", "status": 200}},
    ]
    return events


@pytest.fixture(scope="module")
def shipped():
    engine = _engine()
    rules = _shipped_rules()
    compiled = [(r, engine._dict_to_sigma_rule(r)) for r in rules]
    return engine, rules, compiled, _events(rules)


def test_the_filter_never_changes_what_matches(shipped):
    engine, rules, compiled, events = shipped
    assert len(compiled) > 500 and len(events) > 1000
    index = _RuleIndex(compiled)
    assert index.presence.rules and index.presence.fields
    everything = [(i, r, c) for i, (r, c) in enumerate(compiled)]

    async def matched(event, candidates):
        out = set()
        for _, rule_dict, rule in candidates:
            if await engine._evaluate_rule_against_normalized_log(event, event, rule, "t"):
                out.add(rule_dict["id"])
        return out

    get = engine.condition_evaluator._get_field_value
    hits = skipped = 0
    for event in events:
        candidates = index.candidates(event, get)
        full = asyncio.run(matched(event, everything))
        assert asyncio.run(matched(event, candidates)) == full, event
        hits += len(full)
        skipped += len(compiled) - len(candidates)
    assert hits > 100
    assert skipped > len(events) * len(compiled) // 2  # it does drop most rules


def test_a_field_is_needed_only_when_the_matcher_fails_it_when_absent(monkeypatch):
    """The filter asks the engine's matcher, so it follows the matcher: today the matcher fails every key on an
    absent field; a matcher that accepted absence for `null` or `exists: false` would make those keys optional."""
    import sigma_engine

    engine = _engine()
    rule = {"id": "r", "title": "r", "detection": {
        "selection": {"command_line|contains": "x", "user": None, "parent|exists": False},
        "condition": "selection"}}
    compiled = [(rule, engine._dict_to_sigma_rule(rule))]
    (_, _, _, needs), = _PresenceFilter(compiled).rules
    assert needs == {"selection": frozenset({"command_line", "user", "parent"})}

    real = sigma_engine.SigmaFieldMatcher.match_field

    def accepts_absence(log_value, rule_value, operator="eq"):
        if log_value is None and (rule_value is None or (operator == "exists" and rule_value is False)):
            return True
        return real(log_value, rule_value, operator)

    monkeypatch.setattr(sigma_engine.SigmaFieldMatcher, "match_field", staticmethod(accepts_absence))
    (_, _, _, needs), = _PresenceFilter(compiled).rules
    assert needs == {"selection": frozenset({"command_line"})}


@pytest.mark.parametrize("condition,failed,expected", [
    ("a", {"a"}, False),
    ("a", set(), None),
    ("a and b", {"b"}, False),
    ("a or b", {"a"}, None),
    ("a or b", {"a", "b"}, False),
    ("a and not b", {"b"}, None),          # b can't match: `not b` is true, a unknown
    ("not a", {"a"}, True),
    ("1 of sel_*", {"sel_1", "sel_2"}, False),
    ("1 of sel_*", {"sel_1"}, None),
    ("all of sel_*", {"sel_2"}, False),
    ("1 of other_*", set(), False),        # no target: never matches, as Quantifier.evaluate
    ("(a or b) and not c", {"a", "b"}, False),
])
def test_conditions_are_evaluated_in_three_valued_logic(condition, failed, expected):
    assert _kleene(parse_condition(condition), ["a", "b", "c", "sel_1", "sel_2"], failed) is expected


def test_rules_the_filter_cant_reason_about_are_kept():
    engine = _engine()
    rules = [
        {"id": "bad", "title": "t", "detection": {"selection": {"x|contains": "y"}, "condition": "selection and ("}},
        {"id": "undefined", "title": "t", "detection": {"selection": {"x|contains": "y"}, "condition": "other"}},
        {"id": "keywords", "title": "t", "detection": {"keywords": ["evil"], "condition": "keywords"}},
    ]
    index = _RuleIndex([(r, engine._dict_to_sigma_rule(r)) for r in rules])
    assert [e[1]["id"] for e in index.candidates({}, engine.condition_evaluator._get_field_value)] == \
        ["bad", "undefined", "keywords"]


def test_results_are_kept_per_set_of_absent_fields():
    engine = _engine()
    rule = {"id": "r", "title": "t", "detection": {"selection": {"command_line|contains": "x"}, "condition": "selection"}}
    index = _RuleIndex([(rule, engine._dict_to_sigma_rule(rule))])
    get = engine.condition_evaluator._get_field_value
    assert index.candidates({"msg": "a"}, get) == [] and index.candidates({"msg": "b"}, get) == []
    assert len(index.presence._memo) == 1
    assert [e[1]["id"] for e in index.candidates({"command_line": "x"}, get)] == ["r"]
    assert len(index.presence._memo) == 2
