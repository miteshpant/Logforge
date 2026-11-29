"""
Replay of public attack data (enterprise plan 3.1, docs/sigmahq.md#recorded-attack-data).

SigmaHQ records, for many rules, the Windows events a host wrote while the
technique ran (regression_data: EVTX, rendered as JSON). The importer keeps the
samples of the rules it imported in tests/fixtures/sigmahq/regression.jsonl (DRL
1.1). Here each sample is sent as NXLog would send it, parsed by the windows pack's
pipeline and evaluated by the detection engine (the runtime path: rule index, lazy
conditions) with every rule of the pack; the rule SigmaHQ expects must match.
"""

import asyncio
import json
import statistics
import sys
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))

import sigmahq_import as si  # noqa: E402
import source_packs  # noqa: E402

SAMPLES = [json.loads(line) for line in si.REGRESSION_FIXTURE.read_text().splitlines() if line.strip()]


@pytest.fixture(scope="module")
def outcome():
    from correlation import CorrelationStore
    from sigma_engine import SigmaConditionEvaluator, SigmaRuleEngine

    pack = source_packs.load_pack(ROOT / "packages" / "packs" / "windows")
    corpus = si.Corpus({}, {}, {}, {"windows": pack})
    engine = SigmaRuleEngine.__new__(SigmaRuleEngine)  # no database
    engine.condition_evaluator = SigmaConditionEvaluator()
    engine.correlation_store = CorrelationStore()

    async def publish(_):
        pass

    engine._publish_detection_event = publish
    results = []
    for sample in SAMPLES:
        events = [json.loads(json.dumps(corpus.run("windows", "windows", line), default=str)) for line in sample["lines"]]
        assert all(events), f"{sample['sigmahq']}: the windows pipeline refused a recorded event"
        matches = asyncio.run(engine.evaluate_logs_against_rules(events, pack.rules, "regression", logs_normalized=True))
        fired = Counter(m.rule_id for m in matches)
        results.append((sample, fired))
    return pack, results


def test_the_recorded_samples_cover_hundreds_of_imported_rules():
    assert len(SAMPLES) >= 250
    assert len({s["rule"] for s in SAMPLES}) >= 250
    assert all(s["sigmahq"].startswith("regression_data/rules/") and len(s["commit"]) == 40 for s in SAMPLES)


def test_every_imported_rule_matches_the_attack_sigmahq_recorded(outcome):
    pack, results = outcome
    ids = {r["id"] for r in pack.rules}
    missed = [f"{s['rule']} on {s['sigmahq']}: {fired.get(s['rule'], 0)} of {s['match_count']}"
              for s, fired in results if s["rule"] in ids and fired.get(s["rule"], 0) < s["match_count"]]
    assert not missed, missed
    assert all(s["rule"] in ids for s, _ in results)  # the fixture only holds imported rules


def test_how_many_other_rules_fire_on_a_recorded_attack(outcome):
    """Recorded attacks also trip related rules (a renamed binary and its command line ...). Kept here so a
    change that makes rules much noisier shows up; the numbers are in docs/sigmahq.md."""
    _, results = outcome
    others = [len(set(fired) - {s["rule"]}) for s, fired in results]
    assert statistics.median(others) == 0  # 2026-11-29: 173 of 257 none, mean 0.54, max 5
    assert max(others) <= 8
