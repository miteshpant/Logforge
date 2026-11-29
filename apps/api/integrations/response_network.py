"""
Network response actions (enterprise plan Phase 4, docs/response.md#network).

| Provider | Operation | Undo |
|---|---|---|
| Palo Alto Networks PAN-OS | block_ip: tag the address into a Dynamic Address Group your block rule uses | unblock_ip |
| Fortinet FortiGate | block_ip: ban the address (optionally for params.seconds) | unblock_ip |
| Zscaler Internet Access | block_url: add a URL or domain to the advanced blocklist, then activate | unblock_url |
| Cloudflare | block_ip: an IP access rule (block) on the zone or account | unblock_ip (deletes that rule) |

Targets are checked before any call: a block_ip target must be an IP address
(or a network for Cloudflare), a block_url target a host name or URL. Nothing
else reaches the device's API (on PAN-OS the address goes into XML).
"""

from __future__ import annotations

import ipaddress
import re
import time
from typing import Any, Dict
from urllib.parse import urlsplit
from xml.etree import ElementTree

from .response import OpResult, Operation, Provider, ResponseError, call, register

_HOST = re.compile(r"^(?=.{1,253}$)([a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$", re.I)


def ip_target(target: str, networks: bool = False) -> str:
    try:
        if networks and "/" in target:
            return str(ipaddress.ip_network(target.strip(), strict=False))
        return str(ipaddress.ip_address(target.strip()))
    except ValueError:
        raise ResponseError(f"{target!r} is not an IP address") from None


def url_target(target: str) -> str:
    text = target.strip()
    host = urlsplit(text).hostname if "://" in text else text.split("/")[0]
    if not host or not _HOST.match(host):
        raise ResponseError(f"{target!r} is not a domain or URL")
    return text.split("://", 1)[-1]  # Zscaler lists URLs without the scheme


# -- PAN-OS (XML API key; a Dynamic Address Group matching the tag, used by a deny rule) -------------

def _panos_tag(config) -> str:
    tag = str(config.get("block_tag") or "logforge-block")
    if not re.match(r"^[A-Za-z0-9_.-]{1,127}$", tag):
        raise ResponseError("block_tag: letters, digits, _ . - only")
    return tag


async def _panos(http, config, secrets, params: Dict[str, str]) -> ElementTree.Element:
    base = str(config["firewall_url"]).rstrip("/")
    response = await call(http, "POST", f"{base}/api/", data={**params, "key": secrets["api_key"]})
    root = ElementTree.fromstring(response.text)
    if root.get("status") != "success":
        message = " ".join(t.strip() for t in root.itertext() if t.strip())[:300]
        raise ResponseError(f"PAN-OS: {message or 'error'}")
    return root


def _panos_uid(verb: str):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            ip, tag = ip_target(target), _panos_tag(config)
            shown = await _panos(http, config, secrets, {
                "type": "op", "cmd": f"<show><object><registered-ip><ip>{ip}</ip></registered-ip></object></show>"})
            tags = [m.text for m in shown.iter("member") if m.text]
            if dry_run:
                return OpResult(True, {"ip": ip, "tags_now": tags, "would": f"{verb} {tag}"})
            timeout = int(params.get("seconds") or 0)
            entry = f'<entry ip="{ip}" persistent="1"><tag><member{f" timeout={chr(34)}{timeout}{chr(34)}" if timeout and verb == "register" else ""}>{tag}</member></tag></entry>'
            await _panos(http, config, secrets, {"type": "user-id", "cmd": (
                f"<uid-message><version>2.0</version><type>update</type><payload><{verb}>{entry}</{verb}>"
                "</payload></uid-message>")})
            return OpResult(True, {"ip": ip, "tag": tag}, undo_state={"tag": tag})
        except ResponseError as e:
            return OpResult(False, error=str(e))
        except ElementTree.ParseError:
            return OpResult(False, error="PAN-OS returned something that is not XML")
    return run


register(Provider("panos", "Palo Alto Networks PAN-OS", ("firewall_url",), ("api_key",), {o.name: o for o in [
    Operation("block_ip", "ip", "Block an address (Dynamic Address Group tag)", _panos_uid("register"),
              undo="unblock_ip", note="Tags the address with block_tag (default logforge-block); your deny rule "
                                      "uses a Dynamic Address Group matching it. No commit is needed."),
    Operation("unblock_ip", "ip", "Unblock an address", _panos_uid("unregister"), undo="block_ip"),
]}))


# -- Fortinet FortiGate (REST API token) --------------------------------------------------------------

def _fortinet(verb: str):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            ip = ip_target(target)
            base = str(config["fortigate_url"]).rstrip("/")
            headers = {"Authorization": f"Bearer {secrets['api_token']}"}
            vdom = {"vdom": config["vdom"]} if config.get("vdom") else {}
            banned = (await call(http, "GET", f"{base}/api/v2/monitor/user/banned", headers=headers,
                                 params=vdom)).json().get("results") or []
            already = any(b.get("ip_address") == ip for b in banned)
            if dry_run:
                return OpResult(True, {"ip": ip, "banned_now": already, "would": verb})
            body: Dict[str, Any] = {"ip_addresses": [ip]}
            if verb == "add_users" and params.get("seconds"):
                body["expiry"] = int(params["seconds"])
            await call(http, "POST", f"{base}/api/v2/monitor/user/banned/{verb}", headers=headers, params=vdom,
                       json=body)
            return OpResult(True, {"ip": ip, "banned_before": already})
        except ResponseError as e:
            return OpResult(False, error=str(e))
    return run


