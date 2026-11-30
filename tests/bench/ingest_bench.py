#!/usr/bin/env python3
"""
Ingest throughput with concurrent shippers (Phase 12): events per second
accepted by POST /v1/ingest/logs/batch, and stored in ClickHouse, through a
load balancer in front of the API replicas (the HA compose by default).

Each writer sends batches back to back (as Vector or Fluent Bit do); the
benchmark then waits until every accepted event is in ClickHouse, so
"stored per second" covers the whole path: API -> Redpanda -> consumer ->
ClickHouse (replicated).

    LOGFORGE_API_URL=http://localhost:7180 python tests/bench/ingest_bench.py --writers 8 --seconds 60

--events windows sends raw Windows events instead of web access lines, as a collector would (service windows, the
record as JSON in msg, parsed by the windows pack's pipeline): mostly routine activity (logons, process creation
by common programs, Sysmon process / network / file events, in the nxlog and Winlogbeat shapes the pack reads) and,
with probability --attack-ratio (default 0.01), one of the pack's ~1,600 raw attack records (each fires a rule).
With --install-pack the benchmark tenant gets the windows pack first (pipeline and ~1,600 rules), so events go
through the pipeline and the full rule set, the heaviest case for the worker.
"""

import argparse
import json
import os
import sys
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
os.environ.setdefault("LOGFORGE_API_URL", "http://localhost:7180")
sys.path.insert(0, str(REPO / "scripts"))
from bootstrap_demo import admin_token, tenant_id  # noqa: E402

API = os.environ["LOGFORGE_API_URL"].rstrip("/")
CLICKHOUSE = os.getenv("LOGFORGE_HA_CLICKHOUSE", "http://localhost:8180")


