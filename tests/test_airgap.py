"""Air-gapped mode and bundle (apps/api/offline.py, scripts/airgap_bundle.py)."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))
sys.path.insert(0, str(ROOT / "scripts"))

import airgap_bundle as ab  # noqa: E402
import offline  # noqa: E402


def test_offline_allows_only_internal_hosts(monkeypatch):
    assert offline.allowed_url("https://feodotracker.abuse.ch/x")  # online: anything
    monkeypatch.setenv("LOGFORGE_OFFLINE", "1")
    monkeypatch.setenv("LOGFORGE_OFFLINE_ALLOW_HOSTS", "intel.corp.example")
    for url in ("http://10.1.2.3/feed", "http://ollama:11434", "https://misp.svc.cluster.local", "http://[::1]/",
                "https://intel.corp.example/feed"):
        assert offline.allowed_url(url), url
    for url in ("https://feodotracker.abuse.ch/x", "https://8.8.8.8/", "https://api.anthropic.com"):
        assert not offline.allowed_url(url), url
    assert offline.feed_allowed(SimpleNamespace(kind="community", url=""))
    assert not offline.feed_allowed(SimpleNamespace(kind="feodo", url="https://feodotracker.abuse.ch/x"))


def test_offline_refuses_external_ai(monkeypatch):
    from ai.providers.config import ProviderConfigError, ProviderSettings, build_provider

    monkeypatch.setenv("LOGFORGE_OFFLINE", "1")
    external = ProviderSettings(name="claude", kind="anthropic", model="m", api_key_env="", base_url="", external=True)
    with pytest.raises(ProviderConfigError, match="offline"):
        build_provider(external)
    local = ProviderSettings(name="local", kind="ollama", model="m", api_key_env="", base_url="http://ollama:11434",
                             external=False)
    assert build_provider(local) is not None


def test_offline_feeds_are_skipped(monkeypatch):
    import asyncio

    import threat_feed_scheduler as sched

    monkeypatch.setenv("LOGFORGE_OFFLINE", "1")
    feed = SimpleNamespace(id="f1", name="feodo", kind="feodo", url="https://feodotracker.abuse.ch/x")

    class Dao:
        async def list_feeds(self):
            return [("acme", feed)]

    monkeypatch.setattr(sched, "due_feeds", lambda feeds, now: feeds)
    ran = []
    monkeypatch.setattr(sched, "run_feed", lambda *a, **k: ran.append(a))
    out = asyncio.run(sched.run_due_feeds(Dao(), index=SimpleNamespace(invalidate=lambda t: None)))
    assert out[0]["status"] == "skipped" and not ran


def test_bundle_build_and_verify(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    (tmp_path / "k.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()))
    (tmp_path / "k.pub").write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                                   serialization.PublicFormat.SubjectPublicKeyInfo))
    intel = tmp_path / "intel.jsonl"
    intel.write_text(json.dumps({"indicator_type": "ip", "value": "203.0.113.9", "threat_type": "botnet_cc"}) + "\n")
    out = tmp_path / "bundle"
    m = ab.build(out, False, intel, tmp_path / "k.pem")
    assert "content/infra/docker/compose.yml" in m["files"] and "intel/indicators.jsonl" in m["files"]
    assert any(f.startswith("content/infra/docker/clickhouse/migrations/") for f in m["files"])
    assert any(f.startswith("content/packages/") for f in m["files"]) and "install.sh" in m["files"]
    assert "clickhouse/clickhouse-server:23.8" in m["images"] and not m["images_included"]
    assert ab.verify(out, tmp_path / "k.pub") == []
    (out / "content" / "README.md").write_text("tampered")
    (out / "extra.txt").write_text("x")
    (out / "intel" / "indicators.jsonl").unlink()
    problems = ab.verify(out, tmp_path / "k.pub")
    assert "content/README.md: changed" in problems and "extra.txt: not in the manifest" in problems
    assert "intel/indicators.jsonl: missing" in problems
    manifest = json.loads((out / "MANIFEST.json").read_text())
    manifest["version"] = "forged"
    (out / "MANIFEST.json").write_text(json.dumps(manifest))
    assert "MANIFEST.json.sig: the signature doesn't verify" in ab.verify(out, tmp_path / "k.pub")
    with pytest.raises(SystemExit):
        ab.build(out, False, None, None)  # never into a non-empty directory
