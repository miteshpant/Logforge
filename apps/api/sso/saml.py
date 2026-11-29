"""
SAML 2.0 sign-in (enterprise plan Phase 6, docs/enterprise.md#saml-20), next to OIDC (sso/oidc.py).

SP-initiated, as most IdPs (Okta, Entra ID, Google, ADFS, Ping, OneLogin) do it:

1. /v1/auth/sso/{provider}/start sends the browser to the IdP's SSO URL with an
   AuthnRequest (HTTP-Redirect binding: deflated, base64) whose ID is kept in a
   signed, short-lived cookie.
2. The IdP posts a SAMLResponse to /v1/auth/sso/saml/acs. It is accepted only if:
   - it parses without a DOCTYPE (no entities, no external references);
   - its status is Success;
   - its signature, over the Response or the Assertion, verifies with the IdP's
     certificate (the one configured for the provider, never one the document
     carries). Everything below is read from the element the signature covers,
     so an unsigned assertion slipped in next to a signed one (signature
     wrapping) is never looked at;
   - there is exactly one assertion; its Issuer is the IdP's entity id;
   - a bearer SubjectConfirmation names our ACS URL as Recipient, answers our
     request (InResponseTo) and has not expired;
   - its Conditions hold now (3 minutes of clock skew) and its audience is our
     SP entity id;
   - its ID was not seen before (replay).
3. The e-mail (an e-mail attribute, or an e-mailAddress NameID), the name and the
   groups (the provider's groups attribute) become the same claims an OIDC sign-in
   gives, and sso/service.complete_sign_in decides the account and role.
"""

from __future__ import annotations

import base64
import os
import secrets
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode

from .oidc import OIDCError

NS = {"samlp": "urn:oasis:names:tc:SAML:2.0:protocol", "saml": "urn:oasis:names:tc:SAML:2.0:assertion",
      "ds": "http://www.w3.org/2000/09/xmldsig#"}
SUCCESS = "urn:oasis:names:tc:SAML:2.0:status:Success"
BEARER = "urn:oasis:names:tc:SAML:2.0:cm:bearer"
EMAIL_FORMAT = "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress"
EMAIL_ATTRIBUTES = ("email", "mail", "emailaddress", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
                    "urn:oid:0.9.2342.19200300.100.1.3")
NAME_ATTRIBUTES = ("name", "displayname", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name",
                   "http://schemas.microsoft.com/identity/claims/displayname", "urn:oid:2.16.840.1.113730.3.1.241")
SKEW = timedelta(minutes=3)
MAX_RESPONSE_BYTES = 512 * 1024


