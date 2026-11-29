# Collector fleet

The **Logforge Collector** is Vector (the log shipper), run by a small
supervisor that Logforge manages. In **Settings → Fleet**, or under
`/v1/fleet`, you enroll collectors, give each group of them a configuration,
and see every collector's health, version and whether it runs its group's
current configuration.

![Settings → Fleet](images/fleet.png)

## How it works

1. **Enrollment token.** An admin creates one for a group
   (`POST /v1/fleet/enrollment-tokens`, `settings:write`). It is shown once,
   lasts 7 days by default (up to 365), and any number of hosts can use it
   until it expires or is revoked. Revoking it stops new enrollments only;
   collectors already enrolled keep working.
2. **Enroll.** The supervisor calls `POST /v1/fleet/agent/enroll` with the
   token and the host's name, OS, architecture and labels. It gets back its
   own **collector key** (`lfcol_...`), which is shown once and stored only as a hash.
3. **Heartbeat.** Every 30 seconds the supervisor reports:
   - the agent and supervisor versions;
   - the hash of the configuration it runs;
   - its status, last error, restarts and events sent.
   
   When the group's configuration differs from what it runs, the response
   carries the new one.
4. **Logs.** Vector sends to `POST /v1/fleet/agent/logs` with the collector
   key. The body can be a JSON array, `{"logs": [...]}` or newline-delimited
   JSON, gzip allowed, at most 10,000 events and 20 MB. The events are queued
   exactly like a [pull connector](connectors.md)'s: pipelines, detection,
   storage and the ingest meter. Each event carries `attrs.collector_id`.
5. **Revoke.** `DELETE /v1/fleet/collectors/{id}`: the key stops working on
   every API replica within 30 seconds (each replica caches key lookups for
   that long), and the supervisor stops Vector.

**What a collector key can do.** It is not an API key and has no role. It
works only on `/v1/fleet/agent/heartbeat` and `/v1/fleet/agent/logs`, and
only for its own tenant. Admin endpoints refuse it (401), so a stolen key
can send logs and nothing else. A collector holds no other secret.

## Installing a collector

The supervisor is `packages/collector/logforge_collector.py`: one file,
Python 3.8+ standard library only. On a Linux host with
[Vector](https://vector.dev/docs/setup/installation/) installed:

```bash
sudo LOGFORGE_URL=https://logforge.example.com LOGFORGE_ENROLLMENT_TOKEN=<token from Settings -> Fleet> sh packages/collector/install.sh
```

That installs `/usr/local/bin/logforge-collector`, enrolls the host, and
starts the `logforge-collector` systemd unit. By hand:

```bash
logforge-collector enroll --url https://logforge.example.com --token <enrollment token> --label dc=fra
```

```bash
logforge-collector run
```

```bash
logforge-collector status
```

What the supervisor does:

- **State.** The collector key and Vector's configuration live in
  `--state-dir` (default `/var/lib/logforge-collector`). The state file is
  mode 600.
- **Vector's checkpoints.** Unless a configuration sets `data_dir`, Vector's
  record of what it has read is kept under the state directory too, so a
  restart doesn't re-send files.
- **New configurations.** Each one is checked with `vector validate` before
  Vector is restarted on it. If Vector rejects it, the running configuration
  stays, and the error goes to Logforge with the next heartbeat.
- **Crashes.** A Vector that exits on its own is restarted with back-off (1
  second doubling to 5 minutes). Its restarts and last log lines are reported.
- **Logforge unreachable.** Vector keeps running, and Vector's own sink
  retries the logs it couldn't send.
- **Revoked.** The supervisor stops Vector, forgets the key and exits with
  code 3. The systemd unit doesn't restart it; enroll again to bring it back.

## Health and configuration state

| `health` | Meaning |
|---|---|
| `online` | a heartbeat in the last 90 seconds |
| `stale` | the last one 90 seconds to 15 minutes ago |
| `offline` | none for 15 minutes |
| `never_seen` | enrolled, no heartbeat yet |

| `config.state` | Meaning |
|---|---|
| `current` | it runs its group's configuration |
| `pending` | a newer one is waiting for its next heartbeat |
| `failed` | Vector rejected the new configuration. The supervisor kept running the previous one and reports Vector's error in `error`. |

## Configuration

Each group either has its own configuration (`PUT /v1/fleet/configs/{group}`,
Vector TOML, at most 256 KB) or gets the built-in default
(`apps/api/fleet/default_config.toml`). The default reads:

- `/var/log/auth.log` and `/var/log/secure`, as service `auth`;
- syslog and messages, as service `syslog`;
- the audit log, as service `auditd`.

So the `linux` [content pack](packs.md) parses them.

A configuration sends to Logforge through two variables the supervisor
sets: `${LOGFORGE_ENDPOINT}` and `${LOGFORGE_COLLECTOR_KEY}`. Saving one that
doesn't use the key gives a warning; TOML that doesn't parse is refused.
`DELETE /v1/fleet/configs/{group}` goes back to the default.

Moving a collector to another group (`PATCH /v1/fleet/collectors/{id}`,
`{"group": "db"}`) gives it that group's configuration at its next heartbeat.

## Tested

`apps/ui/tests/34-fleet.spec.ts` covers the page end to end: an admin
creates a token, a collector enrolls with it and heartbeats through the
real API, and the page shows it online and current. A new group
configuration then shows as pending until the next heartbeat, and revoking
the collector removes it and makes its key stop working.

`tests/test_fleet_live.py` runs against ClickHouse (it also runs in CI) and
covers:

- enrolling, with bad and revoked tokens refused;
- the default configuration pushed, then not sent again once it runs;
- a new group configuration shown as pending, then pushed;
- a rejected configuration reported as failed;
- logs as an array, as NDJSON and gzipped, queued for the collector's tenant;
- tenant isolation;
- moving a collector between groups;
- revocation, and the 30-second cache on another replica.

`tests/test_collector_supervisor.py` checks the supervisor against a fake
fleet API and a fake Vector:

- enrolling, with the state file kept private;
- applying a pushed configuration;
- keeping the old one when Vector rejects the new one, and reporting the error;
- restarting a crashed Vector and reporting it;
- stopping when revoked.

End to end, it runs with a real Vector against the running stack: a group
configuration pushed from Logforge made Vector ship a file, and all 20 lines
were searchable. The collector then showed `online` and `current`, and
revoking it stopped Vector. CI runs this with Vector 0.43.1.

Against the running stack, a collector enrolled, heartbeated, and its five
events were searchable. Its key was refused on the admin API, and its logs
were refused once it was revoked.
