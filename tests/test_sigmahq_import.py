"""
Vetted SigmaHQ import (apps/api/sigmahq_import.py, docs/sigmahq.md).

Sigma's value semantics as pySigma implements them, the condition rewriting, the
gate on a few real SigmaHQ rules (tests/fixtures/sigmahq, DRL 1.1), the rules
shipped in the packs, the engine's rule index (same matches as evaluating every
rule) and the default library giving way to a pack's copy of a rule.
"""

import asyncio
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))

import sigmahq_import as si  # noqa: E402
import source_packs  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "sigmahq"
PACKS = ROOT / "packages" / "packs"
SYSMON_PROCESS = next(p for p in si.profiles() if p.key == ("windows", "process_creation", None))
CLOUDTRAIL = next(p for p in si.profiles() if p.key == ("aws", None, "cloudtrail"))


@pytest.fixture(scope="module")
def corpus():
    return si.Corpus.load()


# -- values ------------------------------------------------------------------------------------

def test_wildcards_become_anchored_regexes_and_escapes_are_literal():
    key, value, _ = si.translate_key(SYSMON_PROCESS, "Image", "*\\cmd.exe")
    assert key == "attrs.win.Image|regex" and value == r"^.*\\cmd\.exe$"
    key, value, _ = si.translate_key(SYSMON_PROCESS, "CommandLine|contains", "a?c")
    assert key == "attrs.win.CommandLine|regex" and value == "a.c"
    key, value, _ = si.translate_key(SYSMON_PROCESS, "CommandLine|contains", "100\\*")  # \* is a literal star
    assert key == "attrs.win.CommandLine|contains" and value == "100*"
    key, value, _ = si.translate_key(SYSMON_PROCESS, "Image|endswith", "\\cmd.exe")  # \c is not an escape
    assert key == "attrs.win.Image|endswith" and value == "\\cmd.exe"


def test_windash_and_base64offset_expand_as_pysigma_does():
    _, value, _ = si.translate_key(SYSMON_PROCESS, "CommandLine|windash|contains", " -enc ")
    assert value == [" -enc ", " /enc ", " –enc ", " —enc ", " ―enc "]
    _, value, _ = si.translate_key(SYSMON_PROCESS, "CommandLine|base64offset|contains", "::FromBase64String")
    assert value == ["OjpGcm9tQmFzZTY0U3RyaW5n", "o6RnJvbUJhc2U2NFN0cmluZ", "6OkZyb21CYXNlNjRTdHJpbm"]


@pytest.mark.parametrize("key, value, reason", [
    ("ParentImage", None, "null value"),
    ("CommandLine|cased", "x", "modifier cased"),
    ("CommandLine|re", r"\S+", "upper-case escape"),
    ("CommandLine|re|i", "x", "modifier i"),
    ("CommandLine", ">5", "comparison"),
])
def test_what_the_engine_cannot_evaluate_is_refused(key, value, reason):
    with pytest.raises(si.Unsupported, match=reason):
        si.translate_key(SYSMON_PROCESS, key, value)


def test_fields_inside_lists_are_refused():
    okta = next(p for p in si.profiles() if p.pack == "identity")
    with pytest.raises(si.Unsupported, match="inside a list"):
        si.translate_key(okta, "target.displayName", "x")


# -- conditions --------------------------------------------------------------------------------

def test_lists_of_maps_and_quantifiers_keep_their_meaning_under_the_source_selection():
    rule = {"detection": {"selection_img": [{"Image|endswith": "\\x.exe"}, {"OriginalFileName": "x.exe"}],
                          "selection_cli": {"CommandLine|contains": "-y"},
                          "filter": {"ParentImage|endswith": "\\ok.exe"},
                          "condition": "all of selection_* and not filter"}}
    detection, _ = si.translate(SYSMON_PROCESS, rule)
    assert detection["condition"] == ("lf_source and (((selection_img__0 or selection_img__1) and selection_cli) "
                                      "and not filter)")
    assert detection["lf_source"] == {"service": "windows", "attrs.sysmon": "yes", "attrs.event_id": 1}
    them, _ = si.translate(SYSMON_PROCESS, {"detection": {"a": {"Image": "x"}, "b": {"Image": "y"},
                                                          "condition": "1 of them"}})
    assert them["condition"] == "lf_source and ((a or b))"  # not `1 of them` over lf_source too


def test_aggregations_and_keyword_lists_are_refused():
    for detection, reason in (({"selection": {"Image": "x"}, "condition": "selection | count() > 5"}, "aggregation"),
                              ({"keywords": ["mimikatz"], "condition": "keywords"}, "keyword list")):
        with pytest.raises(si.Unsupported, match=reason):
            si.translate(SYSMON_PROCESS, {"detection": detection})


# -- the gate on real SigmaHQ rules --------------------------------------------------------------

