"""
Customer-managed keys (enterprise plan Phase 6, docs/enterprise.md#customer-managed-keys).

By default a tenant's stored secrets (integration and connector credentials, SSO client
secrets) are sealed under the platform key, LOGFORGE_SECRETS_KEY. A tenant can bring its own key
in its own KMS instead: AWS KMS, Azure Key Vault, Google Cloud KMS or HashiCorp Vault (transit).

Envelope encryption: the tenant gets a random data key (a Fernet key); only the data key
*wrapped by the tenant's KMS key* is stored (tenant_keys_mt). To read a secret, Logforge asks the
tenant's KMS to unwrap the data key (cached in memory for CACHE_SECONDS). So:

- the tenant can see every use of its key in its KMS audit log;
- disabling or deleting the key in its KMS makes the tenant's sealed secrets unreadable within
  CACHE_SECONDS (crypto-shredding): connectors and actions then fail with "customer key unavailable";
- rotating re-wraps the same data key under the key's new version (nothing to re-encrypt).

Values sealed this way start with "cmk1:", so values sealed before a tenant turned it on still
open with the platform key; they move to the tenant key the next time they're saved, or at once
with rewrap_all() (routers/cmk_api: POST /v1/keys/reseal).

What this does not cover, said in the docs: ClickHouse's own files (log data) are encrypted at
rest with the deployment's disk encryption (an encrypted ClickHouse disk or the volume's), under
the operator's key, not per tenant.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

import httpx
from cryptography.fernet import Fernet, InvalidToken

PREFIX = "cmk1:"
CACHE_SECONDS = 300
PROVIDERS = ("aws_kms", "azure_key_vault", "gcp_kms", "vault_transit")


class KeyError_(RuntimeError):
    """The tenant's key can't be used (unreachable, disabled, wrong configuration)."""


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# -- providers -------------------------------------------------------------------------------------

class Provider:
    """wrap/unwrap a data key with the tenant's key. config: non-secret settings; secrets: credentials."""

    required: tuple = ()
    secret_names: tuple = ()

    def __init__(self, config: Dict[str, Any], secrets: Dict[str, str], http: Optional[httpx.Client] = None):
        missing = [k for k in self.required if not config.get(k)]
        if missing:
            raise KeyError_(f"missing {', '.join(missing)}")
        self.config, self.secrets = config, secrets
        self.http = http or httpx.Client(timeout=10)

    def wrap(self, dek: bytes) -> str:
        raise NotImplementedError

    def unwrap(self, wrapped: str) -> bytes:
        raise NotImplementedError

    def _post(self, url: str, **kwargs) -> Dict[str, Any]:
        try:
            r = self.http.post(url, **kwargs)
        except httpx.HTTPError as e:
            raise KeyError_(f"the key service can't be reached ({type(e).__name__})") from None
        if r.status_code >= 400:
            raise KeyError_(f"the key service refused ({r.status_code}): {r.text[:200]}")
        return r.json()


class AwsKms(Provider):
    required = ("key_id", "region")
    secret_names = ("access_key_id", "secret_access_key")

    def _client(self):
        import boto3

        if getattr(self, "_kms", None) is None:
            kwargs = {"region_name": self.config["region"]}
            if self.secrets.get("access_key_id"):
                kwargs.update(aws_access_key_id=self.secrets["access_key_id"],
                              aws_secret_access_key=self.secrets.get("secret_access_key"))
            self._kms = boto3.client("kms", **kwargs)
        return self._kms

    def wrap(self, dek: bytes) -> str:
        try:
            return _b64(self._client().encrypt(KeyId=self.config["key_id"], Plaintext=dek,
                                               EncryptionContext={"logforge": "tenant-data-key"})["CiphertextBlob"])
        except Exception as e:  # noqa: BLE001 - botocore errors
            raise KeyError_(f"AWS KMS refused: {type(e).__name__}: {str(e)[:200]}") from None

    def unwrap(self, wrapped: str) -> bytes:
        try:
            return self._client().decrypt(CiphertextBlob=base64.b64decode(wrapped), KeyId=self.config["key_id"],
                                          EncryptionContext={"logforge": "tenant-data-key"})["Plaintext"]
        except Exception as e:  # noqa: BLE001
            raise KeyError_(f"AWS KMS refused: {type(e).__name__}: {str(e)[:200]}") from None


