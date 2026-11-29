"""Immutable audit log, the segment format without storage (apps/api/audit_chain.py); the live test seals."""

import hashlib
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import audit_chain as ac  # noqa: E402

ROW = {"id": "a1", "user_id": "u1", "tenant_id": None, "action_type": "update", "resource_type": "rule",
       "resource_id": "r1", "details": '{"n": 1}', "ip_address": "10.0.0.1", "user_agent": "ua",
       "timestamp": datetime(2026, 11, 29, 12, 0, 0, 123000), "customer_id": "acme"}


def test_canonical_rows_are_stable():
    line = ac.canonical(ROW)
    assert line == ac.canonical(dict(reversed(list(ROW.items()))))  # key order doesn't matter
    assert '"timestamp":"2026-11-29T12:00:00.123+00:00"' in line and '"tenant_id":null' in line
    assert ac.canonical({**ROW, "timestamp": ROW["timestamp"].replace(tzinfo=timezone.utc)}) == line


def test_segments_chain():
    now = datetime(2026, 11, 29, 12, 5, tzinfo=timezone.utc)
    body1, sha1 = ac.build("acme", 1, ac.GENESIS, [ROW], now)
    body2, sha2 = ac.build("acme", 2, sha1, [{**ROW, "id": "a2"}], now)
    assert sha1 == hashlib.sha256(body1).hexdigest() and sha1 != sha2
    header, lines = ac.parse(body2)
    assert header["prev_sha256"] == sha1 and header["seq"] == 2 and header["rows"] == 1
    assert lines == [ac.canonical({**ROW, "id": "a2"})]
    # one changed character changes the hash
    assert hashlib.sha256(body1.replace(b'\\"n\\": 1', b'\\"n\\": 2')).hexdigest() != sha1


def test_server_time_text_keeps_milliseconds():
    assert ac._ch(datetime(2026, 11, 29, 12, 0, 0, 123456, tzinfo=timezone.utc)) == "2026-11-29 12:00:00.123"
