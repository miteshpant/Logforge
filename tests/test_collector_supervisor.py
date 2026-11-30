"""The Logforge Collector supervisor (packages/collector, docs/fleet.md).

Against a fake fleet API and a fake `vector`: enroll, start Vector with the
pushed configuration, keep the old one when Vector rejects a new one,
restart a crashed Vector, stop everything when revoked.

End to end, when the stack runs (LOGFORGE_API_URL, default localhost:7080)
and a real Vector is available (LOGFORGE_TEST_VECTOR or `vector` on PATH):
a configuration pushed from Logforge makes Vector ship a file, and its lines
are searchable.
"""

import json
import os
import shutil
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages" / "collector"))
sys.path.insert(0, str(ROOT / "scripts"))

import logforge_collector as lc  # noqa: E402

FAKE_VECTOR = '''#!/usr/bin/env python3
import os, sys, time, signal, json
log = os.environ["FAKE_VECTOR_LOG"]
def note(**kw):
    with open(log, "a") as f:
        f.write(json.dumps(kw) + "\\n")
args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("vector 0.43.1 (fake)"); sys.exit(0)
if args[:1] == ["validate"]:
    text = open(args[-1]).read()
    if "INVALID" in text:
        print("x Configuration error: unknown field `INVALID`"); sys.exit(78)
    print("Validated"); sys.exit(0)
if args[:1] == ["--config"]:
    text = open(args[1]).read()
    note(event="start", config=text, endpoint=os.environ.get("LOGFORGE_ENDPOINT"),
         key=os.environ.get("LOGFORGE_COLLECTOR_KEY"))
    if "CRASH" in text and not os.path.exists(log + ".crashed"):
        open(log + ".crashed", "w").close()
        print("boom", file=sys.stderr); sys.exit(1)
    signal.signal(signal.SIGTERM, lambda *a: (note(event="stop"), sys.exit(0)))
    while True:
        time.sleep(0.1)
'''


class FakeFleet:
    """Enroll and heartbeat, like /v1/fleet/agent."""

    def __init__(self):
        self.config, self.revoked, self.beats = "[sources.a]\ntype = \"stdin\"\n", False, []

    def chash(self):
        return f"h{abs(hash(self.config)) % 10 ** 8}"

    def handler(self):
        fleet = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                auth = self.headers.get("Authorization", "")
                if self.path == "/v1/fleet/agent/enroll":
                    ok = auth == "Bearer lfenroll_good"
                    return self.reply(201 if ok else 401, {"collector_id": "col_1", "collector_key": "lfcol_k",
                                                           "group": "web", "heartbeat_seconds": 30} if ok
                                      else {"detail": "Invalid or expired enrollment token"})
                if self.path == "/v1/fleet/agent/heartbeat":
                    if fleet.revoked or auth != "Bearer lfcol_k":
                        return self.reply(401, {"detail": "Unknown or revoked collector"})
                    fleet.beats.append(body)
                    out = {"group": "web", "config_hash": fleet.chash(), "heartbeat_seconds": 30}
                    if body.get("config_hash") != fleet.chash():
                        out.update(agent="vector", config=fleet.config)
                    return self.reply(200, out)
                self.reply(404, {})

            def reply(self, code, doc):
                data = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return H


