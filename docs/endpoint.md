# Endpoint visibility

For customers without an EDR, and as deeper context for those with one,
Logforge works with the open endpoint tools rather than shipping a sensor of
its own. Each tool has a [pack](packs.md): a parser to the
[OCSF schema](schema.md), rules with fixtures, a saved search and a
dashboard. Where the tool needs a configuration, the pack ships one.

| Tool | Platforms | Pack | What the rules catch |
|---|---|---|---|
| **osquery** | Linux, macOS, Windows | `osquery` | programs run from /tmp, reverse shells, new SSH keys, new kernel modules, crontab downloads, new listening ports |
| **Sysmon** | Windows | `windows` | the pack's rules and 1,604 SigmaHQ Windows rules (115 on PowerShell script-block logs) |
| **Falco** | Linux hosts, Kubernetes nodes | `falco` | shells in containers, credential file reads, container escapes, Falco's critical alerts |
| **Tetragon** (eBPF) | Linux, Kubernetes | `tetragon` | programs run from writable directories in pods, downloads piped to a shell, credential file reads, namespace changes |
| **auditd** | Linux | `linux` | invalid-user probing, root shells through sudo, execution from temporary directories, reads of /etc/shadow |

## osquery

The pack reads osquery's results log, `osqueryd.results.log`, in both
differential and snapshot form. Its configuration,
`packages/packs/osquery/config/logforge.conf`, schedules what the rules read:
processes, listening ports, logged-in users, kernel modules, crontab and
authorized keys.

**Managed by the Logforge Collector.** A collector group can run osqueryd as
well as Vector:

```bash
curl -X PUT $API/v1/fleet/configs/linux-servers/osquery -H "Authorization: Bearer $TOKEN" \
  -H "X-Customer-ID: $TENANT" -d '{"use_pack_default": true}'
```

Or send your own configuration: `{"config": "<osquery.conf JSON>"}`. At its
next heartbeat each collector in the group:

1. checks the configuration with `osqueryd --config_check`; a rejected one
   leaves the running one alone, and the error shows on the collector in
   Fleet;
2. runs osqueryd with its database and results log under
   `/var/lib/logforge-collector/osquery/`, and restarts it if it crashes.

`DELETE /v1/fleet/configs/{group}/osquery` stops osqueryd on the group.
Ship the results log with the group's Vector configuration: add a file source
for `/var/lib/logforge-collector/osquery/log/osqueryd.results.log` with
service `osquery`. Install osqueryd from osquery's packages; the collector
finds it on `PATH`, or set `--osqueryd` / `LOGFORGE_OSQUERYD_BIN`.

## Sysmon

The Windows pack parses Sysmon (Winlogbeat or NXLog JSON, or the native
[Windows Event Forwarding receiver](wef.md)).
`packages/packs/windows/config/sysmon-logforge.xml` is a Sysmon configuration
that records what the rules read. It keeps:

- every process creation, with hashes;
- network connections, without the chattiest system processes;
- LSASS access;
- remote threads;
- the image loads credential dumpers use;
- drops in startup and temp paths;
- registry persistence and security settings;
- DNS.

```text
sysmon64.exe -accepteula -i sysmon-logforge.xml
```

## Falco

Run Falco with `json_output: true` and ship its file output, or point
Falcosidekick's webhook at Logforge, with service `falco`. Every Falco alert
becomes an OCSF Detection Finding (class 2004) carrying Falco's rule,
priority and tags, the process, and the container and pod. The pack's rules
raise the most important ones as Logforge alerts.

## Tetragon

Ship Tetragon's export file (`export-filename`) with service `tetragon`, and
apply `packages/packs/tetragon/config/logforge-tracing-policy.yaml`. That
policy probes reads of credential files and outbound TCP connections outside
the private ranges. Executions map to OCSF Process Activity, file probes to
File System Activity, and connections to Network Activity, each with its pod,
container and image.

## Response

Containment goes through [response actions](response.md):

- the commercial EDRs (CrowdStrike, Defender for Endpoint, SentinelOne);
- the network (firewall block lists, Zscaler, Cloudflare);
- Velociraptor, below, for hosts with only open tools.

## Velociraptor

For hosts with only open tools, containment and collection go through
Velociraptor's server API, which is gRPC with mutual TLS.

1. On the Velociraptor server, create an API client for Logforge:
   `velociraptor --config server.config.yaml config api_client --name logforge --role investigator,api logforge.yaml`.
2. Add a `velociraptor` integration in Logforge, with that file's contents as
   its one secret (`api_config_yaml`) and an optional `org_id`.

| Operation | What it runs | Undo |
|---|---|---|
| `quarantine_host` | `Windows.Remediation.Quarantine`, `Linux.Remediation.Quarantine` or `MacOS.Remediation.Quarantine`, by the client's OS | `release_host` |
| `release_host` | the same artifact with `RemovePolicy=Y` | `quarantine_host` |
| `collect_triage` | `params.artifact` with `params.parameters`, by default a triage collection for the OS | none; it changes nothing |

The target is the host name, looked up with `clients(search="host:...")`. A
name that matches several clients is refused. A dry run looks the host up and
names the artifact it would run. Host names and parameters reach VQL as
environment variables, never spliced into the query text. The quarantine
artifacts keep the host connected to the Velociraptor server, so it can be
released. As with every response action, the
[guardrails](response.md#guardrails) and the audit apply.

**UC2 with only open tools.** The playbook library's UC2 (ransomware
precursors) accepts Velociraptor as its `edr`. It also triggers on Sysmon's
`windows-lsass-access` and on Tetragon's and Falco's credential-file reads.
`tests/test_playbook_library.py` runs it end to end:

1. a Sysmon sample, and a Tetragon sample, go through their packs' pipelines
   and rules;
2. the playbook matches the alert, waits for approval, then quarantines the
   host;
3. the quarantine goes to a gRPC server that speaks Velociraptor's own API
   definition (`pyvelociraptor`).

**Not yet:** a run against a real Velociraptor server and real Windows and
Linux hosts in a CI lab, which is the plan's exit criterion. Running the
Velociraptor binary wasn't permitted in this development environment.
