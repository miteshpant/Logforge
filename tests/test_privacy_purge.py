"""Purge on request, the rules without a database (apps/api/privacy/purge.py); the live test does the deleting."""

import os
import re
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

from privacy import purge as pg  # noqa: E402


def test_identifiers_are_checked_and_normalised():
    assert pg.normalise_terms([" Dana@Acme.test ", "2001:DB8::0001"]) == ["Dana@Acme.test", "dana@acme.test", "2001:db8::1"]
    for bad in ([], [""], ["dana"], ["1.2.3"]):
        with pytest.raises(pg.PurgeError):
            pg.normalise_terms(bad)
    with pytest.raises(pg.PurgeError, match="at most"):
        pg.normalise_terms([f"user-{i:04d}@x.test" for i in range(25)])


def test_free_text_matches_whole_identifiers_only():
    (pattern,) = pg.patterns(["dana@acme.test"])
    rx = re.compile(pattern.replace("(?i)", ""), re.I)
    for text in ("login for dana@acme.test", "DANA@ACME.TEST failed", "user=<dana@acme.test>", "dana@acme.test"):
        assert rx.search(text), text
    for text in ("login for dana@acme.testx", "xdana@acme.test", "mail.dana@acme.test", "dana@acme.test.evil"):
        assert not rx.search(text), text


def test_hashes_not_identifiers_are_kept():
    h = pg.hashes(["Dana@Acme.test", "dana@acme.test"])
    assert len(h) == 1 and len(h[0]) == 64 and "dana" not in h[0]


def test_predicates_use_only_existing_columns():
    _, matchers = pg.TARGETS["logs_raw_mt"]
    assert pg.predicate(matchers, {"user_id", "msg"}).count(" OR ") == 1
    assert pg.predicate(matchers, set()) is None


class Store:
    def __init__(self):
        self.saved = []

    def save(self, p):
        from copy import deepcopy

        self.saved.append(deepcopy(p))

    def get(self, tenant, pid):
        found = [p for p in self.saved if p.id == pid and p.tenant_id == tenant]
        return found[-1] if found else None


class FakePurger:
    def __init__(self, fail=False):
        self.ran, self.fail = [], fail

    def plan(self, tenant, user, identifiers, reason):
        return pg.Purge(tenant, "p1", "planned", user, reason, pg.hashes(identifiers), sealed_terms="sealed",
                        before={"logs_raw_mt": 3})

    def run(self, p):
        if self.fail:
            raise RuntimeError("ClickHouse down")
        self.ran.append(p.id)
        p.status = "running"
        return p

    def verify(self, p):
        p.after, p.status, p.sealed_terms = {"logs_raw_mt": 0}, "completed", ""
        return p


def test_lifecycle_needs_a_second_person():
    store, purger = Store(), FakePurger()
    s = pg.Purges(store, purger)
    s.plan("acme", "admin1", ["dana@acme.test"], "DSAR-2026-114")
    with pytest.raises(pg.PurgeError, match="second person"):
        s.approve("acme", "p1", "admin1")
    with pytest.raises(pg.PurgeError, match="No such"):
        s.approve("other", "p1", "admin2")
    assert s.approve("acme", "p1", "admin2").status == "running" and purger.ran == ["p1"]
    with pytest.raises(pg.PurgeError, match="running"):
        s.approve("acme", "p1", "admin3")
    done = s.check("acme", "p1")
    assert done.status == "completed" and store.saved[-1].sealed_terms == ""
    assert "sealed_terms" not in done.public() and done.public()["identifiers"] == 1


def test_failures_are_recorded_and_plans_can_be_cancelled():
    s = pg.Purges(Store(), FakePurger(fail=True))
    s.plan("acme", "admin1", ["dana@acme.test"], "DSAR-2026-114")
    failed = s.approve("acme", "p1", "admin2")
    assert failed.status == "failed" and "ClickHouse down" in failed.error
    s2 = pg.Purges(Store(), FakePurger())
    s2.plan("acme", "admin1", ["dana@acme.test"], "DSAR-2026-114")
    assert s2.cancel("acme", "p1", "admin1").status == "cancelled"


def test_plan_needs_a_reason():
    purger = pg.Purger(SimpleNamespace(), archive_tables={}, box=SimpleNamespace(seal=lambda d: "x"))
    with pytest.raises(pg.PurgeError, match="say why"):
        purger.plan("acme", "admin1", ["dana@acme.test"], "gdpr")
