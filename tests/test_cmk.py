"""
Customer-managed keys (apps/api/cmk.py): envelope encryption under a tenant's KMS key, with fake
Vault transit and Azure Key Vault services and a stubbed AWS KMS; revoking the key at the KMS makes
the tenant's secrets unreadable, other tenants are unaffected, and old platform-sealed values still open.
"""

import base64
import json
import os
import sys

import httpx
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import cmk  # noqa: E402
from integrations.secrets import SecretBox  # noqa: E402


class MemoryKeyStore(cmk.KeyStore):
    def __init__(self, platform):
        self.platform, self.rows = platform, {}

    def get(self, tenant_id):
        return self.rows.get(tenant_id)

    def save(self, key):
        from copy import deepcopy

        self.rows[key.customer_id] = deepcopy(key)
        cmk.forget(key.customer_id)


class FakeVault:
    """Vault transit: encrypt/decrypt under named keys; a key can be deleted (revoked)."""

    def __init__(self):
        self.keys = {"tenant-a": Fernet.generate_key()}
        self.calls = []

    def __call__(self, request: httpx.Request):
        self.calls.append(request.url.path)
        if request.headers.get("X-Vault-Token") != "s.good":
            return httpx.Response(403, json={"errors": ["permission denied"]})
        op, name = request.url.path.split("/")[-2:]
        if name not in self.keys:
            return httpx.Response(400, json={"errors": ["encryption key not found"]})
        f = Fernet(self.keys[name])
        body = json.loads(request.content)
        if op == "encrypt":
            return httpx.Response(200, json={"data": {"ciphertext": "vault:v1:" + f.encrypt(base64.b64decode(body["plaintext"])).decode()}})
        plain = f.decrypt(body["ciphertext"].removeprefix("vault:v1:").encode())
        return httpx.Response(200, json={"data": {"plaintext": base64.b64encode(plain).decode()}})


@pytest.fixture
def setup():
    platform = SecretBox(Fernet.generate_key().decode())
    store = MemoryKeyStore(platform)
    vault = FakeVault()
    ring = cmk.KeyRing(store, http_factory=lambda: httpx.Client(transport=httpx.MockTransport(vault)))
    cmk._cache.clear()
    return platform, store, vault, ring


VAULT = {"address": "https://vault.acme.test", "key_name": "tenant-a"}


def test_envelope_round_trip_and_revocation(setup):
    platform, store, vault, ring = setup
    old = platform.seal({"api_token": "before-cmk"})
    key = ring.configure("acme", "vault_transit", VAULT, {"token": "s.good"}, "admin1")
    assert key.wrapped_dek.startswith("vault:v1:") and "s.good" not in key.sealed_secrets
    assert key.public() == {"provider": "vault_transit", "config": VAULT, "status": "active",
                            "credentials_set": True, "updated_by": "admin1"}
    sealed = ring.seal("acme", {"api_token": "t0p"}, platform)
    assert sealed.startswith(cmk.PREFIX)
    assert ring.open("acme", sealed, platform) == {"api_token": "t0p"}
    assert ring.open("acme", old, platform) == {"api_token": "before-cmk"}  # platform-sealed still opens
    with pytest.raises(Exception):
        platform.open(sealed)  # the platform key alone can't read it
    # another tenant without a key: platform key, unaffected
    other = ring.seal("globex", {"x": "y"}, platform)
    assert not other.startswith(cmk.PREFIX) and ring.open("globex", other, platform) == {"x": "y"}

    # the customer deletes the key in its KMS: once the cache lapses, its secrets can't be read
    del vault.keys["tenant-a"]
    cmk._cache.clear()
    with pytest.raises(cmk.KeyError_, match="customer key unavailable"):
        ring.open("acme", sealed, platform)
    assert ring.open("globex", other, platform) == {"x": "y"}


def test_a_key_that_does_not_work_is_refused(setup):
    platform, store, vault, ring = setup
    with pytest.raises(cmk.KeyError_, match="refused \\(403\\)"):
        ring.configure("acme", "vault_transit", VAULT, {"token": "s.bad"}, "admin1")
    with pytest.raises(cmk.KeyError_, match="missing key_name"):
        ring.configure("acme", "vault_transit", {"address": "https://v"}, {"token": "s.good"}, "admin1")
    assert store.get("acme") is None


def test_rotation_keeps_the_data_key(setup):
    platform, store, vault, ring = setup
    ring.configure("acme", "vault_transit", VAULT, {"token": "s.good"}, "admin1")
    sealed = ring.seal("acme", {"k": "v"}, platform)
    vault.keys["tenant-a-2026"] = Fernet.generate_key()
    ring.configure("acme", "vault_transit", {**VAULT, "key_name": "tenant-a-2026"}, {}, "admin1")  # keeps credentials
    del vault.keys["tenant-a"]  # the old key can go: the data key is now wrapped by the new one
    cmk._cache.clear()
    assert ring.open("acme", sealed, platform) == {"k": "v"}


