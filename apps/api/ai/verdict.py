"""
Auto-triage verdicts (enterprise plan Phase 5, docs/ai.md#auto-triage).

For an alert: benign, suspicious or malicious, a confidence, the reasons
(each citing evidence: the alert, threat intelligence, how the same rule on
the same entity was closed before) and the next step. Built on the triage
evidence (ai/triage.gather) plus the alert's history (the alert_history tool).

The verdict without AI (decide) is a short list of rules, in order:

1. **malicious, high**: an entity of the alert is in threat intelligence at
   confidence >= 70;
2. **malicious, medium**: the same rule on the same entity was confirmed (resolved
   as a true positive) in the last 30 days;
3. **benign**: the same rule on the same entity was closed as a false positive
   at least BENIGN_MIN times in 30 days and never confirmed, and no intel, and the
   alert is not critical; **high** confidence from HIGH_CONFIDENCE_FP closures and
   only if its other entities (source address, host ...) all appeared in those
   false positives: one from somewhere new is suspicious, for a person;
4. otherwise **suspicious**, for a person.

A model's verdict (write) must cite the evidence for every reason; uncited
reasons are dropped, and a model can make a verdict more severe but never turn
the rules' verdict into benign: auto-closing rests on the rules alone.

Auto-close (auto_close_decision) closes an alert as a false positive only if
the tenant turned it on, the verdict is benign with high confidence, and the
alert's severity is one the tenant allows (low and medium by default; never
critical). Everything else goes to a person with the reasoning attached.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

from .triage import Bundle, Evidence

VERDICTS = ("benign", "suspicious", "malicious")
BENIGN_MIN = 3
HIGH_CONFIDENCE_FP = 5
INTEL_MALICIOUS = 70
DEFAULT_AUTO_CLOSE = {"enabled": False, "severities": ["low", "medium"]}
HISTORY_ENTITY_ORDER = ("user", "hostname", "src_ip", "dst_ip", "access_key")


@dataclass
class Verdict:
    verdict: str
    confidence: str  # high | medium | low
    reasons: List[str]
    next_step: str
    citations: List[Dict[str, Any]] = field(default_factory=list)
    mode: str = "rules"
    rules_verdict: str = ""
    dropped: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def history_entity(bundle: Bundle) -> Optional[str]:
    """The entity whose history decides: the alert's user, else host, else address."""
    for name in HISTORY_ENTITY_ORDER:
        values = bundle.entities.get(name) or []
        if values:
            return values[0]
    return None


def add_history(bundle: Bundle, history: Dict[str, Any]) -> Evidence:
    return bundle.add("history", f"{history['rule_id']} on {history['entity']}, last {history.get('days', 30)} days",
                      f"/security/events?rule={history['rule_id']}", history)


def _alert(bundle: Bundle) -> Evidence:
    return next(e for e in bundle.evidence if e.kind == "alert")


def decide(bundle: Bundle, history: Optional[Evidence]) -> Verdict:
    alert = _alert(bundle)
    severity = str(alert.data.get("severity") or "medium")
    intel = [e for e in bundle.evidence if e.kind == "indicator"]
    strong = [e for e in intel if int(e.data.get("confidence") or 0) >= INTEL_MALICIOUS]
    cite = lambda e: f"[{e.cid}]"  # noqa: E731
    h = history.data if history else {}
    fp, tp = int(h.get("false_positive", 0)), int(h.get("resolved", 0))
    if strong:
        e = strong[0]
        return Verdict("malicious", "high", [
            f"{e.data.get('value')} is in threat intelligence ({e.data.get('threat_type') or 'malicious'}, "
            f"confidence {e.data.get('confidence')}, {e.data.get('source')}) {cite(e)}.",
            f"The alert involves it {cite(alert)}."],
            "Contain now: run the use case's playbook (isolate the host, block the address or revoke the "
            "user's sessions) and open a case.", rules_verdict="malicious")
    if history and tp:
        return Verdict("malicious", "medium", [
            f"This rule on {h.get('entity')} was confirmed as a true positive {tp} time(s) in {h.get('days')} days "
            f"{cite(history)}.", f"It fired again {cite(alert)}."],
            "Treat as a repeat of a confirmed incident: link it to that case and check the earlier containment held.",
            rules_verdict="malicious")
    if history and fp >= BENIGN_MIN and not intel and severity != "critical":
        seen = set(h.get("seen_with_false_positives") or [])
        others = [x for name, values in (alert.data.get("entities") or {}).items() for x in values
                  if x != h.get("entity")]
        new = [x for x in others if x not in seen]
        confidence = "high" if fp >= HIGH_CONFIDENCE_FP else "medium"
        reasons = [f"This rule on {h.get('entity')} was closed as a false positive {fp} time(s) in {h.get('days')} "
                   f"days and never confirmed {cite(history)}.",
                   f"Nothing about the alert is in threat intelligence {cite(alert)}."]
        if new:  # an attacker hiding in a known-noisy rule usually comes from somewhere new
            reasons.append(f"But {', '.join(new[:3])} did not appear in those false positives {cite(alert)}: "
                           "a person should look.")
        if new:
            return Verdict("suspicious", "medium", reasons, "Check the new source before closing.",
                           rules_verdict="suspicious")
        return Verdict("benign", confidence, reasons,
                       "Close as a false positive, and consider a tuning exception for this rule and entity so it "
                       "stops alerting.", rules_verdict="benign")
    reasons = [f"{alert.data.get('title') or 'The alert'} ({severity}) {cite(alert)}."]
    if history:
        reasons.append(f"This rule on {h.get('entity')}: {fp} false positive(s), {tp} confirmed in "
                       f"{h.get('days')} days {cite(history)}; not enough to decide.")
    if intel:
        reasons.append(f"{len(intel)} weaker threat intelligence match(es) {cite(intel[0])}.")
    return Verdict("suspicious", "low" if not history or not (fp or tp) else "medium", reasons,
                   "Review it: check the related activity, then close it or open a case.", rules_verdict="suspicious")


