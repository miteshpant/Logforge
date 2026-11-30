"""
Endpoint response actions (apps/api/integrations/response_endpoint.py) against
fake CrowdStrike, Defender for Endpoint and SentinelOne APIs.
"""

import asyncio
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "api"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from integrations import response  # noqa: E402
from test_response_actions import MemoryStore, http_for  # noqa: E402

DEVICE = "a" * 32


def run(coro):
    return asyncio.run(coro)


class FakeFalcon:
    def __init__(self, hosts=None):
        self.hosts = hosts if hosts is not None else {"ws-042": [DEVICE]}
        self.contained, self.calls = set(), []

    def __call__(self, request):
        path = request.url.path
        self.calls.append((request.method, path, dict(request.url.params)))
        if path == "/oauth2/token":
            return httpx.Response(201, json={"access_token": "cs", "expires_in": 1799})
        assert request.headers["Authorization"] == "Bearer cs"
        if path == "/devices/queries/devices/v1":
            name = request.url.params["filter"].split("'")[1]
            return httpx.Response(200, json={"resources": self.hosts.get(name, [])})
        if path == "/devices/entities/devices-actions/v2":
            ids = json.loads(request.content)["ids"]
            (self.contained.update if request.url.params["action_name"] == "contain" else
             self.contained.difference_update)(ids)
            return httpx.Response(202, json={"resources": [{"id": i} for i in ids], "errors": []})
        if path == "/real-time-response/entities/sessions/v1":
            return httpx.Response(201, json={"resources": [{"session_id": "rtr-1"}]})
        if path == "/real-time-response/entities/active-responder-command/v1":
            assert json.loads(request.content)["command_string"] == "kill 4242"
            return httpx.Response(201, json={"resources": [{"cloud_request_id": "req-1"}]})
        return httpx.Response(404)


FALCON = {"name": "falcon", "kind": "crowdstrike", "config": {"client_id": "c"}, "secrets": {"client_secret": "s"}}


def test_crowdstrike_contain_by_host_name_and_lift():
    response._TOKENS.clear()
    falcon, store = FakeFalcon(), MemoryStore()
    done = run(response.execute(store, "t1", FALCON, "contain_host", "ws-042", http=http_for(falcon)))
    assert done["status"] == "done" and falcon.contained == {DEVICE}
    run(response.undo(store, "t1", done["id"], FALCON, "ben", http=http_for(falcon)))
    assert falcon.contained == set()


def test_crowdstrike_refuses_to_guess_between_devices():
    response._TOKENS.clear()
    falcon = FakeFalcon({"ws-042": [DEVICE, "b" * 32]})
    entry = run(response.execute(MemoryStore(), "t1", FALCON, "contain_host", "ws-042", http=http_for(falcon)))
    assert entry["status"] == "failed" and "matches 2" in entry["error"] and not falcon.contained
    unknown = run(response.execute(MemoryStore(), "t1", FALCON, "contain_host", "nope", http=http_for(falcon)))
    assert "knows no host" in unknown["error"]


def test_crowdstrike_kill_process_through_real_time_response():
    response._TOKENS.clear()
    falcon = FakeFalcon()
    entry = run(response.execute(MemoryStore(), "t1", FALCON, "kill_process", "ws-042", params={"pid": 4242},
                                 http=http_for(falcon)))
    assert entry["status"] == "done" and entry["output"]["cloud_request_id"] == "req-1" and not entry["reversible"]
    bad = run(response.execute(MemoryStore(), "t1", FALCON, "kill_process", "ws-042", params={"pid": "4242; rm"},
                               http=http_for(falcon)))
    assert bad["status"] == "failed" and "params.pid" in bad["error"]


def test_domain_controllers_are_never_contained():
    response._TOKENS.clear()
    falcon = FakeFalcon({"dc01": [DEVICE]})
    entry = run(response.execute(MemoryStore(), "t1", FALCON, "contain_host", "DC01.corp.example",
                                 http=http_for(falcon)))
    assert entry["status"] == "refused" and falcon.calls == []


def test_defender_isolation_types_and_quarantine():
    response._TOKENS.clear()
    seen = []

    def mde(request):
        if request.url.host == "login.microsoftonline.com":
            assert b"securitycenter" in request.content
            return httpx.Response(200, json={"access_token": "mde", "expires_in": 3600})
        if request.method == "GET":
            assert "computerDnsName eq 'ws-042.corp.example'" in request.url.params["$filter"]
            return httpx.Response(200, json={"value": [{"id": "f" * 40, "healthStatus": "Active"}]})
        seen.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
        return httpx.Response(201, json={"id": "ma-1", "status": "Pending"})

    integration = {"name": "mde", "kind": "defender_endpoint", "secrets": {"client_secret": "s"},
                   "config": {"tenant_id": "t", "client_id": "c"}}
    store = MemoryStore()
    done = run(response.execute(store, "t1", integration, "isolate_host", "WS-042.corp.example",
                                params={"isolation": "Selective", "reason": "case 7"}, http=http_for(mde)))
    assert done["status"] == "done" and seen[0] == ("isolate", {"IsolationType": "Selective", "Comment": "case 7"})
    run(response.undo(store, "t1", done["id"], integration, "ben", http=http_for(mde)))
    assert seen[1][0] == "unisolate"
    q = run(response.execute(store, "t1", integration, "stop_and_quarantine_file", "ws-042.corp.example",
                             params={"sha1": "A" * 40}, http=http_for(mde)))
    assert q["status"] == "done" and seen[2][1]["Sha1"] == "a" * 40 and not q["reversible"]


