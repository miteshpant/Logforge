#!/usr/bin/env python3
"""
Air-gapped install bundle (enterprise plan Phase 6, docs/airgap.md).

  build   --out DIR [--images] [--intel FILE.jsonl] [--signing-key KEY.pem]
          Copies what an offline install needs into DIR: the compose files, Helm chart, ClickHouse
          migrations and configuration, packs and rules, docs, the API's Python wheels (if a
          wheelhouse is given), the container images (docker save, with --images) and a threat
          intelligence snapshot; writes MANIFEST.json (every file's SHA-256 and size), SHA256SUMS,
          and, with a key, MANIFEST.json.sig (Ed25519).
  verify  DIR [--public-key KEY.pem]
          Checks every file against the manifest (and the signature): nothing missing, nothing
          added, nothing changed. Run it on the offline side before installing.
  export-intel --out FILE.jsonl [--tenant T]
          Indicators from a connected deployment's ClickHouse, for the bundle.
  import-intel FILE.jsonl --tenant T
          Loads a snapshot into the offline deployment (source "offline-bundle").

The images are the ones compose names (image: lines); build the logforge/* ones first.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
CONTENT = [
    "infra/docker/compose.yml", "infra/docker/clickhouse", "infra/helm", "packages", "docs",
    "apps/api/requirements.txt", "LICENSE", "README.md", "CHANGELOG.md", "VERSION",
]
SKIP = re.compile(r"(__pycache__|\.pyc$|node_modules|\.git/|\.DS_Store)")
COMPOSE = ROOT / "infra" / "docker" / "compose.yml"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def images(compose: Path = COMPOSE) -> List[str]:
    """Every image the compose file names, once each, in order."""
    found: List[str] = []
    for line in compose.read_text().splitlines():
        m = re.match(r"\s+image:\s*([^\s#]+)", line)
        if m and m.group(1) not in found:
            found.append(m.group(1))
    return found


def copy_content(out: Path) -> None:
    for rel in CONTENT:
        src = ROOT / rel
        if not src.exists():
            continue
        dest = out / "content" / rel
        if src.is_dir():
            for f in sorted(src.rglob("*")):
                if f.is_file() and not SKIP.search(str(f)):
                    target = dest / f.relative_to(src)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, target)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)


def save_images(out: Path, names: List[str]) -> List[Dict[str, str]]:
    saved = []
    (out / "images").mkdir(parents=True, exist_ok=True)
    for name in names:
        file = out / "images" / (re.sub(r"[^A-Za-z0-9_.-]", "_", name) + ".tar")
        subprocess.run(["docker", "save", "-o", str(file), name], check=True)
        saved.append({"image": name, "file": str(file.relative_to(out))})
    return saved


def manifest(out: Path, meta: Dict) -> Dict:
    files = {}
    for f in sorted(out.rglob("*")):
        rel = str(f.relative_to(out))
        if f.is_file() and rel not in ("MANIFEST.json", "MANIFEST.json.sig", "SHA256SUMS"):
            files[rel] = {"sha256": sha256(f), "bytes": f.stat().st_size}
    return {**meta, "files": files}


def sign(data: bytes, key_pem: bytes) -> str:
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    return base64.b64encode(load_pem_private_key(key_pem, password=None).sign(data)).decode()


def build(out: Path, with_images: bool, intel: Optional[Path], signing_key: Optional[Path],
          wheelhouse: Optional[Path] = None) -> Dict:
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} is not empty")
    out.mkdir(parents=True, exist_ok=True)
    copy_content(out)
    names = images()
    saved = save_images(out, names) if with_images else []
    if intel:
        (out / "intel").mkdir(exist_ok=True)
        shutil.copy2(intel, out / "intel" / "indicators.jsonl")
    if wheelhouse:
        shutil.copytree(wheelhouse, out / "wheels")
    version = (ROOT / "VERSION").read_text().strip() if (ROOT / "VERSION").exists() else "dev"
    (out / "install.sh").write_text(INSTALL)
    os.chmod(out / "install.sh", 0o755)
    meta = {"logforge_offline_bundle": 1, "version": version, "built_at": datetime.now(timezone.utc).isoformat(),
            "images": names, "images_included": bool(saved), "intel_included": bool(intel)}
    m = manifest(out, meta)
    data = json.dumps(m, indent=2, sort_keys=True).encode()
    (out / "MANIFEST.json").write_bytes(data)
    (out / "SHA256SUMS").write_text("".join(f"{v['sha256']}  {k}\n" for k, v in m["files"].items()))
    if signing_key:
        (out / "MANIFEST.json.sig").write_text(sign(data, signing_key.read_bytes()))
    return m


def verify(out: Path, public_key: Optional[Path] = None) -> List[str]:
    problems: List[str] = []
    data = (out / "MANIFEST.json").read_bytes()
    if public_key:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.serialization import load_pem_public_key

        sig = out / "MANIFEST.json.sig"
        if not sig.exists():
            problems.append("MANIFEST.json.sig: missing (a public key was given)")
        else:
            try:
                load_pem_public_key(public_key.read_bytes()).verify(base64.b64decode(sig.read_text()), data)
            except (InvalidSignature, ValueError):
                problems.append("MANIFEST.json.sig: the signature doesn't verify")
    m = json.loads(data)
    listed = m["files"]
    present = {str(f.relative_to(out)) for f in out.rglob("*") if f.is_file()} - {"MANIFEST.json",
                                                                                  "MANIFEST.json.sig", "SHA256SUMS"}
    for rel in sorted(set(listed) - present):
        problems.append(f"{rel}: missing")
    for rel in sorted(present - set(listed)):
        problems.append(f"{rel}: not in the manifest")
    for rel in sorted(set(listed) & present):
        if sha256(out / rel) != listed[rel]["sha256"]:
            problems.append(f"{rel}: changed")
    return problems


def _client():
    """ClickHouse from the same CLICKHOUSE_* settings the API reads."""
    sys.path.insert(0, str(ROOT / "apps" / "api"))
    import dependencies
    from app_config import load_config

    dependencies.config = dependencies.config or load_config()
    return dependencies.get_clickhouse_client()


def export_intel(path: Path, tenant: Optional[str]) -> int:
    client = _client()
    where = "WHERE deleted = 0" + (" AND tenant_id = {t:String}" if tenant else "")
    rows = client.query("SELECT indicator_type, value, threat_type, confidence, source, tags, description "
                        f"FROM threat_indicators_mt FINAL {where} LIMIT 5000000",
                        parameters={"t": tenant} if tenant else None)
    n = 0
    with path.open("w") as f:
        for r in rows.result_rows:
            f.write(json.dumps(dict(zip(rows.column_names, r)), default=str) + "\n")
            n += 1
    return n


def import_intel(path: Path, tenant: str) -> int:
    import asyncio

    _client()  # the same settings, for the DAO's database layer
    from threat_feeds import clean
    from threat_intel import Indicator
    from threat_intel_store import ThreatIntelDAO

    now = datetime.now(timezone.utc)
    batch = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        cleaned = clean(r["value"], r["indicator_type"])
        if cleaned is None:
            continue
        kind, value = cleaned
        batch.append(Indicator(value=value, indicator_type=kind, threat_type=r.get("threat_type") or "unknown",
                               confidence=int(r.get("confidence") or 50), source=f"offline-bundle:{r.get('source', '')}",
                               tags=list(r.get("tags") or []), first_seen=now, last_seen=now,
                               description=r.get("description") or ""))
    asyncio.run(ThreatIntelDAO().upsert_indicators(tenant, batch, "offline-bundle", now))
    return len(batch)


INSTALL = """#!/usr/bin/env bash
# Logforge offline install (docs/airgap.md). Run on the offline host, from the bundle directory.
set -euo pipefail
cd "$(dirname "$0")"
python3 -c 'import json,hashlib,sys,pathlib
m=json.load(open("MANIFEST.json"))
bad=[k for k,v in m["files"].items() if hashlib.sha256(pathlib.Path(k).read_bytes()).hexdigest()!=v["sha256"]]
sys.exit("changed or missing: "+", ".join(bad) if bad else 0)'
for tar in images/*.tar; do [ -e "$tar" ] && docker load -i "$tar"; done
export LOGFORGE_OFFLINE=1
docker compose -f content/infra/docker/compose.yml up -d
echo "Logforge is starting offline. Import intelligence with: scripts/airgap_bundle.py import-intel intel/indicators.jsonl --tenant <id>"
"""


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--out", type=Path, required=True)
    b.add_argument("--images", action="store_true")
    b.add_argument("--intel", type=Path)
    b.add_argument("--signing-key", type=Path)
    b.add_argument("--wheelhouse", type=Path)
    v = sub.add_parser("verify")
    v.add_argument("dir", type=Path)
    v.add_argument("--public-key", type=Path)
    e = sub.add_parser("export-intel")
    e.add_argument("--out", type=Path, required=True)
    e.add_argument("--tenant")
    i = sub.add_parser("import-intel")
    i.add_argument("file", type=Path)
    i.add_argument("--tenant", required=True)
    a = p.parse_args(argv)
    if a.cmd == "build":
        m = build(a.out, a.images, a.intel, a.signing_key, a.wheelhouse)
        print(f"Bundle {m['version']}: {len(m['files'])} files, images {'included' if m['images_included'] else 'not included'}")
        return 0
    if a.cmd == "verify":
        problems = verify(a.dir, a.public_key)
        print("\n".join(problems) if problems else "Bundle verified.")
        return 1 if problems else 0
    if a.cmd == "export-intel":
        print(f"{export_intel(a.out, a.tenant)} indicators written")
        return 0
    print(f"{import_intel(a.file, a.tenant)} indicators imported")
    return 0


if __name__ == "__main__":
    sys.exit(main())
