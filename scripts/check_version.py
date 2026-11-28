#!/usr/bin/env python3
"""
One version everywhere (docs/releases.md).

    python scripts/check_version.py              # the declarations agree
    python scripts/check_version.py --tag v0.2.0 # ...and match the release tag,
                                                 # which has a CHANGELOG section
    python scripts/check_version.py --notes v0.2.0  # print that section

Declarations: apps/api/version.py, apps/ui/package.json,
apps/admin-ui/package.json, and the Helm chart's version and appVersion.
"""

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")


def declarations(root: Path = ROOT) -> dict:
    api = re.search(r'__version__\s*=\s*"([^"]+)"', (root / "apps/api/version.py").read_text()).group(1)
    chart = (root / "deploy/helm/logforge/Chart.yaml").read_text()
    return {
        "apps/api/version.py": api,
        "apps/ui/package.json": json.loads((root / "apps/ui/package.json").read_text())["version"],
        "apps/admin-ui/package.json": json.loads((root / "apps/admin-ui/package.json").read_text())["version"],
        "Chart.yaml version": re.search(r"^version:\s*(\S+)", chart, re.M).group(1),
        "Chart.yaml appVersion": re.search(r'^appVersion:\s*"?([^"\s]+)"?', chart, re.M).group(1),
    }


def changelog_section(version: str, root: Path = ROOT) -> str:
    text = (root / "CHANGELOG.md").read_text()
    match = re.search(rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)", text, re.M | re.S)
    return match.group(1).strip() if match else ""


def problems(tag: str = "", root: Path = ROOT) -> list:
    found = declarations(root)
    out = [f"{k} is {v!r}, not a semantic version" for k, v in found.items() if not SEMVER.match(v)]
    if len(set(found.values())) > 1:
        out.append("versions differ: " + ", ".join(f"{k}={v}" for k, v in found.items()))
    if tag:
        version = tag[1:] if tag.startswith("v") else tag
        if version != found["apps/api/version.py"]:
            out.append(f"tag {tag} doesn't match version {found['apps/api/version.py']}")
        if not changelog_section(version, root):
            out.append(f"CHANGELOG.md has no '## [{version}]' section")
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", default="")
    parser.add_argument("--notes", default="")
    args = parser.parse_args()
    if args.notes:
        version = args.notes.lstrip("v")
        print(changelog_section(version) or f"Logforge {version}")
        return
    issues = problems(args.tag)
    for issue in issues:
        print(f"error: {issue}", file=sys.stderr)
    if issues:
        sys.exit(1)
    print(f"version {declarations()['apps/api/version.py']}: consistent")


if __name__ == "__main__":
    main()
