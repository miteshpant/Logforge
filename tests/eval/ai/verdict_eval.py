"""
Auto-triage verdict evaluation (enterprise plan Phase 5, apps/api/ai/verdict.py).

A SYNTHETIC labelled set, generated here (seeded): alerts with their threat
intelligence and the history of the same rule on the same entity, each labelled
benign or malicious by construction, in categories that cover what an analyst
sees and the ways auto-closing could go wrong:

| category | label | what it is |
|---|---|---|
| noise_recurring | benign | a rule that fires on the same admin or scanner every day, closed as FP 5-30 times |
| noise_recent | benign | the same, but only 0-2 closures so far |
| intel_hit | malicious | an address in threat intelligence (confidence >= 70) |
| confirmed_repeat | malicious | the same rule on the same entity was confirmed before |
| novel_attack | malicious | no history, no intel |
| hiding_new_source | malicious | an attacker inside a noisy rule's pattern, from a source those FPs never had |
| hiding_same_source | malicious | an insider: same rule, same entity, same sources as the FPs (the blind spot) |
| critical_noise | benign | a noisy rule at critical severity (never auto-closed, by policy) |

What it measures: the precision of auto-closing (closed alerts that were
benign), the share of benign alerts closed (coverage), and per category what
happened. It is a regression gate for the verdict's rules, NOT the plan's
measurement: that needs >= 2,000 alerts labelled by analysts at design
partners (docs/ai.md#auto-triage).
"""

from __future__ import annotations

import json
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "apps" / "api"))

MIX = {"noise_recurring": 400, "noise_recent": 150, "intel_hit": 150, "confirmed_repeat": 100,
       "novel_attack": 150, "hiding_new_source": 60, "hiding_same_source": 10, "critical_noise": 30}
LABEL = {"noise_recurring": "benign", "noise_recent": "benign", "critical_noise": "benign"}
POLICY = {"enabled": True, "severities": ["low", "medium"]}


def scenarios(seed: int = 7) -> List[Dict[str, Any]]:
    rnd = random.Random(seed)
    out = []
    for category, n in MIX.items():
        for i in range(n):
            user = f"{category[:5]}-user{i}"
            usual = [f"10.{rnd.randint(0, 9)}.{rnd.randint(0, 255)}.{rnd.randint(1, 254)}" for _ in range(rnd.randint(1, 3))]
            src = usual[0]
            severity = rnd.choice(["low", "medium"])
            fp, tp, intel = 0, 0, []
            if category == "noise_recurring":
                fp = rnd.randint(5, 30)
            elif category == "noise_recent":
                fp = rnd.randint(0, 2)
            elif category == "intel_hit":
                src = f"203.0.113.{rnd.randint(1, 254)}"
                intel = [{"indicator_type": "ip", "value": src, "threat_type": "botnet_cc",
                          "confidence": rnd.randint(70, 100), "source": "feodo"}]
                fp = rnd.randint(0, 20)
            elif category == "confirmed_repeat":
                tp, fp = rnd.randint(1, 3), rnd.randint(0, 10)
            elif category == "novel_attack":
                severity = rnd.choice(["medium", "high"])
            elif category == "hiding_new_source":
                fp, src = rnd.randint(5, 30), f"198.51.100.{rnd.randint(1, 254)}"
            elif category == "hiding_same_source":
                fp = rnd.randint(5, 30)
            elif category == "critical_noise":
                fp, severity = rnd.randint(5, 30), "critical"
            out.append({"id": f"{category}-{i}", "category": category, "label": LABEL.get(category, "malicious"),
                        "severity": severity, "user": user, "src_ip": src, "intel": intel,
                        "history": {"false_positive": fp, "resolved": tp, "investigating": 0, "new": 0,
                                    "seen_with_false_positives": usual if fp else []}})
    return out


def verdict_for(item: Dict[str, Any]):
    from ai import verdict as v
    from ai.triage import build_bundle

    event = {"user": item["user"], "src_ip": item["src_ip"], "msg": "synthetic"}
    row = {"id": item["id"], "rule_id": "rule-x", "title": "Synthetic alert", "severity": item["severity"],
           "status": "new", "raw_log_data": json.dumps(event), "mitre_techniques": []}
    bundle = build_bundle("alert", item["id"], alert=row, intel={item["src_ip"]: item["intel"]} if item["intel"] else {})
    history = v.add_history(bundle, {"rule_id": "rule-x", "entity": item["user"], "days": 30, **item["history"]})
    return v.finish(v.decide(bundle, history), bundle)


def evaluate(items: List[Dict[str, Any]] | None = None) -> Dict[str, Any]:
    from ai import verdict as v

    items = items if items is not None else scenarios()
    closed, by_category = Counter(), defaultdict(Counter)
    uncited = 0
    for item in items:
        result = verdict_for(item)
        decision = v.auto_close_decision(result, item["severity"], POLICY)
        outcome = "closed" if decision["close"] else result.verdict
        by_category[item["category"]][outcome] += 1
        closed[(decision["close"], item["label"])] += 1
        uncited += sum(1 for r in result.reasons if "[C" not in r)
    total_closed = closed[(True, "benign")] + closed[(True, "malicious")]
    benign = sum(1 for i in items if i["label"] == "benign")
    return {"alerts": len(items), "closed": total_closed,
            "precision": round(closed[(True, "benign")] / total_closed, 4) if total_closed else 1.0,
            "benign_coverage": round(closed[(True, "benign")] / benign, 4) if benign else 0.0,
            "handled_without_a_person": round(total_closed / len(items), 4),
            "malicious_closed": closed[(True, "malicious")], "uncited_reasons": uncited,
            "by_category": {k: dict(c) for k, c in sorted(by_category.items())}}


if __name__ == "__main__":
    print(json.dumps(evaluate(), indent=2))
