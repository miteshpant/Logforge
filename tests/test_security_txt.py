"""RFC 9116 security.txt, from the API and both UIs (SECURITY.md)."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

import security_txt

ROOT = Path(__file__).resolve().parents[1]


def fields(text):
    return dict(line.split(": ", 1) for line in text.strip().splitlines())


def test_the_api_serves_it():
    app = FastAPI()
    app.include_router(security_txt.router)
    r = TestClient(app).get("/.well-known/security.txt")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    f = fields(r.text)
    assert f["Contact"].endswith("/security/advisories/new") and f["Policy"].endswith("SECURITY.md")
    expires = datetime.fromisoformat(f["Expires"].replace("Z", "+00:00"))
    assert expires > datetime.now(timezone.utc) + timedelta(days=300)


def test_the_api_path_needs_no_authentication():
    from authn_authz_middleware import UnifiedAuthMiddleware

    m = UnifiedAuthMiddleware(app=FastAPI())
    assert m._is_public_endpoint("/.well-known/security.txt")
    assert not m._is_public_endpoint("/.well-known/other")


def test_the_ui_copies_match_and_are_not_about_to_expire():
    """The static copies have a fixed Expires: renew them (a year ahead) when
    this fails, a month before they expire."""
    api = fields(security_txt.text())
    for app in ("ui", "admin-ui"):
        f = fields((ROOT / "apps" / app / "public" / ".well-known" / "security.txt").read_text())
        assert {k: v for k, v in f.items() if k != "Expires"} == {k: v for k, v in api.items() if k != "Expires"}
        expires = datetime.fromisoformat(f["Expires"].replace("Z", "+00:00"))
        assert expires > datetime.now(timezone.utc) + timedelta(days=30), f"renew apps/{app}/public/.well-known/security.txt"