def test_the_gate_on_real_sigmahq_rules(corpus):
    imported, reasons, seen = si.scan(FIXTURES, corpus)
    assert sorted(Path(i.path).name for i in imported) == [
        "proc_creation_win_lolbin_unregmp2.yml", "proc_creation_win_powershell_base64_frombase64string.yml"]
    assert seen == {"windows/process_creation": 4, "aws/cloudtrail": 1, "okta/okta": 1}
    assert reasons["aws/cloudtrail"] == {"status experimental": 1}
    assert reasons["okta/okta"] == {"no ATT&CK technique tag": 1}
    # curl: its credentials selection is a regex only, so no raw record can be built for it
    assert reasons["windows/process_creation"] == {"no raw record of the source makes it fire": 1, "level low": 1}
    unregmp2 = next(i for i in imported if "unregmp2" in i.path)
    record = json.loads(unregmp2.raw)
    assert record["winlog"]["event_id"] == "1" and record["winlog"]["channel"] == si.SYSMON
    assert " /HideWMP" in record["winlog"]["event_data"]["CommandLine"]
    rule = si.pack_rule(unregmp2, "abc123")
    assert rule["id"] == f"windows-sigma-{unregmp2.rule['id']}"
    assert rule["references"][-1].endswith("abc123/rules/windows/process_creation/proc_creation_win_lolbin_unregmp2.yml")
    assert "SigmaHQ" in rule["author"] and set(rule["fixtures"]) == {"raw", "negative"}


def test_a_noisy_rule_fails_the_backtest(corpus):
    rule = {"title": "Any Sysmon process", "status": "test", "level": "high", "tags": ["attack.t1059"],
            "logsource": {"product": "windows", "category": "process_creation"},
            "detection": {"selection": {"Image|contains": "\\"}, "condition": "selection"}}
    material, reason = si.vet(rule, SYSMON_PROCESS, corpus)
    assert material is None and reason.startswith("backtest: fires on")


# -- what the packs ship -------------------------------------------------------------------------

def _shipped():
    for path in sorted(PACKS.glob("*/rules/sigmahq.yml")):
        for doc in yaml.load_all(path.read_text(), Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
            if doc:
                yield path.parts[-3], doc


def test_shipped_rules_are_scoped_attributed_and_counted():
    rules = list(_shipped())
    report = (ROOT / "docs" / "sigmahq-report.md").read_text()
    total = int(re.search(r"\| \*\*all\*\* \| \| \*\*\d+\*\* \| \*\*(\d+)\*\*", report).group(1))
    assert len(rules) == total >= 1000
    commit = re.search(r"commit `([0-9a-f]{40})`", report).group(1)
    for pack, rule in rules:
        assert rule["id"].startswith(f"{pack}-sigma-")
        assert rule["detection"]["condition"].startswith("lf_source and (")
        assert f"SigmaHQ/sigma/blob/{commit}/" in rule["references"][-1]
        assert set(rule["fixtures"]) == {"raw", "negative"}


@pytest.mark.parametrize("pack", sorted({p for p, _ in _shipped()}))
def test_every_shipped_rule_fires_end_to_end_on_its_raw_record(pack):
    """load_pack runs each raw record through the pack's pipeline and gates the rule on the result."""
    loaded = source_packs.load_pack(PACKS / pack)
    imported = [r for r in loaded.rules if "-sigma-" in r["id"]]
    assert imported and all(r["fixtures"]["true_positive"]["service"] for r in imported)


# -- the engine ------------------------------------------------------------------------------------

def test_the_rule_index_gives_the_same_matches_as_evaluating_every_rule(corpus):
    from sigma_engine import SigmaConditionEvaluator, SigmaRuleEngine, _RuleIndex

    engine = SigmaRuleEngine.__new__(SigmaRuleEngine)
    engine.condition_evaluator = SigmaConditionEvaluator()
    rules = [r for p in ("windows", "aws", "linux") for r in source_packs.load_pack(PACKS / p).rules]
    compiled = [(r, engine._dict_to_sigma_rule(r)) for r in rules]
    index = _RuleIndex(compiled)
    assert len(index.unindexed) < 10  # nearly every rule is indexed
    events = [e for evs in corpus.events.values() for _, _, e in evs]
    events += [r["fixtures"]["true_positive"] for r in rules if "-sigma-" in r["id"]][::7]

    async def matched(event, candidates):
        out = set()
        for _, rule_dict, rule in candidates:
            if await engine._evaluate_rule_against_normalized_log(event, event, rule, "t"):
                out.add(rule_dict["id"])
        return out

    everything = [(i, r, c) for i, (r, c) in enumerate(compiled)]
    hits = 0
    for event in events:
        full = asyncio.run(matched(event, everything))
        assert asyncio.run(matched(event, index.candidates(event, engine.condition_evaluator._get_field_value))) == full
        hits += len(full)
    assert hits > 100


def test_an_installed_packs_copy_replaces_the_default_librarys():
    from events.management.cache.sigma_rule_cache import without_replaced_defaults

    uid = "e5ef7d38-8b5a-4bd4-8e6f-c2f8a8c4f8c1"
    defaults = [{"id": f"sigma_default_{uid}"}, {"id": "sigma_default_00000000-0000-0000-0000-000000000000"}]
    assert without_replaced_defaults(defaults, [{"id": f"windows-sigma-{uid}"}]) == [defaults[1]]
    assert without_replaced_defaults(defaults, [{"id": "windows-log-cleared"}]) == defaults