def test_disable_stops_new_sealing_but_old_values_open(setup):
    platform, store, vault, ring = setup
    ring.configure("acme", "vault_transit", VAULT, {"token": "s.good"}, "admin1")
    sealed = ring.seal("acme", {"k": "v"}, platform)
    ring.disable("acme", "admin1")
    assert not ring.seal("acme", {"k": "w"}, platform).startswith(cmk.PREFIX)
    assert ring.open("acme", sealed, platform) == {"k": "v"}


def test_azure_key_vault_wrap_unwrap():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    oaep = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)
    seen = []

    def kv(request: httpx.Request):
        seen.append(str(request.url))
        if "login.microsoftonline.com" in str(request.url):
            assert b"client_secret=sp-secret" in request.content
            return httpx.Response(200, json={"access_token": "aad-token"})
        assert request.headers["Authorization"] == "Bearer aad-token"
        body = json.loads(request.content)
        assert body["alg"] == "RSA-OAEP-256"
        raw = cmk._unb64url(body["value"])
        if "/wrapkey" in request.url.path:
            return httpx.Response(200, json={"kid": "https://acme.vault.azure.net/keys/logforge/v1",
                                             "value": cmk._b64url(private.public_key().encrypt(raw, oaep))})
        return httpx.Response(200, json={"value": cmk._b64url(private.decrypt(raw, oaep))})

    p = cmk.provider("azure_key_vault", {"vault_url": "https://acme.vault.azure.net", "key_name": "logforge",
                                         "tenant_id": "t1", "client_id": "c1"}, {"client_secret": "sp-secret"},
                     httpx.Client(transport=httpx.MockTransport(kv)))
    dek = os.urandom(32)
    wrapped = p.wrap(dek)
    assert p.unwrap(wrapped) == dek
    assert any("/keys/logforge/v1/unwrapkey" in u for u in seen)  # unwraps with the version that wrapped


def test_aws_kms_with_a_stub():
    from botocore.stub import Stubber

    p = cmk.provider("aws_kms", {"key_id": "arn:aws:kms:eu-west-1:111122223333:key/abc", "region": "eu-west-1"},
                     {"access_key_id": "AKIAIOSFODNN7EXAMPLE", "secret_access_key": "x" * 40})
    client = p._client()
    dek = os.urandom(32)
    with Stubber(client) as stub:
        stub.add_response("encrypt", {"CiphertextBlob": b"wrapped-" + dek, "KeyId": "abc"},
                          {"KeyId": "arn:aws:kms:eu-west-1:111122223333:key/abc", "Plaintext": dek,
                           "EncryptionContext": {"logforge": "tenant-data-key"}})
        stub.add_response("decrypt", {"Plaintext": dek, "KeyId": "abc"},
                          {"CiphertextBlob": b"wrapped-" + dek, "KeyId": "arn:aws:kms:eu-west-1:111122223333:key/abc",
                           "EncryptionContext": {"logforge": "tenant-data-key"}})
        stub.add_client_error("decrypt", "DisabledException", "key is disabled")
        wrapped = p.wrap(dek)
        assert p.unwrap(wrapped) == dek
        with pytest.raises(cmk.KeyError_, match="DisabledException|disabled"):
            p.unwrap(wrapped)


def test_stores_use_the_tenant_key(setup, monkeypatch):
    """IntegrationStore seals with the tenant's key when it has one; listings survive an unavailable key."""
    platform, store, vault, ring = setup
    from integrations.store import IntegrationStore

    class Client:
        rows = []

        def insert(self, table, rows, column_names):
            self.rows.append(dict(zip(column_names, rows[0])))

        def query(self, sql, parameters=None):
            r = self.rows[-1]
            return type("R", (), {"result_rows": [[r["id"], r["name"], r["kind"], r["config"], r["secrets"],
                                                  r["enabled"], r["updated_by"], "now"]]})()

    cmk.use_ring(ring)
    try:
        ring.configure("acme", "vault_transit", VAULT, {"token": "s.good"}, "admin1")
        istore = IntegrationStore(Client(), box=platform)
        monkeypatch.setattr(istore, "_rows", lambda t, i=None: [{"id": "i1", "name": "okta", "kind": "okta",
                                                                 "config": {}, "_secrets": Client.rows[-1]["secrets"],
                                                                 "enabled": True, "updated_by": "a", "updated_at": ""}]
                            if Client.rows else [])
        istore.save("acme", {"name": "okta", "kind": "okta", "config": {}}, {"api_token": "t0p"}, "admin1")
        assert Client.rows[-1]["secrets"].startswith(cmk.PREFIX)
        assert istore.get("acme", "i1", with_secrets=True)["secrets"] == {"api_token": "t0p"}
        del vault.keys["tenant-a"]
        cmk._cache.clear()
        assert istore.list("acme")[0]["secrets_set"] == ["(customer key unavailable)"]
    finally:
        cmk.use_ring(None)
