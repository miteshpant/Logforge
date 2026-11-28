#!/usr/bin/env python3
"""
Commercial license files for Logforge (LICENSING.md). For the licensor only.

    # once, on a trusted machine: a key pair. Keep the private key offline;
    # put the public key in apps/api/license_keys.py.
    python scripts/license_tool.py keygen --out ~/logforge-license-keys

    # a license for a customer
    python scripts/license_tool.py sign --key ~/logforge-license-keys/private.pem \\
        --licensee "Acme Corp" --id LF-2026-0001 --expires 2027-12-01 \\
        --max-gb-per-day 500 --max-tenants 10 > acme.license.json

    # check one (with the public keys built into this checkout)
    python scripts/license_tool.py verify acme.license.json

The customer sets LOGFORGE_LICENSE_FILE to the file's path (or puts its JSON
in LOGFORGE_LICENSE); the admin UI's home page shows the result.
"""

import argparse
import json
import os
import sys
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import licensing  # noqa: E402


def keygen(out: str) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import (BestAvailableEncryption, Encoding, NoEncryption,
                                                              PrivateFormat, PublicFormat)
    import getpass

    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, "private.pem")
    if os.path.exists(path):
        sys.exit(f"{path} exists; not overwriting a key")
    passphrase = getpass.getpass("Passphrase for the private key (empty for none): ").encode()
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8,
                            BestAvailableEncryption(passphrase) if passphrase else NoEncryption())
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(pem)
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    print(f"Private key: {path} (keep it offline; anyone holding it can issue licenses)")
    print(f"Public key, for apps/api/license_keys.py TRUSTED_PUBLIC_KEYS:\n{public}")


def sign(args) -> None:
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    import getpass

    with open(args.key, "rb") as f:
        data = f.read()
    passphrase = None
    if b"ENCRYPTED" in data:
        passphrase = getpass.getpass("Passphrase: ").encode()
    key = load_pem_private_key(data, passphrase)
    payload = {"licensee": args.licensee, "license_id": args.id, "issued": args.issued or date.today().isoformat(),
               "expires": args.expires, "max_gb_per_day": args.max_gb_per_day, "max_tenants": args.max_tenants,
               "service_use": args.service_use, "notes": args.notes or ""}
    print(json.dumps(licensing.sign(payload, key), indent=2))


def verify(path: str) -> None:
    from license_keys import TRUSTED_PUBLIC_KEYS

    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    try:
        lic = licensing.verify(doc, TRUSTED_PUBLIC_KEYS)
    except licensing.LicenseError as e:
        sys.exit(f"invalid: {e}")
    print(json.dumps(lic.public(), indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    k = sub.add_parser("keygen")
    k.add_argument("--out", required=True)
    s = sub.add_parser("sign")
    s.add_argument("--key", required=True)
    s.add_argument("--licensee", required=True)
    s.add_argument("--id", required=True)
    s.add_argument("--issued")
    s.add_argument("--expires", required=True)
    s.add_argument("--max-gb-per-day", type=float, required=True)
    s.add_argument("--max-tenants", type=int, required=True)
    s.add_argument("--service-use", action="store_true", help="may offer Logforge to others (MSSP, hosting)")
    s.add_argument("--notes")
    v = sub.add_parser("verify")
    v.add_argument("file")
    args = parser.parse_args()
    if args.command == "keygen":
        keygen(args.out)
    elif args.command == "sign":
        sign(args)
    else:
        verify(args.file)


if __name__ == "__main__":
    main()
