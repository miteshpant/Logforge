"""
`|cidr` is a Sigma specification modifier (an address inside a network). The
engine logged it as an unknown operator and never matched, so a rule written
`src_ip|cidr: 10.0.0.0/8` under a `not` matched everything (found by the
crowdstrike pack's remote-desktop rule failing its true-negative fixture).
"""

from sigma_engine import SigmaConditionEvaluator
from sigma_sql import compile_prefilter


def test_cidr_matches_addresses_in_the_network():
    evaluator = SigmaConditionEvaluator()
    private = {"src_ip|cidr": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]}
    assert evaluator.evaluate_selection({"src_ip": "10.20.0.4"}, private)[0]
    assert evaluator.evaluate_selection({"src_ip": "172.20.1.1"}, private)[0]
    assert not evaluator.evaluate_selection({"src_ip": "203.0.113.50"}, private)[0]
    assert not evaluator.evaluate_selection({"src_ip": "not an address"}, private)[0]
    assert evaluator.evaluate_selection({"src_ip": "2001:db8::7"}, {"src_ip|cidr": "2001:db8::/32"})[0]


def test_cidr_compiles_to_clickhouse():
    sql, params = compile_prefilter({"selection": {"src_ip|cidr": "10.0.0.0/8"}, "condition": "selection"})
    assert "isIPAddressInRange(" in sql and list(params.values()) == ["10.0.0.0/8"]
    # A malformed network can't be pre-filtered: the query reads everything and the engine decides.
    sql, _ = compile_prefilter({"selection": {"src_ip|cidr": "10.0.0.0/33"}, "condition": "selection"})
    assert sql is None or "isIPAddressInRange" not in sql
