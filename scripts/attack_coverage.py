"""
ATT&CK coverage per source pack (enterprise plan 3.1, docs/detection-coverage.md).

For each pack: the techniques its logs can show (ATT&CK lists one of the pack's data components as
detecting them: apps/api/config/schema/attack_data_components.yml, apps/api/config/attack_detections.json),
and how many of those its rules are tagged with (sub-techniques count for their parent).

    python scripts/attack_coverage.py [--markdown docs/detection-coverage.md] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "apps" / "api"))
TARGET = 0.70
_TAG = re.compile(r"^attack\.(t\d{4})(?:\.\d{3})?$", re.IGNORECASE)


def load() -> tuple[Dict[str, Any], Dict[str, List[str]]]:
    import yaml

    attack = json.loads((REPO / "apps/api/config/attack_detections.json").read_text())["techniques"]
    components = yaml.safe_load((REPO / "apps/api/config/schema/attack_data_components.yml").read_text())
    return attack, components


def rule_techniques(pack_root: Path) -> set:
    import source_packs

    pack = source_packs.load_pack(pack_root)
    out = set()
    for rule in pack.rules:
        for tag in rule.get("tags") or []:
            m = _TAG.match(str(tag))
            if m:
                out.add(m.group(1).upper())
    return out


def coverage() -> List[Dict[str, Any]]:
    attack, components = load()
    rows = []
    for pack, comps in sorted(components.items()):
        comps = set(comps)
        detectable = {t for t, info in attack.items() if comps & set(info["data_components"])}
        tagged = rule_techniques(REPO / "packages" / "packs" / pack)
        covered = detectable & tagged
        rows.append({"pack": pack, "components": len(comps), "detectable": len(detectable), "covered": len(covered),
                     "share": round(len(covered) / len(detectable), 3) if detectable else 0.0,
                     "outside": sorted(tagged - detectable),  # tagged, but not something these logs show
                     "missing": sorted(detectable - tagged)})
    return rows


def markdown(rows: List[Dict[str, Any]]) -> str:
    attack, _ = load()
    lines = ["| Pack | Data components | Techniques its logs can show | Covered by its rules | Share | Target 70% |",
             "|---|---:|---:|---:|---:|---|"]
    for r in sorted(rows, key=lambda r: -r["share"]):
        lines.append(f"| {r['pack']} | {r['components']} | {r['detectable']} | {r['covered']} | "
                     f"{r['share'] * 100:.0f}% | {'met' if r['share'] >= TARGET else 'not met'} |")
    met = sum(1 for r in rows if r["share"] >= TARGET)
    lines += ["", f"{met} of {len(rows)} packs meet the target."]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--json")
    args = parser.parse_args()
    rows = coverage()
    print(markdown(rows))
    if args.json:
        Path(args.json).write_text(json.dumps(rows, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