def test_sentinelone_disconnect_and_reconnect():
    actions = []

    def s1(request):
        assert request.headers["Authorization"] == "ApiToken s1-token"
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "9001"}]})
        actions.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, json={"data": {"affected": 1}})

    integration = {"name": "s1", "kind": "sentinelone", "config": {"console_url": "https://acme.sentinelone.example"},
                   "secrets": {"api_token": "s1-token"}}
    store = MemoryStore()
    done = run(response.execute(store, "t1", integration, "disconnect_host", "ws-042", http=http_for(s1)))
    run(response.undo(store, "t1", done["id"], integration, "ben", http=http_for(s1)))
    assert actions == ["disconnect", "connect"]


def test_defender_kill_process_runs_the_live_response_script():
    response._TOKENS.clear()
    seen = []

    def mde(request):
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "mde", "expires_in": 3600})
        if request.method == "GET":
            return httpx.Response(200, json={"value": [{"id": "f" * 40, "healthStatus": "Active"}]})
        seen.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
        return httpx.Response(201, json={"id": "ma-2", "status": "Pending"})

    integration = {"name": "mde", "kind": "defender_endpoint", "secrets": {"client_secret": "s"},
                   "config": {"tenant_id": "t", "client_id": "c"}}
    store = MemoryStore()
    done = run(response.execute(store, "t1", integration, "kill_process", "ws-042.corp.example",
                                params={"pid": 4242, "reason": "case 9"}, http=http_for(mde)))
    assert done["status"] == "done" and not done["reversible"]
    path, body = seen[0]
    assert path == "runliveresponse" and body["Comment"] == "case 9"
    assert body["Commands"] == [{"type": "RunScript", "params": [{"key": "ScriptName", "value": "logforge-kill-process.ps1"},
                                                                 {"key": "Args", "value": "4242"}]}]
    bad = run(response.execute(store, "t1", integration, "kill_process", "ws-042.corp.example",
                               params={"pid": "4242; Remove-Item C:\\"}, http=http_for(mde)))
    assert bad["status"] == "failed" and "params.pid" in bad["error"] and len(seen) == 1
    custom = {**integration, "config": {**integration["config"], "kill_script": "acme-kill.ps1"}}
    dry = run(response.execute(store, "t1", custom, "kill_process", "ws-042.corp.example", params={"pid": 7},
                               dry_run=True, http=http_for(mde)))
    assert "acme-kill.ps1 7" in json.dumps(dry, default=str) and len(seen) == 1


def test_the_kill_script_only_takes_a_numeric_pid():
    script = (Path(__file__).resolve().parents[1] / "apps/api/integrations/scripts/logforge-kill-process.ps1").read_text()
    assert "ValidatePattern('^\\d+$')" in script and "Stop-Process -Id ([int]$ProcessId)" in script


def test_sentinelone_kill_and_quarantine_a_threat():
    actions = []

    def s1(request):
        assert request.headers["Authorization"] == "ApiToken s1-token"
        if request.method == "GET":
            assert request.url.path.endswith("/threats") and request.url.params["ids"] == "1234567"
            return httpx.Response(200, json={"data": [{"id": "1234567", "threatInfo": {"threatName": "mimikatz.exe"},
                                                       "agentRealtimeInfo": {"agentComputerName": "ws-042"}}]})
        actions.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
        return httpx.Response(200, json={"data": {"affected": 1}})

    integration = {"name": "s1", "kind": "sentinelone", "config": {"console_url": "https://acme.sentinelone.example"},
                   "secrets": {"api_token": "s1-token"}}
    store = MemoryStore()
    killed = run(response.execute(store, "t1", integration, "kill_process", "1234567", http=http_for(s1)))
    assert killed["status"] == "done" and not killed["reversible"]
    assert actions[0] == ("kill", {"filter": {"ids": ["1234567"]}})
    q = run(response.execute(store, "t1", integration, "quarantine_threat", "1234567", http=http_for(s1)))
    assert q["reversible"]
    run(response.undo(store, "t1", q["id"], integration, "ben", http=http_for(s1)))
    assert [a for a, _ in actions] == ["kill", "quarantine", "un-quarantine"]
    bad = run(response.execute(store, "t1", integration, "kill_process", "ws-042", http=http_for(s1)))
    assert bad["status"] == "failed" and "threat id" in bad["error"]