def finish(verdict: Verdict, bundle: Bundle) -> Verdict:
    verdict.citations = bundle.citations()
    return verdict


VERDICT_PROMPT = """You triage one security alert for an analyst, using only the evidence given, each item \
with a citation id like [C1]. Answer with one JSON object, no prose: {"verdict": "benign"|"suspicious"|"malicious", \
"confidence": "high"|"medium"|"low", "reasons": [short sentences, each ending with the ids it rests on], \
"next_step": one sentence}. Say benign only when the evidence shows the alert is expected activity; when unsure, \
say suspicious."""


async def write(bundle: Bundle, rules: Verdict, provider, *, redactor, session=None,
                max_tokens: int = 800) -> Verdict:
    """The model's verdict, held to the evidence. It may raise the rules' verdict, never lower it to benign."""
    from .nl2query import json_object
    from .providers import Message
    from .triage import evidence_prompt, keep_cited

    messages = [Message(role="system", content=VERDICT_PROMPT),
                Message(role="user", content=evidence_prompt(bundle, redactor, task="Give the verdict."))]
    result = await (session.chat(messages, max_tokens=max_tokens) if session is not None
                    else provider.chat(messages, [], max_tokens=max_tokens))
    data = json_object(result.text) or {}
    verdict, confidence = data.get("verdict"), data.get("confidence")
    reasons, dropped = keep_cited(data.get("reasons") if isinstance(data.get("reasons"), list) else [],
                                  {e.cid for e in bundle.evidence})
    if verdict not in VERDICTS or confidence not in ("high", "medium", "low") or not reasons:
        rules.dropped, rules.mode = dropped, "rules (model answer unusable)"
        return finish(rules, bundle)
    if VERDICTS.index(verdict) < VERDICTS.index(rules.verdict):  # the model may not soften the rules
        rules.mode, rules.dropped = "rules (model was less severe)", dropped
        return finish(rules, bundle)
    out = Verdict(verdict, confidence if verdict != "benign" else rules.confidence, reasons,
                  str(data.get("next_step") or rules.next_step)[:500], mode="ai", rules_verdict=rules.verdict,
                  dropped=dropped)
    return finish(out, bundle)


def auto_close_decision(verdict: Verdict, severity: str, policy: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Whether to close the alert without a person, and why not."""
    policy = {**DEFAULT_AUTO_CLOSE, **(policy or {})}
    allowed = [s for s in policy.get("severities") or [] if s != "critical"]
    if not policy.get("enabled"):
        return {"close": False, "reason": "auto-close is off for this tenant"}
    if verdict.rules_verdict != "benign" or verdict.verdict != "benign":
        return {"close": False, "reason": f"verdict is {verdict.verdict}"}
    if verdict.confidence != "high":
        return {"close": False, "reason": f"benign with {verdict.confidence} confidence: a person decides"}
    if severity not in allowed:
        return {"close": False, "reason": f"{severity} alerts are never auto-closed here"}
    return {"close": True, "reason": "benign with high confidence: " + " ".join(verdict.reasons)}
