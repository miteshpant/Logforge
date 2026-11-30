"""The Logforge Collector runs osqueryd with its group's configuration (packages/collector, Phase 8)."""

import json
import os
import stat
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages" / "collector"))
sys.path.insert(0, str(ROOT / "apps" / "api"))

import logforge_collector as lc  # noqa: E402

FAKE = """#!/bin/sh
# a stand-in for osqueryd: --config_check fails on a configuration mentioning "broken"; otherwise it
# writes one results line and stays up until terminated
for a in "$@"; do case "$a" in --config_path=*) CONF="${a#--config_path=}";; --logger_path=*) LOG="${a#--logger_path=}";; esac; done
for a in "$@"; do if [ "$a" = "--config_check" ]; then grep -q broken "$CONF" && { echo "Error parsing the config JSON" >&2; exit 1; }; exit 0; fi; done
mkdir -p "$LOG"; echo '{"name":"pack_logforge_processes","hostIdentifier":"test","unixTime":1,"columns":{"pid":"1"},"action":"added"}' >> "$LOG/osqueryd.results.log"
trap 'exit 0' TERM; while true; do sleep 1; done
"""


def supervisor(tmp_path):
    fake = tmp_path / "osqueryd"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return lc.Supervisor(str(tmp_path / "state"), vector="vector", log=lambda m: None, osqueryd=str(fake))


def test_apply_runs_and_replaces_osquery(tmp_path):
    sup, state = supervisor(tmp_path), {}
    conf = (ROOT / "packages" / "packs" / "osquery" / "config" / "logforge.conf").read_text()
    try:
        assert sup.apply_osquery(conf, "h1", state)
        assert state["osquery_hash"] == "h1" and sup.osq_status == "running" and sup.osq.poll() is None
        log = sup.osquery_dir / "log" / "osqueryd.results.log"
        for _ in range(50):
            if log.exists():
                break
            time.sleep(0.1)
        assert json.loads(log.read_text().splitlines()[0])["name"] == "pack_logforge_processes"
        running = sup.osq
        assert not sup.apply_osquery('{"schedule": {"broken": {}}}', "h2", state)  # rejected: keeps the old one
        assert sup.osq is running and state["osquery_hash"] == "h1" and sup.osq_status == "config_error"
        assert "Error parsing" in sup.osq_error
        sup.osq.terminate()
        sup.osq.wait()
        sup.supervise_osquery()  # crashed: restarted
        assert sup.osq is not running and sup.osq.poll() is None and sup.restarts == 1
        assert sup.apply_osquery(None, "", state)  # the group's osquery turned off
        assert sup.osq is None and not sup.osquery_config.exists() and sup.osq_status == "off"
    finally:
        sup.stop_osquery()


def test_fleet_route_validates_and_heartbeat_sends_it(monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tenant_dependencies import get_middleware_tenant_id

    import routers.fleet_api as module

    configs = {}

    class Store:
        def put_config(self, tenant, group, agent, config, user, deleted=False):
            if deleted:
                configs.pop(group, None)
            else:
                configs[group] = {"group": group, "agent": agent, "config": config, "config_hash": f"h{len(config)}"}
            return {"group": group, "config_hash": f"h{len(config)}"}

        def get_osquery(self, tenant, group):
            c = configs.get(f"{group}#osquery")
            return {**c, "group": group} if c else None

        def resolve_key(self, key):
            return ("acme", "col1")

        def get_collector(self, tenant, cid):
            return {"group": "linux"}

        def heartbeat(self, *a):
            return None

        def get_config(self, tenant, group):
            return {"agent": "vector", "config": "x", "config_hash": "vec"}

    monkeypatch.setattr(module, "_store", lambda: Store())
    app = FastAPI()
    app.dependency_overrides[get_middleware_tenant_id] = lambda: "acme"
    app.include_router(module.router)
    client = TestClient(app)
    assert client.put("/v1/fleet/configs/linux/osquery", json={"config": "nope"}).status_code == 422
    assert client.put("/v1/fleet/configs/linux/osquery", json={"config": "{}"}).status_code == 422
    assert client.put("/v1/fleet/configs/linux/osquery", json={"use_pack_default": True}).status_code == 200
    beat = client.post("/v1/fleet/agent/heartbeat", json={"config_hash": "vec"},
                       headers={"Authorization": "Bearer lfcol_x"}).json()
    assert '"pack_logforge"' not in json.dumps(beat) and "logforge" in beat["osquery"]["config"]
    same = client.post("/v1/fleet/agent/heartbeat", json={"config_hash": "vec", "osquery_hash": beat["osquery"]["config_hash"]},
                       headers={"Authorization": "Bearer lfcol_x"}).json()
    assert "osquery" not in same and "config" not in same
    client.delete("/v1/fleet/configs/linux/osquery")
    off = client.post("/v1/fleet/agent/heartbeat", json={"config_hash": "vec", "osquery_hash": beat["osquery"]["config_hash"]},
                      headers={"Authorization": "Bearer lfcol_x"}).json()
    assert off["osquery"] == {"config": None, "config_hash": ""}