@pytest.fixture()
def fake(tmp_path, monkeypatch):
    fleet = FakeFleet()
    server = ThreadingHTTPServer(("127.0.0.1", 0), fleet.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    vector = tmp_path / "vector"
    vector.write_text(FAKE_VECTOR)
    vector.chmod(0o755)
    log = tmp_path / "vector-events.jsonl"
    monkeypatch.setenv("FAKE_VECTOR_LOG", str(log))
    sup = lc.Supervisor(str(tmp_path / "state"), str(vector), log=lambda *a: None)
    yield sup, fleet, f"http://127.0.0.1:{server.server_port}", log
    sup.stop()
    server.shutdown()


def events(log):
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def wait_for(cond, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_enroll_keeps_the_key_private(fake):
    sup, fleet, url, _ = fake
    with pytest.raises(SystemExit, match="401"):
        sup.enroll(url, "lfenroll_bad", {})
    state = sup.enroll(url, "lfenroll_good", {"dc": "fra"})
    assert state["key"] == "lfcol_k" and state["group"] == "web"
    assert oct(sup.state_file.stat().st_mode & 0o777) == "0o600"
    with pytest.raises(SystemExit, match="not enrolled"):
        lc.Supervisor(str(sup.dir.parent / "elsewhere"), sup.vector).step()


def test_applies_pushed_config_keeps_the_old_one_when_rejected(fake):
    sup, fleet, url, log = fake
    sup.enroll(url, "lfenroll_good", {})
    first = sup.step()
    assert first["applied"] and wait_for(lambda: any(e["event"] == "start" for e in events(log)))
    start = [e for e in events(log) if e["event"] == "start"][0]
    assert start["endpoint"] == url and start["key"] == "lfcol_k" and 'type = "stdin"' in start["config"]
    assert start["config"].startswith(f'data_dir = "{sup.dir / "data"}"')  # Vector's checkpoints stay with the collector
    assert fleet.beats[0]["config_hash"] == "" and fleet.beats[0]["supervisor_version"] == lc.VERSION
    assert fleet.beats[0]["agent_version"].startswith("vector 0.43.1")

    assert sup.step()["applied"] is False and len([e for e in events(log) if e["event"] == "start"]) == 1
    assert fleet.beats[-1]["config_hash"] == fleet.chash() and fleet.beats[-1]["status"] == "running"

    old_hash = fleet.chash()
    fleet.config = "[sources.a]\nINVALID = 1\n"
    assert sup.step()["applied"] is False
    assert sup.state()["config_hash"] == old_hash and 'type = "stdin"' in sup.config_file.read_text()
    sup.step()
    assert fleet.beats[-1]["status"] == "config_error" and "unknown field" in fleet.beats[-1]["error"]
    assert sup.child.poll() is None  # the old configuration is still running

    fleet.config = "[sources.b]\ntype = \"stdin\"\n"
    assert sup.step()["applied"] is True
    assert wait_for(lambda: [e["event"] for e in events(log)].count("start") == 2)
    assert "stop" in [e["event"] for e in events(log)]
    sup.step()
    assert fleet.beats[-1]["status"] == "running" and fleet.beats[-1]["error"] == ""


def test_a_crashed_vector_is_restarted_and_reported(fake):
    sup, fleet, url, log = fake
    fleet.config = "[sources.a]\ntype = \"stdin\"\n# CRASH once\n"
    sup.enroll(url, "lfenroll_good", {})
    sup.step()
    assert wait_for(lambda: sup.child.poll() is not None)  # the first start crashes
    sup.supervise(sup.state())
    assert sup.restarts == 1 and sup.status == "restarting" and "code 1" in sup.error
    assert wait_for(lambda: (sup.supervise(sup.state()), sup.child is not None and sup.child.poll() is None)[1], 5)
    sup.step()
    assert fleet.beats[-1]["restarts"] == 1


def test_revoked_stops_vector_and_forgets_the_key(fake):
    sup, fleet, url, log = fake
    sup.enroll(url, "lfenroll_good", {})
    sup.step()
    child = sup.child
    fleet.revoked = True
    with pytest.raises(lc.Revoked):
        sup.step()
    assert child.poll() is not None and "key" not in sup.state() and sup.state()["revoked"] is True
    assert lc.main(["--state-dir", str(sup.dir), "status"]) == 1


# -- end to end: real API, real Vector -----------------------------------------

def test_real_vector_ships_a_file_with_a_config_pushed_from_logforge(tmp_path):
    vector = os.getenv("LOGFORGE_TEST_VECTOR") or shutil.which("vector")
    if not vector:
        pytest.skip("no vector binary (LOGFORGE_TEST_VECTOR)")
    import helm_smoke as h

    h.API = os.getenv("LOGFORGE_API_URL", "http://localhost:7080").rstrip("/")
    status, _ = h.call("GET", "/health", timeout=3)
    if status != 200:
        pytest.skip("the stack isn't running")
    token, tenant = h.session()
    group = f"e2e-{uuid.uuid4().hex[:6]}"
    marker = f"collector-e2e-{uuid.uuid4().hex[:8]}"
    source = tmp_path / "app.log"
    source.write_text("".join(f"{marker} line {i}\n" for i in range(20)))
    config = f'''
[sources.app]
type = "file"
include = ["{source}"]
read_from = "beginning"

[transforms.shape]
type = "remap"
inputs = ["app"]
source = \'\'\'
  .msg = string!(.message)
  .service = "{marker}"
  .ts = .timestamp
  del(.message)
  del(.timestamp)
\'\'\'

[sinks.logforge]
type = "http"
inputs = ["shape"]
uri = "${{LOGFORGE_ENDPOINT}}/v1/fleet/agent/logs"
auth.strategy = "bearer"
auth.token = "${{LOGFORGE_COLLECTOR_KEY}}"
compression = "gzip"
encoding.codec = "json"
batch.timeout_secs = 1
'''
    status, body = h.call("PUT", f"/v1/fleet/configs/{group}", {"config": config}, token=token, tenant=tenant)
    assert status == 200, body
    status, tok = h.call("POST", "/v1/fleet/enrollment-tokens", {"name": marker, "group": group}, token=token,
                         tenant=tenant)
    assert status == 201, tok
    sup = lc.Supervisor(str(tmp_path / "state"), vector, log=lambda *a: None)
    try:
        sup.enroll(h.API, tok["token"], {"test": "e2e"})
        assert sup.step()["applied"] is True
        found = 0
        for _ in range(60):
            found = h.count(token, tenant, marker) or 0
            if found >= 20:
                break
            time.sleep(1)
        assert found == 20, (found, (tmp_path / "state" / "vector.log").read_text()[-2000:])
        sup.step()
        status, listed = h.call("GET", "/v1/fleet/collectors", token=token, tenant=tenant)
        mine = [c for c in listed["collectors"] if c["group"] == group]
        assert mine and mine[0]["health"] == "online" and mine[0]["config"]["state"] == "current"
        assert mine[0]["agent_version"].startswith("vector 0.")
        h.call("DELETE", f"/v1/fleet/collectors/{mine[0]['id']}", token=token, tenant=tenant)
        revoked = False
        for _ in range(40):  # other API workers cache keys for up to 30 s
            try:
                sup.step()
            except lc.Revoked:
                revoked = True
                break
            time.sleep(1)
        assert revoked and sup.child is None
    finally:
        sup.stop()
        h.call("DELETE", f"/v1/fleet/configs/{group}", token=token, tenant=tenant)
