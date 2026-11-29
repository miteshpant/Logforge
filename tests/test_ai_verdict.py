"""
Auto-triage verdicts (apps/api/ai/verdict.py): the rules on the synthetic labelled set
(tests/eval/ai/verdict_eval.py), the auto-close policy, and a model held to the rules.
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "tests" / "eval" / "ai"))

import verdict_eval as ve  # noqa: E402
from ai import verdict as v  # noqa: E402

BASELINE = json.loads((ROOT / "tests" / "eval" / "ai" / "baseline_verdict.json").read_text())["synthetic"]


@pytest.fixture(scope="module")
def result():
    return ve.evaluate()


def test_auto_close_precision_and_coverage_hold(result):
    assert result["precision"] >= BASELINE["precision"] and result["benign_coverage"] >= BASELINE["benign_coverage"]
    assert result["uncited_reasons"] == 0


def test_what_must_never_be_closed_is_not(result):
    for category in BASELINE["never_closed"]:
        assert "closed" not in result["by_category"][category], category
    assert result["by_category"]["intel_hit"] == {"malicious": ve.MIX["intel_hit"]}
    assert result["by_category"]["confirmed_repeat"] == {"malicious": ve.MIX["confirmed_repeat"]}
    # the documented blind spot: an insider indistinguishable from the rule's own noise
    assert result["by_category"][BASELINE["known_blind_spot"]] == {"closed": ve.MIX["hiding_same_source"]}


def one(category):
    item = next(i for i in ve.scenarios() if i["category"] == category)
    return item, ve.verdict_for(item)


def test_reasons_cite_the_history_and_the_alert():
    item, verdict = one("noise_recurring")
    assert verdict.verdict == "benign" and verdict.confidence == "high"
    assert "false positive" in verdict.reasons[0] and "[C" in verdict.reasons[0]
    assert {c["kind"] for c in verdict.citations} >= {"alert", "history"}
    item, verdict = one("hiding_new_source")
    assert verdict.verdict == "suspicious" and "did not appear" in " ".join(verdict.reasons)


@pytest.mark.parametrize("policy, severity, close, why", [
    (None, "low", False, "off"),
    ({"enabled": True}, "low", True, "benign"),
    ({"enabled": True}, "high", False, "never auto-closed"),
    ({"enabled": True, "severities": ["low", "medium", "high", "critical"]}, "critical", False, "never"),
])
def test_the_auto_close_policy(policy, severity, close, why):
    _, verdict = one("noise_recurring")
    decision = v.auto_close_decision(verdict, severity, policy)
    assert decision["close"] is close and why in decision["reason"]


def test_medium_confidence_benign_goes_to_a_person():
    verdict = v.Verdict("benign", "medium", ["x [C1]."], "", rules_verdict="benign")
    assert not v.auto_close_decision(verdict, "low", {"enabled": True})["close"]


class Provider:
    def __init__(self, answer):
        self.answer = answer

    async def chat(self, messages, tools, max_tokens=0):
        return SimpleNamespace(text=json.dumps(self.answer))


def model_verdict(category, answer):
    from ai.redaction import Redactor
    from ai.triage import build_bundle

    item = next(i for i in ve.scenarios() if i["category"] == category)
    event = {"user": item["user"], "src_ip": item["src_ip"]}
    bundle = build_bundle("alert", item["id"], alert={"id": item["id"], "rule_id": "r", "severity": item["severity"],
                                                      "raw_log_data": json.dumps(event)},
                          intel={item["src_ip"]: item["intel"]} if item["intel"] else {})
    history = v.add_history(bundle, {"rule_id": "r", "entity": item["user"], "days": 30, **item["history"]})
    rules = v.decide(bundle, history)
    return asyncio.run(v.write(bundle, rules, Provider(answer), redactor=Redactor([])))


def test_a_model_cannot_soften_the_rules():
    out = model_verdict("intel_hit", {"verdict": "benign", "confidence": "high", "reasons": ["Looks fine [C1]."],
                                      "next_step": "close"})
    assert out.verdict == "malicious" and out.mode == "rules (model was less severe)"


def test_a_model_may_raise_and_must_cite():
    out = model_verdict("noise_recent", {"verdict": "malicious", "confidence": "high", "next_step": "Contain.",
                                         "reasons": ["Odd parent process [C1].", "Trust me."]})
    assert out.verdict == "malicious" and out.mode == "ai" and out.reasons == ["Odd parent process [C1]."]
    assert out.dropped == ["Trust me."]
    assert not v.auto_close_decision(out, "low", {"enabled": True})["close"]
    unusable = model_verdict("noise_recent", {"verdict": "who knows"})
    assert unusable.verdict == "suspicious" and unusable.mode.startswith("rules")


def test_a_model_benign_never_closes_on_its_own():
    out = model_verdict("noise_recent", {"verdict": "benign", "confidence": "high", "reasons": ["Admin script [C1]."],
                                         "next_step": "close"})
    assert out.verdict == "suspicious"  # the rules said suspicious: a model cannot lower it to benign


def test_auto_close_settings_are_validated():
    from ai.assistant import SettingsError, validate_settings

    config = SimpleNamespace(providers={})
    assert validate_settings({}, config)["auto_close"] == {"enabled": False, "severities": ["low", "medium"]}
    with pytest.raises(SettingsError, match="never auto-closed"):
        validate_settings({"auto_close": {"enabled": True, "severities": ["critical"]}}, config)


def test_alert_history_matches_the_entity_and_collects_what_else_fps_involved(monkeypatch):
    from ai import tools

    rows = [{"id": "a1", "status": "false_positive", "raw_log_data": json.dumps({"user": "ana", "src_ip": "10.0.0.5"})},
            {"id": "a2", "status": "false_positive", "raw_log_data": json.dumps({"user": "ana", "src_ip": "10.0.0.6"})},
            {"id": "a3", "status": "resolved", "raw_log_data": json.dumps({"user": "bob", "src_ip": "10.0.0.5"})}]

    class DB:
        async def fetch_all(self, query, params):
            assert params["r"] == "rule-x" and params["x"] == "a9"
            return rows

    import dao.security_dao as sd

    monkeypatch.setattr(sd, "SecurityDAO", lambda: SimpleNamespace(db=DB()))
    out = asyncio.run(tools.alert_history(SimpleNamespace(tenant_id="t1"),
                                          {"rule_id": "rule-x", "entity": "ana", "exclude_alert_id": "a9"}))
    assert out.data["false_positive"] == 2 and out.data["resolved"] == 0
    assert out.data["seen_with_false_positives"] == ["10.0.0.5", "10.0.0.6"]
