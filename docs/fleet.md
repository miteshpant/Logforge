# Collector fleet

The **Logforge Collector** is Vector (the log shipper), run by a small
supervisor that Logforge manages. In **Settings → Fleet**, or under
`/v1/fleet`, you enroll collectors, give each group of them a configuration,
and see every collector's health, version and whether it runs its group's
current configuration.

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

Against the running stack, a collector enrolled, heartbeated, and its five
events were searchable. Its key was refused on the admin API, and its logs
were refused once it was revoked.
