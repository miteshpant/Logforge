"""
White-labelling (enterprise plan Phase 7, docs/msp.md#white-labelling).

A provider (or any tenant) sets its branding: a product name, a logo, a colour, the domains its
customers reach the UI on, and the sender of its emails. Customers and business units inherit
their provider's branding unless they set their own.

- The sign-in page asks GET /v1/branding?host=<its host> (public: it is shown before sign-in) and
  gets the branding whose domains include that host, else Logforge's.
- Invitations to a tenant use its branding: the product name, links on its domain, and its sender.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional

DEFAULT = {"product_name": "Logforge", "logo_url": "", "primary_color": "#2563eb", "domains": [],
           "email_from_name": "", "email_from_address": "", "support_url": ""}
_HOST = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_EMAIL = re.compile(r"^[^@\s<>\"]+@[^@\s<>\"]+\.[^@\s<>\"]+$")
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
MAX_LOGO = 200 * 1024


class BrandingError(ValueError):
    pass


@dataclass
class Branding:
    product_name: str = "Logforge"
    logo_url: str = ""
    primary_color: str = "#2563eb"
    domains: List[str] = field(default_factory=list)
    email_from_name: str = ""
    email_from_address: str = ""
    support_url: str = ""

    def public(self) -> Dict[str, Any]:
        return asdict(self)


def validate(data: Dict[str, Any]) -> Branding:
    out = {**DEFAULT, **{k: v for k, v in data.items() if k in DEFAULT}}
    name = str(out["product_name"]).strip()
    if not 1 <= len(name) <= 60 or any(c in name for c in "<>\r\n"):
        raise BrandingError("product_name is 1 to 60 characters, no < > or line breaks")
    logo = str(out["logo_url"] or "")
    if logo and not (logo.startswith("https://") or re.match(r"^data:image/(png|svg\+xml|jpeg|webp);base64,", logo)):
        raise BrandingError("logo_url is an https:// URL or a data:image/...;base64 URI")
    if len(logo) > MAX_LOGO:
        raise BrandingError(f"logo_url is at most {MAX_LOGO // 1024} KB")
    if not _COLOR.match(str(out["primary_color"])):
        raise BrandingError("primary_color is a #rrggbb colour")
    domains = [str(d).strip().lower() for d in out["domains"] or []]
    bad = [d for d in domains if not _HOST.match(d)]
    if bad or len(domains) > 20:
        raise BrandingError(f"domains are up to 20 host names; not {', '.join(bad[:3])}")
    sender = str(out["email_from_address"] or "")
    if sender and not _EMAIL.match(sender):
        raise BrandingError("email_from_address is an e-mail address")
    from_name = str(out["email_from_name"] or "")
    if any(c in from_name for c in "<>\r\n\""):
        raise BrandingError("email_from_name can't contain < > \" or line breaks")
    support = str(out["support_url"] or "")
    if support and not support.startswith("https://"):
        raise BrandingError("support_url is an https:// URL")
    return Branding(name, logo, str(out["primary_color"]), domains, from_name, sender, support)


class BrandingStore:
    def __init__(self, client):
        self.client = client

    def all(self) -> Dict[str, Branding]:
        rows = self.client.query("SELECT tenant_id, argMax(branding, updated_at) FROM tenant_branding_mt "
                                 "GROUP BY tenant_id").result_rows
        return {t: validate(json.loads(b)) for t, b in rows if b}

    def own(self, tenant_id: str) -> Optional[Branding]:
        return self.all().get(tenant_id)

    def save(self, tenant_id: str, branding: Optional[Branding], user_id: str) -> None:
        self.client.insert("tenant_branding_mt", [[tenant_id, json.dumps(branding.public()) if branding else "",
                                                   user_id or ""]], column_names=["tenant_id", "branding", "updated_by"])


def for_tenant(tenant_id: str, brandings: Dict[str, Branding], ancestors: Callable[[str], List[str]]) -> tuple:
    """(branding, the tenant it was set on) for a tenant: its own, else its nearest ancestor's, else Logforge's."""
    for t in [tenant_id] + ancestors(tenant_id):
        if t in brandings:
            return brandings[t], t
    return Branding(), ""


def for_host(host: str, brandings: Dict[str, Branding]) -> tuple:
    host = (host or "").split(":")[0].strip().lower()
    for tenant, b in sorted(brandings.items()):
        if host and host in b.domains:
            return b, tenant
    return Branding(), ""


def sender(b: Branding, default: str) -> str:
    if not b.email_from_address:
        return default
    return f"{b.email_from_name} <{b.email_from_address}>" if b.email_from_name else b.email_from_address


def resolve(tenant_id: str):
    """The tenant's effective branding, from the database and the hierarchy; Logforge's if unavailable."""
    try:
        from dependencies import get_clickhouse_client

        from . import hierarchy

        client = get_clickhouse_client()
        nodes = hierarchy.tree(lambda: hierarchy.HierarchyStore(client).all())
        return for_tenant(tenant_id, BrandingStore(client).all(), lambda t: hierarchy.ancestors(nodes, t))[0]
    except Exception:  # noqa: BLE001 - migration 063 not applied, or no database: the default
        return Branding()
