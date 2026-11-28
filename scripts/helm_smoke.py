#!/usr/bin/env python3
"""
End-to-end checks for a Logforge installed with Helm (enterprise plan 1.3,
.github/workflows/helm-kind.yml). Standard library only, so it runs in the
API image inside the cluster.

    python scripts/helm_smoke.py smoke             # bootstrap, ingest, query back
    python scripts/helm_smoke.py traffic --seconds 300 --until-file /tmp/stop

`smoke` bootstraps the stack (scripts/bootstrap_demo.py), ingests a batch
with a unique marker and waits until a LogforgeQL query returns all of it,
which needs the API, Redpanda, an ingest worker and ClickHouse to work
together. `traffic` keeps checking /health and ingesting one event every
half second until stopped, then checks every acknowledged event is stored:
run during `helm upgrade` to show a rolling upgrade loses nothing.
Exit status 0 only if everything held.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

API = os.getenv("LOGFORGE_API_URL", "http://localhost:7080").rstrip("/")
EMAIL = os.getenv("DEMO_USER_EMAIL", "dana@acme.example")
PASSWORD = os.getenv("DEMO_USER_PASSWORD", "Acme-Demo-Pass-123!")


def call(method, path, body=None, token=None, tenant=None, timeout=15):
    req = urllib.request.Request(f"{API}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if tenant:
        req.add_header("X-Customer-ID", tenant)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")[:300]
    except (urllib.error.URLError, OSError) as e:
        return 0, str(e)


def wait_healthy(seconds=300):
    deadline = time.time() + seconds
    while time.time() < deadline:
        status, _ = call("GET", "/health", timeout=5)
        if status == 200:
            return
        time.sleep(2)
    sys.exit(f"API not healthy after {seconds} s")


def session():
    """Bootstrap (idempotent; prints the tenant id) and log in as its user."""
    out = subprocess.run([sys.executable, str(Path(__file__).with_name("bootstrap_demo.py"))], check=True,
                         env={**os.environ, "LOGFORGE_API_URL": API}, capture_output=True, text=True)
    tenant = out.stdout.strip().splitlines()[-1]
    status, body = call("POST", "/v1/auth/login", {"email": EMAIL, "password": PASSWORD})
    if status != 200:
        sys.exit(f"login failed: {status} {body}")
    return body["access_token"], tenant


def count(token, tenant, marker):
    status, body = call("POST", "/v1/query/logql", {
        "query": f'| where msg = "{marker}" or service = "{marker}" | stats count() as n', "since": "1h"},
        token=token, tenant=tenant, timeout=60)
    return (body.get("logs") or [{}])[0].get("n", 0) if status == 200 else None


def smoke() -> int:
    wait_healthy()
    token, tenant = session()
    marker = f"helm-smoke-{uuid.uuid4().hex[:10]}"
    logs = [{"service": marker, "level": "info", "msg": f"smoke {i}", "host": "kind"} for i in range(50)]
    status, body = call("POST", "/v1/ingest/logs/batch", {"logs": logs}, token=token, tenant=tenant)
    if status not in (200, 202):
        sys.exit(f"ingest failed: {status} {body}")
    began = time.time()
    while time.time() - began < 180:
        n = count(token, tenant, marker)
        if n == 50:
            print(f"smoke: 50 events ingested and queried back in {time.time() - began:.1f} s")
            status, running = call("GET", "/v1/query/running", token=token, tenant=tenant)
            if status != 200:
                sys.exit(f"query isolation endpoint failed: {status} {running}")
            return 0
        time.sleep(2)
    sys.exit(f"only {n} of 50 events searchable after 180 s")


def traffic(seconds: float, until_file: str) -> int:
    wait_healthy()
    token, tenant = session()
    marker = f"helm-traffic-{uuid.uuid4().hex[:10]}"
    sent = health_fail = ingest_fail = 0
    began = time.time()
    while time.time() - began < seconds and not (until_file and os.path.exists(until_file)):
        status, _ = call("GET", "/health", timeout=5)
        health_fail += status != 200
        status, _ = call("POST", "/v1/ingest/logs/batch",
                         {"logs": [{"service": marker, "level": "info", "msg": f"t{sent}", "host": "kind"}]},
                         token=token, tenant=tenant, timeout=10)
        if status in (200, 202):
            sent += 1
        else:
            ingest_fail += 1
        time.sleep(0.5)
    deadline = time.time() + 180
    stored = 0
    while time.time() < deadline:
        stored = count(token, tenant, marker) or 0
        if stored >= sent:
            break
        time.sleep(3)
    report = {"seconds": round(time.time() - began), "acknowledged": sent, "stored": stored,
              "failed_health_checks": health_fail, "failed_ingest_requests": ingest_fail}
    print(json.dumps(report))
    return 0 if stored >= sent and sent > 0 else 1


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["smoke", "traffic"])
    p.add_argument("--seconds", type=float, default=300)
    p.add_argument("--until-file", default="")
    a = p.parse_args()
    return smoke() if a.mode == "smoke" else traffic(a.seconds, a.until_file)


if __name__ == "__main__":
    sys.exit(main())
