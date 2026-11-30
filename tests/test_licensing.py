"""License status (LICENSING.md): the free tier measured from ingest, and
commercial licenses verified offline. Nothing here ever stops Logforge."""

import json
from datetime import date, timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import licensing

TODAY = date(2026, 11, 28)
GB = licensing.GB


def keypair():
    private = Ed25519PrivateKey.generate()
    return private, private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()


def payload(**over):
    p = {"licensee": "Acme Corp", "license_id": "LF-2026-0001", "issued": "2026-11-01", "expires": "2027-11-01",
         "max_gb_per_day": 500, "max_tenants": 10, "service_use": False}
    p.update(over)
    return p


def usage(gb_per_day, tenants=1, days=30):
    return licensing.Usage({TODAY - timedelta(days=i): int(gb_per_day * GB) for i in range(days)}, tenants)


def test_within_the_free_tier():
    s = licensing.status(usage(20), None, [], TODAY)
    assert s["state"] == "free" and s["notices"] == [] and s["usage"]["average_gb_per_day"] == 20
    assert s["limits"] == {"max_gb_per_day": 50.0, "max_tenants": 1, "source": "free_tier"}


def test_a_spike_is_fine_while_the_average_stays_under():
    u = licensing.Usage({TODAY: int(400 * GB)}, 1)  # one 400 GB day, nothing else: 13.3 GB/day on average
    s = licensing.status(u, None, [], TODAY)
    assert s["state"] == "free" and s["usage"]["peak_gb_per_day"] == 400


def test_over_the_free_tier_is_a_notice_naming_each_limit():
    s = licensing.status(usage(80, tenants=3), None, [], TODAY)
    assert s["state"] == "over_limit"
    [notice] = s["notices"]
    assert "80.0 GB/day" in notice["text"] and "3 tenants" in notice["text"] and "Nothing is stopped" in notice["text"]


def test_a_valid_license_raises_the_limits():
    private, public = keypair()
    doc = licensing.sign(payload(), private)
    s = licensing.status(usage(300, tenants=5), json.loads(json.dumps(doc)), [public], TODAY)
    assert s["state"] == "licensed" and s["license"]["state"] == "valid" and s["notices"] == []
    assert s["limits"]["max_gb_per_day"] == 500 and s["license"]["licensee"] == "Acme Corp"


def test_a_tampered_license_is_rejected_and_the_free_tier_applies():
    private, public = keypair()
    doc = licensing.sign(payload(), private)
    doc["license"]["max_gb_per_day"] = 100000
    s = licensing.status(usage(300), doc, [public], TODAY)
    assert s["state"] == "over_limit" and s["license"] is None
    assert "signature doesn't match" in s["notices"][0]["text"]


def test_a_license_signed_by_another_key_is_rejected():
    other, _ = keypair()
    _, public = keypair()
    with pytest.raises(licensing.LicenseError, match="signature"):
        licensing.verify(licensing.sign(payload(), other), [public])


def test_rolled_keys_are_all_tried():
    old, old_pub = keypair()
    _, new_pub = keypair()
    assert licensing.verify(licensing.sign(payload(), old), [new_pub, old_pub]).licensee == "Acme Corp"


def test_without_a_licensor_key_licenses_cant_be_verified():
    private, _ = keypair()
    s = licensing.status(usage(10), licensing.sign(payload(), private), [], TODAY)
    assert s["state"] == "free" and "no licensor key" in s["notices"][0]["text"]


def test_expiring_and_expired_licenses_warn_but_change_nothing_else():
    private, public = keypair()
    soon = licensing.status(usage(100), licensing.sign(payload(expires="2026-12-10"), private), [public], TODAY)
    assert soon["license"]["state"] == "expiring" and soon["license"]["days_left"] == 12 and soon["state"] == "licensed"
    gone = licensing.status(usage(100), licensing.sign(payload(expires="2026-11-01"), private), [public], TODAY)
    assert gone["license"]["state"] == "expired" and gone["state"] == "over_limit"
    assert any("expired on 2026-11-01" in n["text"] for n in gone["notices"])


def test_malformed_payloads_are_refused_at_signing():
    private, _ = keypair()
    with pytest.raises(licensing.LicenseError):
        licensing.sign(payload(expires="next year"), private)


def test_license_sources(monkeypatch, tmp_path):
    monkeypatch.delenv("LOGFORGE_LICENSE", raising=False)
    monkeypatch.delenv("LOGFORGE_LICENSE_FILE", raising=False)
    assert licensing.load_document() is None
    f = tmp_path / "license.json"
    f.write_text('{"license": {}, "signature": "x"}')
    monkeypatch.setenv("LOGFORGE_LICENSE_FILE", str(f))
    assert licensing.load_document()["signature"] == "x"
    monkeypatch.setenv("LOGFORGE_LICENSE_FILE", str(tmp_path / "missing.json"))
    assert "can't read" in licensing.load_document()["_error"]
    monkeypatch.setenv("LOGFORGE_LICENSE", '{"license": {}, "signature": "y"}')
    assert licensing.load_document()["signature"] == "y"


def test_the_trusted_key_list_holds_hex_ed25519_keys():
    from license_keys import TRUSTED_PUBLIC_KEYS

    assert all(len(k) == 64 and int(k, 16) >= 0 for k in TRUSTED_PUBLIC_KEYS)
