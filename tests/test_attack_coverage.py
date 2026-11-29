"""
ATT&CK coverage per source (scripts/attack_coverage.py, docs/detection-coverage.md): the data component
mapping names only components ATT&CK has and packs that exist, and the published table is the
script's current output.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "apps" / "api")]

import attack_coverage as ac  # noqa: E402


def test_the_mapping_names_real_components_and_packs():
    attack, components = ac.load()
    known = {c for t in attack.values() for c in t["data_components"]}
    for pack, comps in components.items():
        assert (ROOT / "packages" / "packs" / pack / "pack.yml").exists(), pack
        assert set(comps) <= known, (pack, set(comps) - known)


def test_the_published_table_is_the_scripts_output():
    table = ac.markdown(ac.coverage())
    assert table in (ROOT / "docs" / "detection-coverage.md").read_text(), \
        "re-run: python scripts/attack_coverage.py and update docs/detection-coverage.md"


def test_windows_meets_the_target():
    rows = {r["pack"]: r for r in ac.coverage()}
    assert rows["windows"]["share"] >= ac.TARGET
