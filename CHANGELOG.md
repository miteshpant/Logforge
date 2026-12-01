# Changelog

All notable changes, per release. Versions follow [semantic
versioning](https://semver.org/); see [docs/releases.md](docs/releases.md)
for what that means before 1.0, which versions are supported, and how to
upgrade.

## [Unreleased]

### Changed

- **Ingest speed**: one tenant on one 4-vCPU host now goes through storage and
  detection at 1,869 events/s (was 622/s): rules an event can't match for
  lack of fields are skipped (identical matches on every shipped rule and
  event), field names are mapped once, alert logs converted once per batch,
  ClickHouse write clients pooled, and session activity written at most
  every 5 minutes instead of a mutation per request
  ([benchmarks](docs/benchmarks/README.md#ingest-speed-2026-11-30)).
- **Detection on Windows events**: every required selection's equalities are
  indexed, and required suffixes, prefixes and substrings are checked before a
  rule is evaluated; the index is cached per set of detections. 500 Windows
  events x 1,924 rules: 2.33 -> 1.03 s, identical matches. One tenant now
  goes through detection at 2,045 events/s on one worker (2,220/s spread over
  two). Alert rule state is written once a minute for quiet evaluations; the
  storage-quota job no longer scans the log table.
- **Windows ingest benchmark**: `ingest_bench.py --events windows
  --install-pack` sends raw Windows events through the windows pack's
  pipeline and rules (828 events/s through detection on one worker). A
  tenant's rule list is kept for 5 s (`LOGFORGE_SIGMA_RULES_LOCAL_TTL_S`) and
  prepared once.

### Fixed

- **Log batches with a null field were lost**: a pipeline that sets a field to
  null (the windows pack's `src_ip` for events without an IP) failed the whole
  batch's insert, and the batch was skipped after its retries. Null fields are
  written as empty values, and a message skipped after its retry budget is
  kept in `$LOGFORGE_DLQ_DIR/skipped/`.

### Added

- **Separate ingest workers** (`LOGFORGE_ROLE=api|worker|all`): an
  `ingest-worker` service in compose and a worker Deployment in Helm
  (`worker.*`); the API only queues ingest. On one 4-vCPU host the API
  accepts 3,490 events/s with no failed request (was 284/s, with failures);
  one tenant's events go through storage and detection at 591/s (was 188/s).
- **Query isolation per organization**: concurrent queries limited by plan
  across API replicas (a 10 s queue, then 429 with Retry-After), a memory
  limit per query, and `GET /v1/query/running` / `DELETE
  /v1/query/running/{id}` to list and cancel; a Cancel button on the search
  page.
- **Promoted attributes**: `attrs.outcome`, `duration_ms`, `uri`,
  `country`, `method`, `bytes`, `user_agent` and `query` stored as columns
  (migration 044) and read by queries automatically, with the same answers;
  2.5–10× faster at 100 M events. Back-fill older events with
  `scripts/materialize_promoted_attrs.py`.
- **Helm on kind in CI**: install, ingest and query back, then a rolling
  upgrade under traffic with no acknowledged event lost; workers restart
  when their Kafka consumer stalls (`/health/consumers`).
- **Content packs** `entra` (Microsoft Entra ID: role grants, app credentials,
  consent, risky and legacy-auth sign-ins) and `github` (2FA requirement off,
  branch protection removed, repos made public or deleted, owners granted).
- **Syslog receiver** (`python -m syslog_receiver`, compose profile `syslog`,
  Helm `syslog.enabled`): RFC 3164/5424 over UDP, TCP and TLS, posted with an
  ingest key.
- **Pull connectors** (migration 045, `/v1/connectors`, Settings →
  Connectors): Okta System Log, Microsoft Entra ID (sign-ins, directory
  audits), Google Workspace (login, admin …), AWS CloudTrail (S3), GitHub audit log and any JSON
  API, polled
  on a schedule with checkpoints, back-off and health; secrets sealed and
  write-only; private addresses refused.

### Fixed

- RFC 5424 structured data was cut at its first space, losing it and part
  of the message; it's parsed properly now (`attrs.sd`).

- Helm: a first install with chart-managed secrets hung (the migrations
  hook read a Secret Helm hadn't created yet).

- Detection rebuilt every rule and re-parsed every condition for each
  event (147,500 times per 500-event batch with 311 rules): now once per
  batch, 1.98 → 0.46 s per batch.
- The ingest worker's ClickHouse inserts blocked its event loop: now in a
  thread, so detection keeps up with storage.
- Kafka partitions were chosen with Python's per-process salted `hash()`:
  each process sent a tenant's events to a different partition (and a
  restart moved them), splitting its correlation state across workers.
- Consumer-group timeouts sized for long batches (`LOGFORGE_KAFKA_*`): two
  or more workers no longer rebalance without end.

## [0.2.0] - unreleased

The first tagged release, and the first under the Business Source License
1.1 ([LICENSING.md](LICENSING.md)).

### License

- **Source-available under BSL 1.1**: free for evaluation and development,
  and in production up to 50 GB/day of ingest (30-day average) for one
  organization and one tenant; a commercial license beyond that; each version
  becomes Apache 2.0 four years after release. Code up to commit `b3d3fc0`
  stays under Apache 2.0.
- Contributions under a Contributor License Agreement ([CLA.md](CLA.md)).

### Added

- **Ingest metering and license status**: ingest per tenant and day
  (migration 043), the free-tier position and any commercial license on the
  admin home page (`GET /v1/admin/license`); signed, offline-verified license
  files (`scripts/license_tool.py`, Helm `license.existingSecret`). Nothing
  is ever stopped.
- **Admin console**: billing (bills across tenants, an idempotent monthly
  run, bill PDFs, feature rates), features by plan, support tickets
  (migration 042).
- **Support** page for tenant members, with answers delivered to the bell.
- **Compliance evidence report** for SOC 2 and ISO 27001.
- **Detection**: sequence `until` rules; correlations over alerts with a
  shipped "3+ techniques on one host" rule.
- **Cases**: @mention and assignment notifications (migration 041), SLA
  targets per tenant (039), merge and split in the UI, create a case from the
  SIEM dashboard and Centrum.
- **Playbooks**: conditional steps, parallel groups, 400-day run history
  (040).
- **Access**: MFA (035), data scopes for traces, metrics and alerts, field
  masking (037); Centrum shows each role only what it can read.
- **Exactly-once log storage** (038), per-tick scheduler leases across
  replicas, Unicode PDFs, metric unit conversion.
- A single version across the API, UIs and Helm chart, on `/health`.

### Changed

- Next.js 15.5 and React 19 for both UIs.
- `POST /v1/query/advanced` needs `logs:read`; `/v1/stream/alerts` needs
  `alerts:read`, `/v1/stream/security` `security:read`.
- Legacy Enterprise RBAC, OIDC-config, MFA-setup and integrations routes
  answer 410 Gone, naming their successors.

### Fixed

- Cross-tenant tenant reads; concurrent ClickHouse session errors; lost
  quota increments; NLQ injection paths; the admin billing helpers that called
  routes that didn't exist; a merge picker that hid its button.

Everything before this release, Phases 0 to 14 of the
[platform roadmap](docs/PLATFORM_ROADMAP.md), is described there.
