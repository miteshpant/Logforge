"""
Public keys that commercial license files are verified against (licensing.py).

Only the licensor holds the matching private keys. To create the key pair,
once, on a trusted machine (never in CI, never committed):

    python scripts/license_tool.py keygen --out ~/logforge-license-keys

then add the printed public key here (hex) and keep the private key file
offline (a password manager or hardware token). Several keys can be listed so
a new key can be rolled in before the old one is retired.

While this list is empty, commercial license files can't be verified: the
admin UI says so, and everything keeps working (LICENSING.md).
"""

TRUSTED_PUBLIC_KEYS: list[str] = []