class SAMLError(OIDCError):
    """The response is refused; the message says why (shown to the person signing in, without secrets)."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    text = value.strip().replace("Z", "+00:00")
    if "." in text:  # fractional seconds of any length
        head, _, tail = text.partition(".")
        digits = "".join(c for c in tail if c.isdigit())
        text = head + "." + (digits[:6] or "0") + tail[len(digits):]
    try:
        t = datetime.fromisoformat(text)
    except ValueError:
        raise SAMLError(f"unreadable time {value!r}") from None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# -- the request -----------------------------------------------------------------------------------

def authn_request(sso_url: str, sp_entity_id: str, acs_url: str, relay_state: str = "",
                  now: Optional[datetime] = None) -> tuple:
    """(redirect URL, request id) for the HTTP-Redirect binding."""
    request_id = "_" + secrets.token_hex(20)
    xml = (f'<samlp:AuthnRequest xmlns:samlp="{NS["samlp"]}" xmlns:saml="{NS["saml"]}" ID="{request_id}" '
           f'Version="2.0" IssueInstant="{_iso(now or _now())}" Destination="{_escape(sso_url)}" '
           f'AssertionConsumerServiceURL="{_escape(acs_url)}" '
           f'ProtocolBinding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST">'
           f'<saml:Issuer>{_escape(sp_entity_id)}</saml:Issuer>'
           f'<samlp:NameIDPolicy Format="{EMAIL_FORMAT}" AllowCreate="true"/></samlp:AuthnRequest>')
    deflated = zlib.compress(xml.encode())[2:-4]  # raw DEFLATE
    query = {"SAMLRequest": base64.b64encode(deflated).decode()}
    if relay_state:
        query["RelayState"] = relay_state
    return f"{sso_url}{'&' if '?' in sso_url else '?'}{urlencode(query)}", request_id


def _escape(value: str) -> str:
    return (value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def metadata(sp_entity_id: str, acs_url: str) -> str:
    """This SP's metadata, for the IdP's configuration."""
    return (f'<?xml version="1.0"?><md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" '
            f'entityID="{_escape(sp_entity_id)}"><md:SPSSODescriptor AuthnRequestsSigned="false" '
            f'WantAssertionsSigned="true" protocolSupportEnumeration="{NS["samlp"]}">'
            f'<md:NameIDFormat>{EMAIL_FORMAT}</md:NameIDFormat>'
            f'<md:AssertionConsumerService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" '
            f'Location="{_escape(acs_url)}" index="0" isDefault="true"/></md:SPSSODescriptor></md:EntityDescriptor>')


# -- replay ------------------------------------------------------------------------------------------

class SeenAssertions:
    """Assertion ids already used, until they would have expired anyway (per process; with several API
    replicas, Redis via LOGFORGE_SAML_REPLAY=redis)."""

    def __init__(self):
        self._seen: Dict[str, float] = {}
        self._lock = threading.Lock()

    def first_use(self, assertion_id: str, until: datetime) -> bool:
        now = time.time()
        with self._lock:
            self._seen = {k: v for k, v in self._seen.items() if v > now}
            if assertion_id in self._seen:
                return False
            self._seen[assertion_id] = until.timestamp()
            return True


_SEEN = SeenAssertions()


def first_use(assertion_id: str, until: datetime) -> bool:
    if os.getenv("LOGFORGE_SAML_REPLAY", "").lower() != "redis":
        return _SEEN.first_use(assertion_id, until)
    import redis  # shared by every API replica; refusing when Redis is down is the safe failure

    client = redis.Redis(host=os.getenv("REDIS_HOST", "localhost"), port=int(os.getenv("REDIS_PORT", "6379")),
                         password=os.getenv("REDIS_PASSWORD") or None, socket_timeout=2, socket_connect_timeout=2)
    ttl = max(1, int(until.timestamp() - time.time()) + int(SKEW.total_seconds()))
    try:
        return bool(client.set(f"saml:assertion:{assertion_id}", "1", nx=True, ex=ttl))
    except redis.RedisError as e:
        raise SAMLError(f"the sign-in can't be checked for replay right now ({type(e).__name__})") from None


# -- the response ---------------------------------------------------------------------------------

def _parse(data: bytes):
    from lxml import etree

    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise SAMLError("the response declares a DOCTYPE or entities: refused")
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False,
                             remove_comments=False)
    try:
        return etree.fromstring(data, parser=parser)
    except etree.XMLSyntaxError as e:
        raise SAMLError(f"the response is not XML ({e})") from None


def _verified(data: bytes, certificate: str):
    """The element the IdP's signature covers (Response or Assertion), verified with the configured certificate."""
    from signxml import InvalidInput, InvalidSignature, XMLVerifier
    from signxml.exceptions import InvalidCertificate, InvalidDigest

    if not certificate.strip():
        raise SAMLError("this SAML sign-in has no IdP certificate configured")
    try:
        result = XMLVerifier().verify(data, x509_cert=certificate, ignore_ambiguous_key_info=True)
    except (InvalidSignature, InvalidDigest, InvalidCertificate, InvalidInput) as e:
        raise SAMLError(f"the response's signature does not verify with the IdP's certificate ({e})") from None
    results = result if isinstance(result, list) else [result]
    if len(results) != 1:
        raise SAMLError("expected exactly one signature")
    return results[0].signed_xml


def _text(node, path: str) -> str:
    found = node.find(path, NS)
    return (found.text or "").strip() if found is not None else ""


