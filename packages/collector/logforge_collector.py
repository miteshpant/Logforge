#!/usr/bin/env python3
"""
Logforge Collector supervisor (enterprise plan 2.1, docs/fleet.md).

Runs Vector on a host, and osqueryd when its group has an osquery configuration (enterprise plan
Phase 8, docs/endpoint.md#osquery), and keeps them under Logforge's fleet management:
enrolls once with an enrollment token, then every 30 seconds sends a
heartbeat (versions, the configuration it runs, status, restarts) and
applies the configuration its group is given. A new configuration is
checked with `vector validate` first; if Vector rejects it, the previous
one keeps running and the error is reported. If the collector is revoked
in Logforge, Vector is stopped and the supervisor exits.

Python 3.8+ standard library only.

    logforge-collector enroll --url https://logforge.example.com --token lfenroll_... [--label dc=fra]
    logforge-collector run
    logforge-collector status

State (the collector key, chmod 600) and Vector's configuration live in
--state-dir (default /var/lib/logforge-collector).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

VERSION = "1.0.0"
DEFAULT_STATE = "/var/lib/logforge-collector"
EXIT_REVOKED = 3


class Revoked(Exception):
    pass


def _post(url: str, body: Dict[str, Any], token: str, timeout: float = 20) -> Tuple[int, Any]:
    req = urllib.request.Request(url, method="POST", data=json.dumps(body).encode())
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("User-Agent", f"logforge-collector/{VERSION}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None


class Supervisor:
    def __init__(self, state_dir: str = DEFAULT_STATE, vector: str = "vector", log=print, osqueryd: str = "osqueryd"):
        self.dir = Path(state_dir)
        self.vector = vector
        self.osqueryd = osqueryd
        self.osq: Optional[subprocess.Popen] = None
        self.osq_status, self.osq_error = "off", ""
        self.log = log
        self.child: Optional[subprocess.Popen] = None
        self.restarts = 0
        self.status, self.error = "starting", ""
        self.next_start = 0.0
        self.backoff = 1.0

    # -- state --------------------------------------------------------------
    @property
    def state_file(self) -> Path:
        return self.dir / "state.json"

    @property
    def config_file(self) -> Path:
        return self.dir / "vector.toml"

    def state(self) -> Dict[str, Any]:
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}

    def save(self, state: Dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, self.state_file)

    # -- enrollment -----------------------------------------------------------
    def enroll(self, url: str, token: str, labels: Dict[str, str]) -> Dict[str, Any]:
        url = url.rstrip("/")
        status, body = _post(f"{url}/v1/fleet/agent/enroll", {
            "hostname": socket.gethostname(), "os": f"{platform.system()} {platform.release()}".strip(),
            "arch": platform.machine(), "agent": "vector", "labels": labels}, token)
        if status != 201 or not isinstance(body, dict):
            raise SystemExit(f"enrollment refused (HTTP {status}): {(body or {}).get('detail') if isinstance(body, dict) else body}")
        state = {"url": url, "collector_id": body["collector_id"], "key": body["collector_key"],
                 "group": body.get("group"), "heartbeat_seconds": body.get("heartbeat_seconds", 30),
                 "config_hash": ""}
        self.save(state)
        return state

    # -- Vector -------------------------------------------------------------
    def env(self, state: Dict[str, Any]) -> Dict[str, str]:
        return {**os.environ, "LOGFORGE_ENDPOINT": state["url"], "LOGFORGE_COLLECTOR_KEY": state["key"]}

    def prepare(self, config: str) -> str:
        """The configuration as written to disk: with Vector's data_dir (its
        checkpoints of what it has read) in the state directory unless set."""
        if re.search(r"^\s*data_dir\s*=", config, re.M):
            return config
        (self.dir / "data").mkdir(parents=True, exist_ok=True)
        return f'data_dir = "{self.dir / "data"}"\n' + config

    def agent_version(self) -> str:
        try:
            out = subprocess.run([self.vector, "--version"], capture_output=True, text=True, timeout=10)
            return (out.stdout or out.stderr).strip().splitlines()[0][:64]
        except (OSError, subprocess.SubprocessError, IndexError):
            return ""

    def validate(self, config: str, state: Dict[str, Any]) -> Tuple[bool, str]:
        """`vector validate` on the new configuration, without touching the running one."""
        with tempfile.NamedTemporaryFile("w", suffix=".toml", dir=self.dir, delete=False) as f:
            f.write(config)
            path = f.name
        try:
            out = subprocess.run([self.vector, "validate", "--no-environment", path], capture_output=True, text=True,
                                 timeout=60, env=self.env(state))
            text = (out.stdout + out.stderr).strip()
            return out.returncode == 0, "\n".join(text.splitlines()[-8:])[:2000]
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"could not run {self.vector}: {e}"
        finally:
            os.unlink(path)

    def start(self, state: Dict[str, Any]) -> None:
        (self.dir / "data").mkdir(parents=True, exist_ok=True)
        self.child = subprocess.Popen([self.vector, "--config", str(self.config_file)], env=self.env(state),
                                      stdout=subprocess.DEVNULL, stderr=open(self.dir / "vector.log", "ab"))
        self.status = "running"

    def stop(self) -> None:
        if self.child and self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()
        self.child = None

    def supervise(self, state: Dict[str, Any]) -> None:
        """Start Vector if it should run and isn't; restart a crashed one with back-off."""
        if not self.config_file.exists():
            return
        if self.child is not None and self.child.poll() is None:
            self.backoff = 1.0 if self.status == "running" else self.backoff
            return
        if self.child is not None:  # it exited on its own
            code = self.child.returncode
            self.child = None
            self.restarts += 1
            self.status, self.error = "restarting", f"vector exited with code {code}: {self._log_tail()}"
            self.next_start = time.monotonic() + self.backoff
            self.backoff = min(self.backoff * 2, 300)
            self.log(f"vector exited ({code}); restarting in {self.next_start - time.monotonic():.0f}s")
        if time.monotonic() >= self.next_start:
            self.start(state)

    # -- osquery ------------------------------------------------------------
    @property
    def osquery_dir(self) -> Path:
        return self.dir / "osquery"

    @property
    def osquery_config(self) -> Path:
        return self.osquery_dir / "osquery.conf"

    def osquery_args(self, config: Path) -> List[str]:
        d = self.osquery_dir
        return [self.osqueryd, f"--config_path={config}", f"--database_path={d / 'db'}", f"--logger_path={d / 'log'}",
                f"--pidfile={d / 'osqueryd.pid'}", "--logger_plugin=filesystem", "--disable_extensions=true",
                f"--extensions_socket={d / 'osquery.em'}"]

    def apply_osquery(self, config: Optional[str], config_hash: str, state: Dict[str, Any]) -> bool:
        """Run osqueryd with the group's configuration (None: stop it). Checked with --config_check first;
        a rejected one leaves the running one alone. Results: <state>/osquery/log/osqueryd.results.log."""
        if config is None:
            self.stop_osquery()
            if self.osquery_config.exists():
                self.osquery_config.unlink()
            state["osquery_hash"], self.osq_status, self.osq_error = "", "off", ""
            return True
        (self.osquery_dir / "log").mkdir(parents=True, exist_ok=True)
        candidate = self.osquery_dir / "osquery.conf.new"
        candidate.write_text(config)
        try:
            out = subprocess.run(self.osquery_args(candidate) + ["--config_check"], capture_output=True, text=True,
                                 timeout=60)
            ok, text = out.returncode == 0, (out.stdout + out.stderr).strip()
        except (OSError, subprocess.SubprocessError) as e:
            ok, text = False, f"could not run {self.osqueryd}: {e}"
        if not ok:
            candidate.unlink()
            self.osq_status, self.osq_error = "config_error", "\n".join(text.splitlines()[-8:])[:2000]
            self.log(f"osquery configuration {config_hash} rejected; keeping the current one")
            return False
        os.replace(candidate, self.osquery_config)
        self.stop_osquery()
        self.start_osquery()
        state["osquery_hash"] = config_hash
        self.log(f"applied osquery configuration {config_hash}")
        return True

    def start_osquery(self) -> None:
        self.osq = subprocess.Popen(self.osquery_args(self.osquery_config), stdout=subprocess.DEVNULL,
                                    stderr=open(self.osquery_dir / "osqueryd.stderr.log", "ab"))
        self.osq_status, self.osq_error = "running", ""

    def stop_osquery(self) -> None:
        if self.osq and self.osq.poll() is None:
            self.osq.terminate()
            try:
                self.osq.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.osq.kill()
                self.osq.wait()
        self.osq = None

    def supervise_osquery(self) -> None:
        """Restart a crashed osqueryd (it has its own watchdog for its workers)."""
        if not self.osquery_config.exists() or (self.osq is not None and self.osq.poll() is None):
            return
        if self.osq is not None:
            self.restarts += 1
            self.osq_status, self.osq_error = "restarting", f"osqueryd exited with code {self.osq.returncode}"
            self.log(self.osq_error)
        self.start_osquery()

    def _log_tail(self) -> str:
        try:
            return " | ".join((self.dir / "vector.log").read_text(errors="replace").strip().splitlines()[-3:])[:500]
        except OSError:
            return ""

    # -- one heartbeat ----------------------------------------------------------
    def step(self) -> Dict[str, Any]:
        state = self.state()
        if not state.get("key"):
            raise SystemExit("not enrolled: run `logforge-collector enroll` first")
        self.supervise(state)
        self.supervise_osquery()
        status, body = _post(f"{state['url']}/v1/fleet/agent/heartbeat", {
            "agent_version": self.agent_version(), "supervisor_version": VERSION,
            "config_hash": state.get("config_hash") or "", "status": self.status, "error": self.error,
            "restarts": self.restarts, "osquery_hash": state.get("osquery_hash") or "",
            "osquery_status": self.osq_status, "osquery_error": self.osq_error}, state["key"])
        if status == 401:
            self.log("this collector was revoked in Logforge: stopping vector")
            self.stop()
            self.stop_osquery()
            state.pop("key", None)
            self.save({**state, "revoked": True})
            raise Revoked()
        if status != 200 or not isinstance(body, dict):
            self.log(f"heartbeat failed (HTTP {status}); vector keeps running")
            return {"applied": False, "status": status}
        if body.get("group"):
            state["group"] = body["group"]
        applied = False
        if body.get("config") is not None and body.get("config_hash") != state.get("config_hash"):
            applied = self.apply(body["config"], body["config_hash"], state)
        if isinstance(body.get("osquery"), dict):
            self.apply_osquery(body["osquery"].get("config"), body["osquery"].get("config_hash") or "", state)
        state["heartbeat_seconds"] = body.get("heartbeat_seconds", 30)
        self.save(state)
        return {"applied": applied, "status": status, "config_hash": state.get("config_hash")}

    def apply(self, config: str, config_hash: str, state: Dict[str, Any]) -> bool:
        config = self.prepare(config)
        ok, output = self.validate(config, state)
        if not ok:
            self.status, self.error = "config_error", output or "vector validate failed"
            self.log(f"new configuration {config_hash} rejected by vector; keeping the current one")
            return False
        tmp = self.config_file.with_suffix(".new")
        tmp.write_text(config)
        os.replace(tmp, self.config_file)
        self.stop()
        self.start(state)
        state["config_hash"] = config_hash
        self.status, self.error = "running", ""
        self.log(f"applied configuration {config_hash}")
        return True

    def run(self) -> int:
        stopping = {"now": False}

        def _term(*_):
            stopping["now"] = True

        signal.signal(signal.SIGTERM, _term)
        signal.signal(signal.SIGINT, _term)
        try:
            while not stopping["now"]:
                try:
                    self.step()
                except Revoked:
                    return EXIT_REVOKED
                except (urllib.error.URLError, OSError) as e:
                    self.log(f"Logforge unreachable ({e}); vector keeps running")
                    self.supervise(self.state())
                deadline = time.monotonic() + float(self.state().get("heartbeat_seconds") or 30)
                while not stopping["now"] and time.monotonic() < deadline:
                    time.sleep(1)
                    self.supervise(self.state())
        finally:
            self.stop()
            self.stop_osquery()
        return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="logforge-collector", description=__doc__.split("\n\n")[0])
    p.add_argument("--state-dir", default=os.getenv("LOGFORGE_COLLECTOR_STATE", DEFAULT_STATE))
    p.add_argument("--vector", default=os.getenv("LOGFORGE_VECTOR_BIN") or shutil.which("vector") or "vector")
    p.add_argument("--osqueryd", default=os.getenv("LOGFORGE_OSQUERYD_BIN") or shutil.which("osqueryd") or "osqueryd")
    sub = p.add_subparsers(dest="command", required=True)
    e = sub.add_parser("enroll")
    e.add_argument("--url", required=True)
    e.add_argument("--token", default=os.getenv("LOGFORGE_ENROLLMENT_TOKEN"))
    e.add_argument("--label", action="append", default=[], help="key=value (repeatable)")
    sub.add_parser("run")
    sub.add_parser("status")
    a = p.parse_args(argv)
    sup = Supervisor(a.state_dir, a.vector, osqueryd=a.osqueryd)
    if a.command == "enroll":
        if not a.token:
            raise SystemExit("--token (or LOGFORGE_ENROLLMENT_TOKEN) is required")
        labels = dict(item.split("=", 1) for item in a.label if "=" in item)
        state = sup.enroll(a.url, a.token, labels)
        print(f"enrolled as {state['collector_id']} in group {state['group']}")
        return 0
    if a.command == "status":
        state = sup.state()
        print(json.dumps({k: v for k, v in state.items() if k != "key"}, indent=2))
        return 0 if state.get("key") else 1
    return sup.run()


if __name__ == "__main__":
    sys.exit(main())
