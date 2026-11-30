"""
Air-gapped mode (enterprise plan Phase 6, docs/airgap.md): LOGFORGE_OFFLINE=1.

The deployment has no internet. Nothing that would reach out does:

- threat intelligence feeds that download from the internet are skipped, not failed and retried
  forever; intelligence arrives in the offline bundle instead (scripts/airgap_bundle.py import-intel),
  and community sharing between tenants of this deployment still works;
- AI providers marked external are refused; a local model (Ollama, or an OpenAI-compatible server on
  the internal network) works;
- outbound calls to hosts that aren't internal are refused by allowed_url(): private, loopback and
  link-local addresses, single-label names and LOGFORGE_OFFLINE_ALLOW_HOSTS pass.
"""

from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlparse

LOCAL_FEED_KINDS = {"community"}


def enabled() -> bool:
    return os.getenv("LOGFORGE_OFFLINE", "").lower() in ("1", "true", "on", "yes")


def _allowed_hosts() -> set:
    return {h.strip().lower() for h in os.getenv("LOGFORGE_OFFLINE_ALLOW_HOSTS", "").split(",") if h.strip()}


def internal_host(host: str) -> bool:
    host = (host or "").strip("[]").lower()
    if not host:
        return False
    if host in _allowed_hosts() or "." not in host or host.endswith((".local", ".internal", ".lan", ".svc",
                                                                       ".cluster.local")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def allowed_url(url: str) -> bool:
    """Whether an outbound call to url may go out (always, unless offline)."""
    return not enabled() or internal_host(urlparse(url).hostname or "")


def feed_allowed(feed) -> bool:
    if not enabled():
        return True
    if getattr(feed, "kind", "") in LOCAL_FEED_KINDS:
        return True
    url = getattr(feed, "url", "") or ""
    return bool(url) and allowed_url(url)