register(Provider("fortinet", "Fortinet FortiGate", ("fortigate_url",), ("api_token",), {o.name: o for o in [
    Operation("block_ip", "ip", "Ban an address", _fortinet("add_users"), undo="unblock_ip",
              note="Quarantines the address on the FortiGate (params.seconds for a timed ban)."),
    Operation("unblock_ip", "ip", "Lift the ban", _fortinet("clear_users"), undo="block_ip"),
]}))


# -- Zscaler Internet Access (API key, admin user) --------------------------------------------------------

def obfuscate(api_key: str, now_ms: int) -> str:
    """Zscaler's documented key obfuscation for /authenticatedSession."""
    now = str(now_ms)
    n = now[-6:]
    r = str(int(n) >> 1).zfill(6)
    return "".join(api_key[int(c)] for c in n) + "".join(api_key[int(c) + 2] for c in r)


async def _zscaler_session(http, config, secrets) -> tuple:
    base = str(config["cloud_url"]).rstrip("/")
    now = int(time.time() * 1000)
    response = await call(http, "POST", f"{base}/api/v1/authenticatedSession", json={
        "apiKey": obfuscate(secrets["api_key"], now), "username": config["username"],
        "password": secrets["password"], "timestamp": str(now)})
    cookie = response.cookies.get("JSESSIONID")
    if not cookie:
        raise ResponseError("Zscaler returned no session")
    return base, {"Cookie": f"JSESSIONID={cookie}", "Content-Type": "application/json"}


def _zscaler(action: str):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            url = url_target(target)
            base, headers = await _zscaler_session(http, config, secrets)
            try:
                current = (await call(http, "GET", f"{base}/api/v1/security/advanced", headers=headers)).json()
                listed = url in (current.get("blacklistUrls") or [])
                if dry_run:
                    return OpResult(True, {"url": url, "listed_now": listed, "would": action})
                await call(http, "POST", f"{base}/api/v1/security/advanced/blacklistUrls", headers=headers,
                           params={"action": action}, json={"blacklistUrls": [url]})
                await call(http, "POST", f"{base}/api/v1/status/activate", headers=headers)
                return OpResult(True, {"url": url, "listed_before": listed, "activated": True})
            finally:
                try:
                    await call(http, "DELETE", f"{base}/api/v1/authenticatedSession", headers=headers)
                except ResponseError:
                    pass
        except ResponseError as e:
            return OpResult(False, error=str(e))
    return run


register(Provider("zscaler", "Zscaler Internet Access", ("cloud_url", "username"), ("api_key", "password"),
                  {o.name: o for o in [
    Operation("block_url", "url", "Block a URL or domain", _zscaler("ADD_TO_LIST"), undo="unblock_url",
              note="Adds it to the advanced blocklist and activates the change."),
    Operation("unblock_url", "url", "Unblock a URL or domain", _zscaler("REMOVE_FROM_LIST"), undo="block_url"),
]}))


# -- Cloudflare (API token with Firewall Services edit) -----------------------------------------------------

CLOUDFLARE = "https://api.cloudflare.com/client/v4"


def _cf_scope(config) -> str:
    if config.get("zone_id"):
        return f"zones/{config['zone_id']}"
    if config.get("account_id"):
        return f"accounts/{config['account_id']}"
    raise ResponseError("set zone_id or account_id on the integration")


async def _cf_block(config, secrets, target, params, http, dry_run, undo_state):
    try:
        value = ip_target(target, networks=True)
        scope, headers = _cf_scope(config), {"Authorization": f"Bearer {secrets['api_token']}"}
        target_kind = "ip_range" if "/" in value else ("ip6" if ":" in value else "ip")
        existing = (await call(http, "GET", f"{CLOUDFLARE}/{scope}/firewall/access_rules/rules", headers=headers,
                               params={"configuration.value": value})).json().get("result") or []
        if dry_run:
            return OpResult(True, {"value": value, "rules_now": len(existing), "would": "block"})
        rule = (await call(http, "POST", f"{CLOUDFLARE}/{scope}/firewall/access_rules/rules", headers=headers,
                           json={"mode": "block", "configuration": {"target": target_kind, "value": value},
                                 "notes": f"Logforge: {str(params.get('reason') or 'response action')[:200]}"})
                ).json()["result"]
        return OpResult(True, {"value": value, "rule_id": rule["id"]}, undo_state={"rule_id": rule["id"]})
    except (ResponseError, KeyError) as e:
        return OpResult(False, error=str(e))


async def _cf_unblock(config, secrets, target, params, http, dry_run, undo_state):
    try:
        rule_id = undo_state.get("rule_id")
        if not rule_id or not re.match(r"^[a-f0-9]{32}$", str(rule_id)):
            raise ResponseError("unblock_ip undoes a block: it needs the rule the block created")
        scope, headers = _cf_scope(config), {"Authorization": f"Bearer {secrets['api_token']}"}
        if dry_run:
            return OpResult(True, {"would_delete": rule_id})
        await call(http, "DELETE", f"{CLOUDFLARE}/{scope}/firewall/access_rules/rules/{rule_id}", headers=headers)
        return OpResult(True, {"deleted": rule_id})
    except ResponseError as e:
        return OpResult(False, error=str(e))


register(Provider("cloudflare", "Cloudflare", (), ("api_token",), {o.name: o for o in [
    Operation("block_ip", "ip", "Block an address or network (IP access rule)", _cf_block, undo="unblock_ip",
              note="An IP access rule in block mode on the zone (zone_id) or the whole account (account_id)."),
    Operation("unblock_ip", "ip", "Delete the block rule", _cf_unblock),
]}))
