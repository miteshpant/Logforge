"""
SAML 2.0 sign-in (enterprise plan Phase 6, apps/api/sso/saml.py and routers/sso_api.py), with a test IdP
(tests/saml_idp.py) that signs responses with a key made here: the checks that keep a forged, altered,
replayed or misdirected assertion out, and the route flow from /start to a session.
"""

import base64
import os
import sys
import zlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))
sys.path.insert(0, os.path.dirname(__file__))

import saml_idp as I  # noqa: E402
from lxml import etree  # noqa: E402

from sso import saml  # noqa: E402
from sso.oidc import Provider  # noqa: E402

SP = "https://api.acme.test/v1/auth/sso/saml/s1/metadata"
ACS = "https://api.acme.test/v1/auth/sso/saml/s1/acs"


def check(resp, request_id="_req1", certificate=I.CERT, seen=None, **kwargs):
    seen = seen if seen is not None else set()

    def first(aid, until):
        if aid in seen:
            return False
        seen.add(aid)
        return True

    return saml.validate_response(resp, certificate=certificate, idp_entity_id=I.IDP, sp_entity_id=SP, acs_url=ACS,
                                  request_id=request_id, first_use=first, **kwargs)


def make(**kwargs):
    return I.response(sp=SP, acs=ACS, request_id=kwargs.pop("request_id", "_req1"), **kwargs)


@pytest.mark.parametrize("sign_what", ["assertion", "response"])
def test_a_signed_response_gives_the_claims(sign_what):
    claims = check(make(sign_what=sign_what, groups=("secops", "admins")))
    assert claims == {"email": "dana@acme.test", "email_verified": True, "name": "Dana",
                      "groups": ["secops", "admins"], "saml_name_id": "u-123"}


def test_email_from_an_email_name_id():
    assert check(make(name_id_email=True, email="Lee@Acme.test"))["email"] == "lee@acme.test"


def test_unsigned_is_refused():
    with pytest.raises(saml.SAMLError, match="signature"):
        check(make(sign_what="none"))


def test_another_key_is_refused_even_with_its_own_certificate_inside():
    key, cert = I.keypair("Attacker")
    with pytest.raises(saml.SAMLError, match="signature"):
        check(make(key=key, cert=cert))


def test_an_altered_assertion_is_refused():
    raw = base64.b64decode(make()).replace(b"dana@acme.test", b"boss@acme.test")
    with pytest.raises(saml.SAMLError, match="signature"):
        check(base64.b64encode(raw).decode())


def test_signature_wrapping_is_refused():
    """A signed assertion for someone harmless, plus an unsigned one for the target: never read the unsigned one."""
    evil = etree.fromstring(I.assertion_xml(sp=SP, acs=ACS, request_id="_req1", email="boss@acme.test").encode())
    with pytest.raises(saml.SAMLError, match="exactly one assertion"):
        check(make(email="intern@acme.test", extra_assertion=evil))


def test_doctype_is_refused():
    raw = b'<!DOCTYPE x [<!ENTITY e "boom">]>' + base64.b64decode(make())
    with pytest.raises(saml.SAMLError, match="DOCTYPE"):
        check(base64.b64encode(raw).decode())


@pytest.mark.parametrize("kwargs,match", [
    ({"issuer": "https://other-idp.test"}, "another IdP"),
    ({"audience": "https://someone-else.test/sp"}, "another service"),
    ({"recipient": "https://someone-else.test/acs"}, "not for this sign-in"),
    ({"request_id": "_other"}, "not for this sign-in"),
    ({"now": datetime.now(timezone.utc) - timedelta(hours=1)}, "not for this sign-in"),
])
def test_misdirected_or_expired_is_refused(kwargs, match):
    request_id = kwargs.pop("request_id", "_req1")
    resp = I.response(sp=SP, acs=ACS, request_id=request_id, **kwargs)
    with pytest.raises(saml.SAMLError, match=match):
        check(resp)


def test_clock_skew_is_tolerated_but_not_more():
    resp = make(lifetime=60)
    check(resp, now=datetime.now(timezone.utc) + timedelta(minutes=3))
    with pytest.raises(saml.SAMLError):
        check(make(lifetime=60), now=datetime.now(timezone.utc) + timedelta(minutes=5))


def test_idp_refusal_is_reported():
    with pytest.raises(saml.SAMLError, match="Responder"):
        check(make(status="Responder"))


def test_replay_is_refused():
    seen = set()
    resp = make()
    check(resp, seen=seen)
    with pytest.raises(saml.SAMLError, match="already used"):
        check(resp, seen=seen)


def test_in_process_replay_store():
    store = saml.SeenAssertions()
    until = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert store.first_use("_a", until) and not store.first_use("_a", until)
    assert store.first_use("_old", datetime.now(timezone.utc) - timedelta(seconds=1))
    assert store.first_use("_old", until)  # expired entries are forgotten


def test_authn_request_and_metadata():
    url, request_id = saml.authn_request("https://idp.acme.test/sso?tenant=1", SP, ACS, relay_state="x")
    query = parse_qs(urlparse(url).query)
    assert query["tenant"] == ["1"] and query["RelayState"] == ["x"]
    xml = zlib.decompress(base64.b64decode(query["SAMLRequest"][0]), -15)
    root = etree.fromstring(xml)
    assert root.get("ID") == request_id and root.get("AssertionConsumerServiceURL") == ACS
    assert root.find("{urn:oasis:names:tc:SAML:2.0:assertion}Issuer").text == SP
    meta = etree.fromstring(saml.metadata(SP, ACS).encode())
    assert meta.get("entityID") == SP and ACS.encode() in etree.tostring(meta)