class AzureKeyVault(Provider):
    """RSA-OAEP-256 wrapKey/unwrapKey; a service principal (client credentials) with wrap/unwrap rights."""

    required = ("vault_url", "key_name", "tenant_id", "client_id")
    secret_names = ("client_secret",)

    def _token(self) -> str:
        body = self._post(f"https://login.microsoftonline.com/{self.config['tenant_id']}/oauth2/v2.0/token",
                          data={"grant_type": "client_credentials", "client_id": self.config["client_id"],
                                "client_secret": self.secrets.get("client_secret", ""),
                                "scope": "https://vault.azure.net/.default"})
        return body["access_token"]

    def _url(self, op: str) -> str:
        version = self.config.get("key_version") or ""
        return (f"{self.config['vault_url'].rstrip('/')}/keys/{self.config['key_name']}"
                f"{'/' + version if version else ''}/{op}?api-version=7.4")

    def wrap(self, dek: bytes) -> str:
        out = self._post(self._url("wrapkey"), headers={"Authorization": f"Bearer {self._token()}"},
                         json={"alg": "RSA-OAEP-256", "value": _b64url(dek)})
        return json.dumps({"kid": out.get("kid", ""), "value": out["value"]})

    def unwrap(self, wrapped: str) -> bytes:
        data = json.loads(wrapped)
        url = f"{data['kid']}/unwrapkey?api-version=7.4" if data.get("kid") else self._url("unwrapkey")
        out = self._post(url, headers={"Authorization": f"Bearer {self._token()}"},
                         json={"alg": "RSA-OAEP-256", "value": data["value"]})
        return _unb64url(out["value"])


class GcpKms(Provider):
    """cryptoKeys.encrypt/decrypt with a service account (JSON key)."""

    required = ("key_name",)  # projects/P/locations/L/keyRings/R/cryptoKeys/K
    secret_names = ("service_account_json",)

    def _token(self) -> str:
        import jwt

        try:
            key = json.loads(self.secrets.get("service_account_json") or "")
        except ValueError:
            raise KeyError_("the service account key must be Google's JSON key file") from None
        now = int(time.time())
        token_uri = key.get("token_uri") or "https://oauth2.googleapis.com/token"
        assertion = jwt.encode({"iss": key.get("client_email"), "scope": "https://www.googleapis.com/auth/cloudkms",
                                "aud": token_uri, "iat": now, "exp": now + 3600}, key.get("private_key"), algorithm="RS256")
        return self._post(token_uri, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                           "assertion": assertion})["access_token"]

    def wrap(self, dek: bytes) -> str:
        out = self._post(f"https://cloudkms.googleapis.com/v1/{self.config['key_name']}:encrypt",
                         headers={"Authorization": f"Bearer {self._token()}"}, json={"plaintext": _b64(dek)})
        return out["ciphertext"]

    def unwrap(self, wrapped: str) -> bytes:
        out = self._post(f"https://cloudkms.googleapis.com/v1/{self.config['key_name']}:decrypt",
                         headers={"Authorization": f"Bearer {self._token()}"}, json={"ciphertext": wrapped})
        return base64.b64decode(out["plaintext"])


class VaultTransit(Provider):
    required = ("address", "key_name")
    secret_names = ("token",)

    def _url(self, op: str) -> str:
        mount = (self.config.get("mount") or "transit").strip("/")
        return f"{self.config['address'].rstrip('/')}/v1/{mount}/{op}/{self.config['key_name']}"

    def _headers(self) -> Dict[str, str]:
        headers = {"X-Vault-Token": self.secrets.get("token", "")}
        if self.config.get("namespace"):
            headers["X-Vault-Namespace"] = self.config["namespace"]
        return headers

    def wrap(self, dek: bytes) -> str:
        return self._post(self._url("encrypt"), headers=self._headers(), json={"plaintext": _b64(dek)})["data"]["ciphertext"]

    def unwrap(self, wrapped: str) -> bytes:
        out = self._post(self._url("decrypt"), headers=self._headers(), json={"ciphertext": wrapped})
        return base64.b64decode(out["data"]["plaintext"])


