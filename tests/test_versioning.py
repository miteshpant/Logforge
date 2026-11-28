"""One version everywhere, matching the release tag (docs/releases.md)."""

import importlib.util
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("check_version", ROOT / "scripts" / "check_version.py")
check_version = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_version)


def test_the_repository_is_consistent():
    assert check_version.problems() == []


def test_the_current_version_has_a_changelog_section():
    version = check_version.declarations()["apps/api/version.py"]
    assert check_version.changelog_section(version)


def test_a_mismatch_and_a_wrong_tag_are_reported(tmp_path):
    for rel in ["apps/api/version.py", "apps/ui/package.json", "apps/admin-ui/package.json",
                "deploy/helm/logforge/Chart.yaml", "CHANGELOG.md"]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, tmp_path / rel)
    ui = tmp_path / "apps/ui/package.json"
    ui.write_text(ui.read_text().replace('"version": "0.2.0"', '"version": "0.3.0"', 1))
    issues = check_version.problems("v9.9.9", tmp_path)
    assert any("versions differ" in i for i in issues)
    assert any("tag v9.9.9 doesn't match" in i for i in issues)
    assert any("no '## [9.9.9]' section" in i for i in issues)


def test_health_reports_the_version():
    from version import __version__
    from models import HealthResponse

    assert HealthResponse(status="healthy", timestamp="2026-11-28T00:00:00Z", services={},
                          version=__version__).version == __version__