def clickhouse(sql):
    req = urllib.request.Request(CLICKHOUSE + "/?database=logforge", data=sql.encode(), method="POST",
                                 headers={"X-ClickHouse-User": "logforge", "X-ClickHouse-Key": "logforge123"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode().strip()


class WindowsEvents:
    """Raw Windows records (JSON, as nxlog or Winlogbeat ship them) for the windows pack's pipeline."""

    PROGRAMS = [
        ("C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe", '"chrome.exe" --type=renderer --lang=en-US'),
        ("C:\\Program Files\\Microsoft Office\\root\\Office16\\OUTLOOK.EXE", '"OUTLOOK.EXE" /recycle'),
        ("C:\\Windows\\explorer.exe", "C:\\Windows\\Explorer.EXE"),
        ("C:\\Windows\\System32\\svchost.exe", "C:\\Windows\\system32\\svchost.exe -k netsvcs -p -s Schedule"),
        ("C:\\Program Files\\Microsoft VS Code\\Code.exe", '"Code.exe" --unity-launch'),
        ("C:\\Windows\\System32\\notepad.exe", '"notepad.exe" C:\\Users\\u1\\Documents\\notes.txt'),
        ("C:\\Program Files\\Microsoft\\Teams\\ms-teams.exe", '"ms-teams.exe" --system-initiated'),
        ("C:\\Windows\\System32\\taskhostw.exe", "taskhostw.exe Install $(Arg0)"),
    ]

    def __init__(self, attacks):
        self.attacks = attacks

    def line(self, n: int, attack_ratio: float) -> tuple:
        """(service, raw record) for event number `n`."""
        if self.attacks and (n * 2654435761 % 10_000) < attack_ratio * 10_000:
            return self.attacks[n % len(self.attacks)]
        return "windows", self._routine(n)

    def _routine(self, n: int) -> str:
        kind, host, user = n % 5, f"WS{n % 300:03d}", f"user{n % 977}"
        image, cmd = self.PROGRAMS[n % len(self.PROGRAMS)]
        when = datetime.now(timezone.utc)
        nx = {"EventTime": when.strftime("%Y-%m-%d %H:%M:%S"), "Hostname": host, "Channel": "Security",
              "SourceName": "Microsoft-Windows-Security-Auditing"}
        if kind == 0:  # logon
            return json.dumps(dict(nx, EventID=4624, TargetUserName=user, TargetDomainName="ACME",
                                   LogonType=[2, 3, 10, 11][n % 4], IpAddress=f"10.{n % 7}.{n % 250}.{n % 199 + 1}",
                                   LogonProcessName="User32", AuthenticationPackageName="Negotiate"))
        if kind == 1:  # process creation (Security 4688)
            return json.dumps(dict(nx, EventID=4688, SubjectUserName=user, NewProcessName=image, CommandLine=cmd,
                                   ParentProcessName="C:\\Windows\\explorer.exe"))
        data = {"UtcTime": when.strftime("%Y-%m-%d %H:%M:%S.000"), "ProcessGuid": f"{{0a1b2c3d-0000-0000-0000-{n:012d}}}",
                "ProcessId": str(1000 + n % 30000), "Image": image, "User": f"ACME\\{user}"}
        if kind == 2:  # Sysmon 1: process create
            event_id = "1"
            data.update(CommandLine=cmd, ParentImage="C:\\Windows\\explorer.exe", ParentCommandLine="C:\\Windows\\Explorer.EXE",
                        IntegrityLevel="Medium", Hashes=f"SHA256={n:064x}")
        elif kind == 3:  # Sysmon 3: network connection
            event_id = "3"
            data.update(Protocol="tcp", DestinationIp=f"142.250.{n % 250}.{n % 199 + 1}", DestinationPort="443",
                        DestinationHostname="www.example.com", SourceIp=f"10.{n % 7}.{n % 250}.{n % 199 + 1}")
        else:  # Sysmon 11: file create
            event_id = "11"
            data.update(TargetFilename=f"C:\\Users\\{user}\\AppData\\Local\\Temp\\tmp{n % 100000}.tmp")
        return json.dumps({"@timestamp": when.isoformat(), "message": "Sysmon event", "host": {"name": host.lower()},
                           "winlog": {"channel": "Microsoft-Windows-Sysmon/Operational", "computer_name": host,
                                      "event_id": event_id, "provider_name": "Microsoft-Windows-Sysmon",
                                      "event_data": data}})


def windows_events() -> "WindowsEvents":
    """Routine raw Windows records, and the windows pack's raw attack records (fixtures.raw of its rules)."""
    import yaml

    attacks = []
    for path in sorted((REPO / "packages" / "packs" / "windows" / "rules").glob("*.yml")):
        for doc in yaml.safe_load_all(path.read_text()):
            raw = ((doc or {}).get("fixtures") or {}).get("raw") if isinstance(doc, dict) else None
            if isinstance(raw, dict) and raw.get("service") and raw.get("line"):
                attacks.append((str(raw["service"]), raw["line"]))  # windows (nxlog) or winlogbeat (Sysmon)
    if not attacks:
        raise SystemExit("no raw Windows records found in packages/packs/windows/rules")
    return WindowsEvents(attacks)


def ensure_pack(token: str, tenant: str, pack_id: str) -> None:
    """Install `pack_id` on the tenant unless it already is (POST /v1/packs/{id}/install)."""
    headers = {"Authorization": f"Bearer {token}", "X-Customer-ID": tenant, "Content-Type": "application/json"}
    with urllib.request.urlopen(urllib.request.Request(f"{API}/v1/packs/{pack_id}", headers=headers),
                                timeout=60) as r:
        if json.loads(r.read()).get("installed"):
            return
    req = urllib.request.Request(f"{API}/v1/packs/{pack_id}/install", data=b"{}", method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=600) as r:
        installed = json.loads(r.read()).get("installed") or {}
    print(f"installed pack {pack_id} {installed.get('version', '')}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--writers", type=int, default=8)
    parser.add_argument("--batch", type=int, default=500)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--api-replicas", type=int, default=2, help="for the report")
    parser.add_argument("--out", default=str(REPO / "docs" / "benchmarks" / "2026-11-20-ingest-ha.json"))
    parser.add_argument("--events", choices=["web", "windows"], default="web",
                        help="web access lines (default) or Windows events (the windows pack's fixtures)")
    parser.add_argument("--attack-ratio", type=float, default=0.01,
                        help="--events windows: share of events that are attack records (each fires a rule)")
    parser.add_argument("--install-pack", action="store_true",
                        help="install the pack for --events windows on the benchmark tenant first, if it isn't")
    args = parser.parse_args()
    token = admin_token()
    tenant = tenant_id(token)
    samples = windows_events() if args.events == "windows" else None
    if args.install_pack and args.events == "windows":
        ensure_pack(token, tenant, "windows")
    run = uuid.uuid4().hex[:10]
    accepted, failed, raw_bytes = [0], [0], [0]
    lock = threading.Lock()
    stop = time.time() + args.seconds

    def writer(w):
        n = 0
        while time.time() < stop:
            if samples:
                now = datetime.now(timezone.utc).isoformat()
                logs = []
                for i in range(args.batch):
                    service, line = samples.line(w * 1_000_003 + n + i, args.attack_ratio)
                    logs.append({"ts": now, "service": service, "level": "info", "msg": line,
                                 "attrs": {"bench_run": run}})
            else:
                logs = [{"ts": datetime.now(timezone.utc).isoformat(), "service": f"bench-{i % 12}", "level": "info",
                         "host": f"host-{w}", "msg": f"GET /api/orders/{n + i} 200 {12 + i % 300}ms user=u{i % 977}",
                         "attrs": {"bench_run": run, "path": "/api/orders", "status": 200}} for i in range(args.batch)]
            body = json.dumps({"logs": logs}).encode()
            req = urllib.request.Request(API + "/v1/ingest/logs/batch", data=body, method="POST", headers={
                "Content-Type": "application/json", "Authorization": f"Bearer {token}", "X-Customer-ID": tenant})
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    ok = 200 <= r.status < 300
            except Exception:
                ok = False
            with lock:
                if ok:
                    accepted[0] += args.batch
                    raw_bytes[0] += len(body)
                else:
                    failed[0] += 1
            n += args.batch

    began = time.time()
    threads = [threading.Thread(target=writer, args=(w,)) for w in range(args.writers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    sent_s = time.time() - began
    stored = 0
    while time.time() - began < sent_s + 600:
        stored = int(clickhouse(f"SELECT count() FROM logs_raw_mt WHERE customer_id = '{tenant}' "
                                f"AND JSONExtractString(attrs, 'bench_run') = '{run}'") or 0)
        if stored >= accepted[0]:
            break
        time.sleep(2)
    stored_s = time.time() - began
    report = {"events": args.events, "writers": args.writers, "batch": args.batch, "api_replicas": args.api_replicas,
              "seconds_sending": round(sent_s, 1), "accepted_events": accepted[0], "failed_requests": failed[0],
              "accepted_per_second": round(accepted[0] / sent_s), "request_bytes": raw_bytes[0],
              "stored_events": stored, "seconds_until_stored": round(stored_s, 1),
              "stored_per_second": round(stored / stored_s), "machine": f"{os.cpu_count()} vCPUs, every service "
                                                                         "on one host"}
    print(json.dumps(report, indent=2))
    Path(args.out).write_text(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