def validate_response(saml_response: str, *, certificate: str, idp_entity_id: str, sp_entity_id: str,
                      acs_url: str, request_id: str, groups_attribute: str = "groups",
                      now: Optional[datetime] = None, first_use: Callable[[str, datetime], bool] = first_use
                      ) -> Dict[str, Any]:
    """The sign-in's claims ({email, email_verified, name, <groups_attribute>, saml_name_id}) or SAMLError."""
    now = now or _now()
    try:
        data = base64.b64decode(saml_response or "", validate=True)
    except ValueError:
        raise SAMLError("the SAMLResponse is not base64") from None
    if not data or len(data) > MAX_RESPONSE_BYTES:
        raise SAMLError("the SAMLResponse is empty or too large")
    root = _parse(data)
    if root.tag != f"{{{NS['samlp']}}}Response":
        raise SAMLError("not a SAML Response")
    status = root.find("samlp:Status/samlp:StatusCode", NS)
    if status is None or status.get("Value") != SUCCESS:
        raise SAMLError(f"the IdP refused the sign-in ({status.get('Value') if status is not None else 'no status'})")
    signed = _verified(data, certificate)
    if signed.tag == f"{{{NS['saml']}}}Assertion":
        assertions = [signed]
    elif signed.tag == f"{{{NS['samlp']}}}Response":
        assertions = signed.findall("saml:Assertion", NS)
        if signed.get("InResponseTo") and signed.get("InResponseTo") != request_id:
            raise SAMLError("the response answers another sign-in")
    else:
        raise SAMLError("the signature covers neither the Response nor the Assertion")
    if len(assertions) != 1 or len(root.findall(".//saml:Assertion", NS)) != 1:
        raise SAMLError("expected exactly one assertion")
    assertion = assertions[0]
    if _text(assertion, "saml:Issuer") != idp_entity_id:
        raise SAMLError("the assertion was issued by another IdP")
    confirmed = False
    for confirmation in assertion.findall("saml:Subject/saml:SubjectConfirmation", NS):
        if confirmation.get("Method") != BEARER:
            continue
        data_el = confirmation.find("saml:SubjectConfirmationData", NS)
        if data_el is None:
            continue
        expires = _time(data_el.get("NotOnOrAfter"))
        if (data_el.get("Recipient") == acs_url and data_el.get("InResponseTo") == request_id
                and expires is not None and now < expires + SKEW):
            confirmed = True
    if not confirmed:
        raise SAMLError("the assertion is not for this sign-in (recipient, request or expiry)")
    conditions = assertion.find("saml:Conditions", NS)
    if conditions is None:
        raise SAMLError("the assertion has no conditions")
    not_before, not_after = _time(conditions.get("NotBefore")), _time(conditions.get("NotOnOrAfter"))
    if (not_before and now + SKEW < not_before) or not not_after or now - SKEW >= not_after:
        raise SAMLError("the assertion is not valid now")
    audiences = [a.text.strip() for a in conditions.findall("saml:AudienceRestriction/saml:Audience", NS) if a.text]
    if sp_entity_id not in audiences:
        raise SAMLError("the assertion is meant for another service")
    assertion_id = assertion.get("ID") or ""
    if not assertion_id or not first_use(assertion_id, not_after):
        raise SAMLError("this assertion was already used")
    attributes: Dict[str, List[str]] = {}
    for attribute in assertion.findall("saml:AttributeStatement/saml:Attribute", NS):
        name = (attribute.get("Name") or "").strip()
        values = [(v.text or "").strip() for v in attribute.findall("saml:AttributeValue", NS) if (v.text or "").strip()]
        attributes.setdefault(name.lower(), []).extend(values)
        attributes.setdefault(name, attributes[name.lower()])
    name_id = assertion.find("saml:Subject/saml:NameID", NS)
    email = next((attributes[a][0] for a in EMAIL_ATTRIBUTES if attributes.get(a)), "")
    if not email and name_id is not None and name_id.get("Format") == EMAIL_FORMAT:
        email = (name_id.text or "").strip()
    name = next((attributes[a][0] for a in NAME_ATTRIBUTES if attributes.get(a)), "")
    groups = attributes.get(groups_attribute) or attributes.get(groups_attribute.lower()) or []
    return {"email": email.lower(), "email_verified": bool(email), "name": name, groups_attribute: groups,
            "saml_name_id": (name_id.text or "").strip() if name_id is not None else ""}