CLASSES = {"aws_kms": AwsKms, "azure_key_vault": AzureKeyVault, "gcp_kms": GcpKms, "vault_transit": VaultTransit}


def provider(kind: str, config: Dict[str, Any], secrets: Dict[str, str], http: Optional[httpx.Client] = None) -> Provider:
    if kind not in CLASSES:
        raise KeyError_(f"unknown key provider {kind!r} ({', '.join(PROVIDERS)})")
    return CLASSES[kind](config, secrets, http)


# -- tenant keys -----------------------------------------------------------------------------------

@dataclass
class TenantKey:
    customer_id: str
    provider: str
    config: Dict[str, Any]
    sealed_secrets: str  # the KMS credentials, under the platform key
    wrapped_dek: str
    status: str  # active | disabled
    updated_by: str = ""

    def public(self) -> Dict[str, Any]:
        return {"provider": self.provider, "config": self.config, "status": self.status,
                "credentials_set": bool(self.sealed_secrets), "updated_by": self.updated_by}


COLUMNS = ["customer_id", "provider", "config", "sealed_secrets", "wrapped_dek", "status", "updated_by"]


class KeyStore:
    def __init__(self, client, platform_box=None):
        self.client = client
        if platform_box is None:
            from integrations.secrets import SecretBox

            platform_box = SecretBox.from_env()
        self.platform = platform_box

    def get(self, tenant_id: str) -> Optional[TenantKey]:
        latest = ", ".join(f"argMax({c}, updated_at)" for c in COLUMNS[1:])
        rows = self.client.query(f"SELECT customer_id, {latest} FROM tenant_keys_mt WHERE customer_id = {{t:String}} "
                                 "GROUP BY customer_id", parameters={"t": tenant_id}).result_rows
        if not rows:
            return None
        row = dict(zip(COLUMNS, rows[0]))
        return TenantKey(**{**row, "config": json.loads(row["config"] or "{}")})

    def save(self, key: TenantKey) -> None:
        self.client.insert("tenant_keys_mt", [[key.customer_id, key.provider, json.dumps(key.config), key.sealed_secrets,
                                              key.wrapped_dek, key.status, key.updated_by]], column_names=COLUMNS)
        forget(key.customer_id)


_cache: Dict[str, tuple] = {}
_lock = threading.Lock()


def forget(tenant_id: str) -> None:
    with _lock:
        _cache.pop(tenant_id, None)