# -- routes ------------------------------------------------------------------------------------------

PROVIDER = Provider(id="s1", tenant_id="acme", name="Acme SAML", issuer=I.IDP, client_id="", protocol="saml",
                    saml_sso_url="https://idp.acme.test/sso", saml_certificate=I.CERT,
                    role_mapping={"secops": "security_analyst"}, allowed_domains=["acme.test"])


@pytest.fixture
def app(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from test_sso_api import Roles, Store, Users

    import routers.sso_api as module

    state = SimpleNamespace(store=Store(), users=Users(), roles=Roles())
    state.store.providers = {"s1": PROVIDER}

    async def session(user, tenant, role, request):
        return {"access_token": f"at-{user.id}-{tenant}-{role}", "expires_at": "2026-12-01T00:00:00"}

    monkeypatch.setattr(module, "_store", lambda: state.store)
    monkeypatch.setattr(module, "_users", lambda: state.users)
    monkeypatch.setattr(module, "_roles", lambda: state.roles)
    monkeypatch.setattr(module, "_session", session)
    monkeypatch.setenv("LOGFORGE_PUBLIC_URL", "https://ui.acme.test")
    monkeypatch.setenv("LOGFORGE_API_PUBLIC_URL", "https://api.acme.test")
    monkeypatch.delenv("LOGFORGE_SAML_REPLAY", raising=False)
    api = FastAPI()
    api.include_router(module.login_router)
    api.include_router(module.router)
    client = TestClient(api, base_url="https://api.acme.test", follow_redirects=False)
    client.state = state
    return client


def start(client):
    r = client.get("/v1/auth/sso/s1/start?next=/security/cases")
    assert r.status_code == 303
    target = urlparse(r.headers["location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == "https://idp.acme.test/sso"
    request = etree.fromstring(zlib.decompress(base64.b64decode(parse_qs(target.query)["SAMLRequest"][0]), -15))
    cookie = r.headers["set-cookie"]
    assert "lf_saml=" in cookie and "SameSite=none" in cookie and "Secure" in cookie and "HttpOnly" in cookie
    return request.get("ID")


def test_route_flow_signs_in_with_the_mapped_role(app):
    request_id = start(app)
    r = app.post("/v1/auth/sso/saml/s1/acs", data={"SAMLResponse": make(request_id=request_id)})
    assert r.status_code == 303, r.text
    location = r.headers["location"]
    assert location.startswith("https://ui.acme.test/login/sso#")
    fragment = parse_qs(urlparse(location).fragment)
    assert fragment["access_token"] == ["at-new-user-acme-security_analyst"] and fragment["next"] == ["/security/cases"]
    assert app.state.roles.assigned == [("new-user", "acme", "security_analyst", "sso:s1")]


def test_route_refuses_a_response_without_this_browsers_request(app):
    start(app)
    r = app.post("/v1/auth/sso/saml/s1/acs", data={"SAMLResponse": make(request_id="_someone_elses")})
    assert r.status_code == 303 and "sso_error" in r.headers["location"]
    app.cookies.clear()
    r = app.post("/v1/auth/sso/saml/s1/acs", data={"SAMLResponse": make()})
    assert "sso_error" in r.headers["location"] and not app.state.roles.assigned


def test_route_refuses_another_domain(app):
    request_id = start(app)
    r = app.post("/v1/auth/sso/saml/s1/acs", data={"SAMLResponse": make(request_id=request_id, email="x@evil.test")})
    assert "sso_error" in r.headers["location"] and "evil.test" in r.headers["location"]


def test_metadata_route(app):
    r = app.get("/v1/auth/sso/saml/s1/metadata")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/samlmetadata+xml")
    assert f'entityID="{SP}"'.encode() in r.content and ACS.encode() in r.content
    assert app.get("/v1/auth/sso/saml/nope/metadata").status_code == 404


def test_settings_validate_saml_fields(app, monkeypatch):
    import routers.sso_api as module

    monkeypatch.setattr(module, "MiddlewareTenant", None, raising=False)
    body = {"name": "Okta", "protocol": "saml", "issuer": "http://www.okta.com/exk1", "allowed_domains": ["acme.test"],
            "saml_sso_url": "https://acme.okta.com/app/sso/saml", "saml_certificate": I.CERT,
            "role_mapping": {"secops": "security_analyst"}}
    ok = module.ProviderBody(**body)
    assert ok.protocol == "saml" and not ok.client_id
    for bad in ({"saml_certificate": "not a cert"}, {"saml_certificate": "-----BEGIN CERTIFICATE-----\nAAAA\n"
                                                                           "-----END CERTIFICATE-----"},
                {"saml_sso_url": "http://acme/sso"}):
        with pytest.raises(ValueError):
            module.ProviderBody(**{**body, **bad})
    with pytest.raises(ValueError, match="client_id"):
        module.ProviderBody(name="x", issuer="https://idp", allowed_domains=["a.test"])


def test_oidc_callback_does_not_accept_a_saml_provider(app):
    from sso import oidc

    app.state.store.providers["s1"] = replace(PROVIDER)
    app.cookies.set("lf_oidc", oidc.seal_state({"p": "s1", "s": "st", "n": "n", "v": "v"}), path="/v1/auth/sso")
    r = app.get("/v1/auth/sso/callback?code=c&state=st")
    assert "sso_error" in r.headers["location"]
