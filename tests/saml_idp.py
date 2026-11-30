"""A test SAML IdP: a key and certificate made here, and signed responses built the way real IdPs build them."""

from __future__ import annotations

import base64
import secrets
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from lxml import etree

IDP = "https://idp.acme.test/saml"


def keypair(name="Test IdP"):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=365)).sign(key, hashes.SHA256()))
    return (key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode(),
            cert.public_bytes(serialization.Encoding.PEM).decode())


KEY, CERT = keypair()


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def assertion_xml(*, sp, acs, request_id, email="dana@acme.test", groups=("secops",), issuer=IDP,
                  now=None, lifetime=300, assertion_id=None, recipient=None, audience=None, name_id_email=False):
    now = now or datetime.now(timezone.utc)
    aid = assertion_id or "_a" + secrets.token_hex(16)
    later = now + timedelta(seconds=lifetime)
    attrs = "".join(f"<saml:AttributeValue>{g}</saml:AttributeValue>" for g in groups)
    email_attr = "" if name_id_email else (
        f'<saml:Attribute Name="email"><saml:AttributeValue>{email}</saml:AttributeValue></saml:Attribute>')
    fmt = "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress" if name_id_email else \
        "urn:oasis:names:tc:SAML:2.0:nameid-format:persistent"
    return (f'<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="{aid}" Version="2.0" '
            f'IssueInstant="{iso(now)}"><saml:Issuer>{issuer}</saml:Issuer>'
            f'<saml:Subject><saml:NameID Format="{fmt}">{email if name_id_email else "u-123"}</saml:NameID>'
            f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
            f'<saml:SubjectConfirmationData InResponseTo="{request_id}" Recipient="{recipient or acs}" '
            f'NotOnOrAfter="{iso(later)}"/></saml:SubjectConfirmation></saml:Subject>'
            f'<saml:Conditions NotBefore="{iso(now - timedelta(seconds=5))}" NotOnOrAfter="{iso(later)}">'
            f'<saml:AudienceRestriction><saml:Audience>{audience or sp}</saml:Audience></saml:AudienceRestriction>'
            f'</saml:Conditions><saml:AuthnStatement AuthnInstant="{iso(now)}"/>'
            f'<saml:AttributeStatement>{email_attr}<saml:Attribute Name="displayName"><saml:AttributeValue>Dana'
            f'</saml:AttributeValue></saml:Attribute><saml:Attribute Name="groups">{attrs}</saml:Attribute>'
            f'</saml:AttributeStatement></saml:Assertion>')


def sign(element, key=KEY, cert=CERT):
    from signxml import XMLSigner, methods

    signer = XMLSigner(method=methods.enveloped, signature_algorithm="rsa-sha256", digest_algorithm="sha256",
                       c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#")
    return signer.sign(element, key=key, cert=cert, reference_uri="#" + element.get("ID"))


def response(*, sp, acs, request_id, sign_what="assertion", key=KEY, cert=CERT, status="Success",
             extra_assertion=None, **kwargs) -> str:
    """A base64 SAMLResponse, signed over the assertion (Entra ID, Google) or the whole response (Okta, ADFS)."""
    now = datetime.now(timezone.utc)
    assertion = etree.fromstring(assertion_xml(sp=sp, acs=acs, request_id=request_id, **kwargs).encode())
    if sign_what == "assertion":
        assertion = sign(assertion, key, cert)
    rid = "_r" + secrets.token_hex(16)
    root = etree.fromstring(
        (f'<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
         f'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="{rid}" Version="2.0" IssueInstant="{iso(now)}" '
         f'Destination="{acs}" InResponseTo="{request_id}"><saml:Issuer>{IDP}</saml:Issuer>'
         f'<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:{status}"/></samlp:Status>'
         f'</samlp:Response>').encode())
    root.append(assertion)
    if extra_assertion is not None:
        root.append(extra_assertion)
    if sign_what == "response":
        root = sign(root, key, cert)
    return base64.b64encode(etree.tostring(root)).decode()