class KeyRing:
    """Per-tenant sealing over a KeyStore. Thread-safe; data keys cached CACHE_SECONDS."""

    def __init__(self, store: KeyStore, http_factory: Callable[[], Optional[httpx.Client]] = lambda: None,
                 clock: Callable[[], float] = time.time):
        self.store, self.http_factory, self.clock = store, http_factory, clock

    def _provider(self, key: TenantKey) -> Provider:
        return provider(key.provider, key.config, self.store.platform.open(key.sealed_secrets), self.http_factory())

    def _fernet(self, tenant_id: str) -> Optional[Fernet]:
        now = self.clock()
        with _lock:
            hit = _cache.get(tenant_id)
            if hit and now - hit[0] < CACHE_SECONDS:
                return hit[1]
        key = self.store.get(tenant_id)
        if key is None or key.status != "active":
            fernet = None
        else:
            try:
                fernet = Fernet(base64.urlsafe_b64encode(self._provider(key).unwrap(key.wrapped_dek)))
            except KeyError_ as e:
                raise KeyError_(f"customer key unavailable: {e}") from None
        with _lock:
            _cache[tenant_id] = (now, fernet)
        return fernet

    def configure(self, tenant_id: str, kind: str, config: Dict[str, Any], secrets: Dict[str, str], user_id: str,
                  keep_dek: bool = True) -> TenantKey:
        """Turn on (or re-point, e.g. after a rotation) the tenant's key: the data key is wrapped under it and
        unwrapped again, so a key that doesn't work is refused before anything depends on it."""
        current = self.store.get(tenant_id)
        dek = None
        if keep_dek and current and current.status == "active":
            dek = self._provider(current).unwrap(current.wrapped_dek)
        dek = dek or base64.urlsafe_b64decode(Fernet.generate_key())
        sealed = self.store.platform.seal(secrets) if secrets else (current.sealed_secrets if current else "")
        candidate = TenantKey(tenant_id, kind, config, sealed, "", "active", user_id)
        p = self._provider(candidate)
        candidate.wrapped_dek = p.wrap(dek)
        if p.unwrap(candidate.wrapped_dek) != dek:
            raise KeyError_("the key service returned a different key on unwrap")
        self.store.save(candidate)
        return candidate

    def disable(self, tenant_id: str, user_id: str) -> None:
        """Stop using the tenant key for new values. Values already sealed under it still need it."""
        key = self.store.get(tenant_id)
        if key:
            key.status, key.updated_by = "disabled", user_id
            self.store.save(key)

    def seal(self, tenant_id: str, values: Dict[str, str], platform_box) -> str:
        if not values:
            return ""
        fernet = self._fernet(tenant_id) if tenant_id else None
        if fernet is None:
            return platform_box.seal(values)
        return PREFIX + fernet.encrypt(json.dumps(values).encode()).decode()

    def open(self, tenant_id: str, sealed: str, platform_box) -> Dict[str, str]:
        if not sealed:
            return {}
        if not sealed.startswith(PREFIX):
            return platform_box.open(sealed)
        key = self.store.get(tenant_id)
        if key is None:
            raise KeyError_("customer key unavailable: this value was sealed with a key that's no longer configured")
        if key.status == "active":
            fernet = self._fernet(tenant_id)
        else:  # disabled for new values; old ones still open while the tenant's KMS allows it
            try:
                fernet = Fernet(base64.urlsafe_b64encode(self._provider(key).unwrap(key.wrapped_dek)))
            except KeyError_ as e:
                raise KeyError_(f"customer key unavailable: {e}") from None
        try:
            return json.loads(fernet.decrypt(sealed[len(PREFIX):].encode()))
        except InvalidToken:
            raise KeyError_("customer key unavailable: the value doesn't open with the tenant's data key") from None


_RING: Optional[KeyRing] = None
_NO_RING_UNTIL = 0.0


def ring() -> Optional[KeyRing]:
    """The deployment's key ring, or None when tenant_keys_mt isn't there (migration 059; re-checked each minute)."""
    global _RING, _NO_RING_UNTIL
    if _RING is None and time.time() >= _NO_RING_UNTIL:
        try:
            from dependencies import get_clickhouse_client

            client = get_clickhouse_client()
            if client.query("EXISTS TABLE tenant_keys_mt").result_rows[0][0]:
                _RING = KeyRing(KeyStore(client))
        except Exception:  # noqa: BLE001 - no database here (tools, tests): platform key only
            pass
        if _RING is None:
            _NO_RING_UNTIL = time.time() + 60
    return _RING


def use_ring(r: Optional[KeyRing]) -> None:
    """Set the key ring (tests, tools)."""
    global _RING
    _RING = r


def seal_for(tenant_id: str, values: Dict[str, str], platform_box) -> str:
    r = ring()
    return r.seal(tenant_id, values, platform_box) if r else platform_box.seal(values)


def open_for(tenant_id: str, sealed: str, platform_box) -> Dict[str, str]:
    if sealed and sealed.startswith(PREFIX):
        r = ring()
        if r is None:
            raise KeyError_("customer key unavailable: no key ring in this process")
        return r.open(tenant_id, sealed, platform_box)
    return platform_box.open(sealed) if sealed else {}
