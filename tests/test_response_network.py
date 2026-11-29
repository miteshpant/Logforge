"""
Network response actions (apps/api/integrations/response_network.py) against
fake PAN-OS, FortiGate, Zscaler and Cloudflare APIs.
"""

import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "api"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from integrations import response, response_network as rn  # noqa: E402
from test_response_actions import MemoryStore, http_for  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def test_targets_are_checked_before_any_call():
    assert rn.ip_target(" 203.0.113.9 ") == "203.0.113.9"
    assert rn.ip_target("2001:db8::1") == "2001:db8::1"
    assert rn.ip_target("198.51.100.0/24", networks=True) == "198.51.100.0/24"
    for bad in ('1.2.3.4"/><x', "evil.example", "1.2.3.4/24"):
        with pytest.raises(response.ResponseError):
            rn.ip_target(bad)
    assert rn.url_target("https://bad.example/path?q=1") == "bad.example/path?q=1"
    with pytest.raises(response.ResponseError):
        rn.url_target("<script>")


class FakePanos:
    def __init__(self):
        self.tags = {}
        self.commands = []

    def __call__(self, request):
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        assert form["key"] == "pan-key"
        self.commands.append(form)
        if form["type"] == "op":
            members = "".join(f"<member>{t}</member>" for t in self.tags.get("203.0.113.9", []))
            return httpx.Response(200, text=f'<response status="success"><result><entry ip="203.0.113.9">'
                                            f'<tag>{members}</tag></entry></result></response>')
        if "<register>" in form["cmd"]:
            self.tags.setdefault("203.0.113.9", []).append("logforge-block")
        if "<unregister>" in form["cmd"]:
            self.tags.pop("203.0.113.9", None)
        return httpx.Response(200, text='<response status="success"><result/></response>')


PANOS = {"name": "pa", "kind": "panos", "config": {"firewall_url": "https://fw.acme.example"},
         "secrets": {"api_key": "pan-key"}}


def test_panos_tags_the_address_and_untags_it():
    pa, store = FakePanos(), MemoryStore()
    dry = run(response.execute(store, "t1", PANOS, "block_ip", "203.0.113.9", dry_run=True, http=http_for(pa)))
    assert dry["status"] == "dry_run" and len(pa.commands) == 1
    done = run(response.execute(store, "t1", PANOS, "block_ip", "203.0.113.9", http=http_for(pa)))
    assert done["status"] == "done" and pa.tags == {"203.0.113.9": ["logforge-block"]}
    assert '<entry ip="203.0.113.9" persistent="1">' in pa.commands[-1]["cmd"]
    run(response.undo(store, "t1", done["id"], PANOS, "ben", http=http_for(pa)))
    assert pa.tags == {}


def test_panos_errors_and_injection():
    def refuse(request):
        return httpx.Response(200, text='<response status="error"><msg><line>Invalid credentials.</line></msg>'
                                        '</response>')

    entry = run(response.execute(MemoryStore(), "t1", PANOS, "block_ip", "203.0.113.9", http=http_for(refuse)))
    assert entry["status"] == "failed" and "Invalid credentials" in entry["error"]
    pa = FakePanos()
    bad = run(response.execute(MemoryStore(), "t1", PANOS, "block_ip", '203.0.113.9"/><register>',
                               http=http_for(pa)))
    assert bad["status"] == "failed" and pa.commands == []


def test_fortinet_ban_with_expiry_and_clear():
    calls = []

    def fgt(request):
        assert request.headers["Authorization"] == "Bearer fgt-token"
        calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        return httpx.Response(200, json={"results": []})

    integration = {"name": "fgt", "kind": "fortinet", "config": {"fortigate_url": "https://fgt.acme.example"},
                   "secrets": {"api_token": "fgt-token"}}
    store = MemoryStore()
    done = run(response.execute(store, "t1", integration, "block_ip", "203.0.113.9", params={"seconds": 3600},
                                http=http_for(fgt)))
    assert done["status"] == "done"
    assert calls[1] == ("POST", "/api/v2/monitor/user/banned/add_users",
                        {"ip_addresses": ["203.0.113.9"], "expiry": 3600})
    run(response.undo(store, "t1", done["id"], integration, "ben", http=http_for(fgt)))
    assert calls[-1][1] == "/api/v2/monitor/user/banned/clear_users"


def test_zscaler_obfuscation_and_activation():
    key = "abcdefghijklmnopqrstuvwxyz012345"
    assert rn.obfuscate(key, 1700000123456) == "bcdefg" + "cidjek"  # key[d] for the digits of 123456, key[d + 2] for those of 123456 >> 1 = 061728
    calls = []

    def zia(request):
        calls.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path == "/api/v1/authenticatedSession" and request.method == "POST":
            body = json.loads(request.content)
            assert body["apiKey"] == rn.obfuscate(key, int(body["timestamp"])) and body["username"] == "api@acme"
            return httpx.Response(200, json={}, headers={"Set-Cookie": "JSESSIONID=z1; Path=/"})
        assert request.headers.get("Cookie") == "JSESSIONID=z1"
        if request.url.path == "/api/v1/security/advanced":
            return httpx.Response(200, json={"blacklistUrls": []})
        return httpx.Response(200, json={})

    integration = {"name": "zia", "kind": "zscaler", "config": {"cloud_url": "https://zsapi.zscaler.example",
                                                                 "username": "api@acme"},
                   "secrets": {"api_key": key, "password": "p"}}
    done = run(response.execute(MemoryStore(), "t1", integration, "block_url", "https://bad.example/x",
                                http=http_for(zia)))
    assert done["status"] == "done", done["error"]
    paths = [(m, p) for m, p, _ in calls]
    assert ("POST", "/api/v1/status/activate") in paths and paths[-1] == ("DELETE", "/api/v1/authenticatedSession")
    add = next(c for c in calls if c[1] == "/api/v1/security/advanced/blacklistUrls")
    assert add[2] == {"action": "ADD_TO_LIST"}


def test_cloudflare_rule_created_then_deleted_by_id():
    rules = {}

    def cf(request):
        assert request.headers["Authorization"] == "Bearer cf-token"
        if request.method == "GET":
            return httpx.Response(200, json={"result": []})
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["mode"] == "block" and body["configuration"] == {"target": "ip_range", "value": "198.51.100.0/24"}
            rules["0" * 32] = body
            return httpx.Response(200, json={"result": {"id": "0" * 32}})
        rules.pop(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, json={"result": {}})

    integration = {"name": "cf", "kind": "cloudflare", "config": {"zone_id": "z1"}, "secrets": {"api_token": "cf-token"}}
    store = MemoryStore()
    done = run(response.execute(store, "t1", integration, "block_ip", "198.51.100.7/24", http=http_for(cf)))
    assert done["status"] == "done" and done["undo_state"] == {"rule_id": "0" * 32} and rules
    run(response.undo(store, "t1", done["id"], integration, "ben", http=http_for(cf)))
    assert rules == {}
