# Enterprise plan

How Logforge goes from a well-tested single-maintainer platform to an
enterprise security product that solves real security operations problems,
at a price the large vendors can't match.

This is a plan, not a promise. Every phase ends with **exit criteria that are
measured**, the same way the [benchmarks](./benchmarks/README.md) and
evaluations are today: if a number isn't met, the phase isn't done, and the
docs say so. Short, claimable tasks stay in the [roadmap](./ROADMAP.md); this
document is the direction they add up to.

## Contents

- [Where Logforge stands](#where-logforge-stands)
- [Where it competes, and where it doesn't](#where-it-competes-and-where-it-doesnt)
- [The use cases it has to solve](#the-use-cases-it-has-to-solve)
- [Principles](#principles)
- [Phase 0: Foundations for a commercial product](#phase-0-foundations-for-a-commercial-product)
- [Phase 1: Scale](#phase-1-scale)
- [Phase 2: Data coverage](#phase-2-data-coverage)
- [Phase 3: Detection at enterprise quality](#phase-3-detection-at-enterprise-quality)
- [Phase 4: Response that acts](#phase-4-response-that-acts)
- [Phase 5: The AI SOC analyst](#phase-5-the-ai-soc-analyst)
- [Phase 6: Enterprise readiness](#phase-6-enterprise-readiness)
- [Phase 7: MSSP and multi-tenant at scale](#phase-7-mssp-and-multi-tenant-at-scale)
- [Phase 8: Endpoint visibility](#phase-8-endpoint-visibility)
- [Phase 9: Cloud and exposure context](#phase-9-cloud-and-exposure-context)
- [Running alongside: users, community, business](#running-alongside-users-community-business)
- [Timeline](#timeline)
- [Team](#team)
- [Measuring progress](#measuring-progress)
- [Risks](#risks)
- [What Logforge won't do](#what-logforge-wont-do)

## Where Logforge stands

Measured, from the [README](https://github.com/miteshpant/Logforge#at-a-glance)
and [benchmarks](./benchmarks/README.md) (one 4-vCPU VM unless noted):

| Area | Today | Enterprise bar |
|---|---|---|
| Ingest | 277 events/s on one API, 731/s accepted on two replicas; 37 s until searchable under load | 50,000+ events/s per ingest node, linear scale-out; seconds to searchable |
| Cost | 50 GB/day for a year modelled at $3,030/month, over its $2,000 target; compute (the API) is the cost | Under $0.10 per GB ingested, all in, at 1 TB/day |
| Query | p95 133–323 ms for counts at 100 M rows; single-pass questions on promoted attributes 0.9–3.6 s (were 2.2–16 s); 5 of 30 questions still over 5 s | Interactive (< 2 s p95) on 30 days of a 1 TB/day tenant |
| Detection | ~300 fixture-verified rules; correlation, sequences with `until`, alert correlation; backtests in 5–27 s over 100 M events | 1,500+ rules, measured coverage and false-positive rates on real customer data |
| Data sources | JSON, OTLP, syslog, CEF; packs for Linux, nginx/Apache, CloudTrail, VPC Flow, Okta, Google Workspace, Windows/Sysmon, Kubernetes | 100+ sources with parsers, OCSF mapping, content and pull connectors |
| Response | Playbooks with approvals; Slack, Teams, PagerDuty, Opsgenie, email, Jira, GitHub; containment only through your own webhook | Built-in containment for identity, cloud, EDR, firewall, email |
| AI | Copilot, triage, NL→query, rule drafting, all with rule-based fallbacks; 90% root cause found without a model | Evaluated with real models, measured auto-triage precision, air-gapped models |
| Enterprise | OIDC SSO, SCIM, MFA, custom roles, data scopes, field masking, audit, compliance evidence report | SAML, BYOK, FIPS, air-gapped, DR, SOC 2 Type II, pen-tested, 24/7 support |
| Scale-out | HA compose with chaos test (0 events lost); Helm chart rendered in CI | Helm on real clusters in CI, multi-AZ, ClickHouse 24+, documented RPO/RTO |
| People | One maintainer | A team of 8–15 (see [Team](#team)) |

The foundations are sound: ClickHouse with hot/warm/cold tiering, a real
detection engine with detection-as-code, cases, threat intel, pipelines, a
common schema (OCSF), multi-tenancy, honest tests. The gaps are scale, data
coverage, response actions, enterprise trust and people.

## Where it competes, and where it doesn't

| Vendor | Their core | Their SIEM/SOC product | Logforge's position |
|---|---|---|---|
| CrowdStrike | Endpoint sensor (prevention, EDR), threat intel, managed hunting | Falcon Next-Gen SIEM (LogScale) | **Compete** with the SIEM. **Ingest** Falcon telemetry rather than replace the sensor |
| Palo Alto Networks | Firewalls, SASE, Prisma Cloud | Cortex XSIAM, XSOAR | **Compete** with XSIAM/XSOAR. **Ingest** PAN-OS, Prisma and Cortex data |
| Zscaler | Cloud proxy (zero trust, SASE) | none comparable | **Not a competitor.** Ingest Zscaler NSS/ZIA/ZPA logs as a source |
| Wiz | Cloud posture (CNAPP) | none comparable | **Adjacent.** Phase 9 links posture findings to runtime detections; no plan to rebuild CNAPP |
| Splunk (Cisco), Microsoft Sentinel, Google SecOps, Elastic | SIEM | the same | **Direct competitors** |
| Wazuh, Graylog, Security Onion, OpenObserve | Open-source/source-available SIEM or logs | the same | **Direct competitors** in the free tier |

**The wedge:** be the SIEM and SOC platform that sits on top of everyone's
sensors. Large vendors charge per GB or per endpoint for their SIEM and push
their own sensors. Logforge:

1. **Costs nothing up to 50 GB/day in production**, and far less above it,
   because storage runs on ClickHouse and object storage, not on a per-GB
   pricing model ([licensing](https://github.com/miteshpant/Logforge/blob/main/LICENSING.md)).
2. **Reads the competitors' telemetry** (CrowdStrike FDR, Defender, PAN-OS,
   Zscaler NSS), so a customer can keep their sensors and move only the SIEM.
3. **Owns no lock-in**: customer data in open formats (ClickHouse, Parquet),
   detections as code (Sigma), content in git, self-hosted.
4. **Shows its work**: published benchmarks, fixture-gated rules, cited AI
   answers, honest limits.

The pitch to a CISO: *keep your EDR and firewall, replace the SIEM bill.*

## The use cases it has to solve

Each phase is judged against these. Every use case gets an **end-to-end
acceptance test** in CI: synthetic telemetry in, the right alert, case and
response out, timed.

| # | Use case | What "solved" means |
|---|---|---|
| UC1 | **Account takeover** (Okta, Entra ID, Google Workspace, M365) | MFA fatigue, impossible travel, session hijack and new-device logins detected; the user's sessions revoked and MFA reset after approval; under 5 minutes from first event to contained |
| UC2 | **Ransomware precursors on endpoints** (Sysmon, osquery, EDR feeds) | Discovery, credential dumping, shadow-copy deletion, mass encryption detected and chained into one case; host isolated through the customer's EDR after approval |
| UC3 | **Cloud control-plane abuse** (CloudTrail, Azure Activity, GCP audit) | Access-key misuse, privilege escalation, logging disabled, public bucket created; the key disabled and the change reverted after approval |
| UC4 | **Data exfiltration** (proxy, DNS, VPC Flow, SaaS audit) | Unusual volume per entity against its baseline, new destinations, mass downloads; blocked at the egress control |
| UC5 | **Privileged and insider misuse** | Admin actions outside baseline, access to sensitive data, disabled audit; risk score per entity with explanation |
| UC6 | **Compliance and audit** (PCI DSS, SOC 2, ISO 27001, HIPAA) | Retention per framework, evidence reports per control, immutable audit, legal holds, auditor read-only access |
| UC7 | **MSSP running many customers** | Hundreds of tenants, shared content with per-tenant overrides, cross-tenant hunting with permission, per-tenant billing |
| UC8 | **Incident root cause across security and operations** | One timeline joining logs, traces, metrics and security alerts for an outage or breach |
| UC9 | **Threat hunting over months of data** | Interactive queries over 90 days, hunts saved as detections, retro-hunts when new intel arrives |
| UC10 | **Exposure-aware triage** | An alert on a host shows its known vulnerabilities and cloud misconfigurations, and is prioritised by them |

## Principles

- **Measure, then claim.** Every capability ships with a test or benchmark;
  the docs state numbers, not adjectives.
- **The customer's data, the customer's formats.** No proprietary storage;
  everything exportable; no telemetry home without opt-in.
- **Detection as code.** Rules, pipelines, playbooks and dashboards live in
  git, are tested in CI and are reviewable.
- **Humans approve impact.** Anything that changes a customer's environment
  needs an approval, unless the customer explicitly automates it with
  guardrails.
- **Works without AI.** Every AI feature has a deterministic fallback and is
  evaluated before it's trusted.
- **Free tier stays useful.** A small security team must be able to run
  Logforge in production for free, for real.

## Phase 0: Foundations for a commercial product

**Goal:** make Logforge something a company can legally and operationally
adopt. **Duration:** 1–2 months. **Overlaps everything else.**

| Deliverable | Detail |
|---|---|
| License | Business Source License 1.1, free production up to 50 GB/day, one tenant, not as a service; Apache 2.0 after four years (**done** with this plan). Contributor License Agreement (**done**). Legal review of both by a lawyer |
| Free-tier visibility | Admin and tenant UI show 30-day average ingest against the 50 GB/day limit; a notice (never a shutdown) above it. No phone-home |
| Commercial license | A signed license file for paid deployments (organization, limits, expiry), checked offline; expiry warns for 30 days and never stops ingest or detection |
| Releases | Semantic versions, the first tagged release through the existing release workflow; signed images (cosign), SBOM per image, changelog, upgrade notes, supported-versions policy (current and previous minor) |
| Upgrades | Migrations tested from every supported version to the next in CI; rollback documented; zero-downtime rolling upgrade on Helm |
| Security of the product | `security.txt`, a disclosure policy with response times, a bug bounty (scope: the product), dependency and image scanning gates (already in CI) |
| Support | Community (GitHub Discussions), and a paid support process with severity levels and response times |
| Brand | Trademark for "Logforge" so forks can't trade on the name |

**Exit criteria:** a company's legal team can read LICENSING.md and know
what they may do; a release can be installed, upgraded and verified
(`cosign verify`) by someone who isn't the maintainer.

**Status (2026-11-28):**

| Deliverable | State |
|---|---|
| License, CLA | Done ([LICENSING.md](https://github.com/miteshpant/Logforge/blob/main/LICENSING.md), [CLA.md](https://github.com/miteshpant/Logforge/blob/main/CLA.md)). **Open:** legal review by a lawyer |
| Free-tier visibility | Done: ingest meter (decompressed bytes of successful ingest, per tenant and day), license status on the admin home page and `GET /v1/admin/license`, a daily log notice; never stops anything |
| Commercial license | Done: Ed25519-signed files verified offline, `scripts/license_tool.py`, Helm `license.existingSecret`. **Open:** the licensor generates the key pair offline and adds the public key to `apps/api/license_keys.py` |
| Releases | Done: one version (0.2.0) checked in CI, CHANGELOG, release notes from it, the migrations image built and signed, SBOMs; [releases and upgrades](releases.md). **Open:** pushing the first tag (`v0.2.0`) |
| Upgrades | Done: additive-migration policy enforced by a test; CI re-applies the schema to a migrated database. **Open:** an upgrade test from the previous release's images once there is one; a rolling-upgrade test on a cluster (Phase 1.3) |
| Security of the product | Done: [SECURITY.md](https://github.com/miteshpant/Logforge/blob/main/SECURITY.md) with response times, safe harbor, scope; `/.well-known/security.txt` on the API and both UIs. **Open:** a paid bug bounty |
| Support | Done: [SUPPORT.md](https://github.com/miteshpant/Logforge/blob/main/SUPPORT.md) (community, and commercial severities and response times). **Open:** enabling GitHub Discussions; a support inbox |
| Brand | Policy done ([TRADEMARKS.md](https://github.com/miteshpant/Logforge/blob/main/TRADEMARKS.md)). **Open:** registering the trademark |

## Phase 1: Scale

**Goal:** ingest and query at enterprise volume, at a cost per GB well under
the large vendors. **Duration:** months 1–5. **This is the critical path:
until it's done, nothing else matters to a large customer.**

### 1.1 Split ingest from the API

Today the API process parses, normalises, runs pipelines and detection, then
writes. Under load it is CPU-bound while ClickHouse idles.

- **Ingest gateway**: a thin, stateless HTTP/OTLP/syslog receiver that
  authenticates, applies quotas and writes raw batches to Redpanda. Nothing
  else.
- **Processing workers**: consume from Redpanda, run pipelines, OCSF
  mapping, enrichment and intel matching, write to ClickHouse in large
  batches. Horizontally scaled by partition; exactly-once storage already
  exists (insert deduplication tokens).
- **Detection workers**: a separate consumer group for streaming detection
  and correlation, with **correlation state shared across replicas**
  (partitioned by group key, checkpointed to Redis or ClickHouse) so it
  survives restarts.
- **Hot path in a faster language where it pays**: profile first; move the
  parser/normaliser inner loop to Rust (via PyO3) or to Vector transforms if
  profiling shows Python is the limit.

### 1.2 Storage and query

- **ClickHouse 24.x**: production-ready Replicated database, three Keepers,
  three Redpanda brokers in the HA reference.
- **Typed columns for hot attributes**: promote frequently queried `attrs`
  keys to materialized columns (or ClickHouse's JSON type), chosen from query
  statistics per tenant; the compiler reads them transparently. Target: the
  6–16 s JSON questions under 1 s.
- **Per-tenant hot/warm sizes** measured exactly, not estimated.
- **Query isolation**: per-tenant query concurrency and memory limits, a
  query queue, cancellation; one tenant can't slow another.
- **Search at 1 TB/day**: skip indexes, projections and rollups per source
  type; result caching (already versioned).

### 1.3 Deployment

- **Helm on real clusters in CI**: kind on every PR; EKS, GKE and AKS weekly.
- **Multi-AZ reference architecture** with documented RPO/RTO, and a DR
  drill (restore a region from object storage) run monthly.
- **Autoscaling** of gateways and workers on lag and CPU.

**Status (2026-11-28):**

| Deliverable | State |
|---|---|
| 1.1 Ingest gateway and processing workers | Done: `LOGFORGE_ROLE` (`api`, `worker`, `all`); compose runs an `ingest-worker` service, Helm a worker Deployment with a PDB and an optional autoscaler; consumer-group timeouts sized for long batches. Partitions chosen by Kafka's key partitioner (was a per-process salted hash). On one 4-vCPU host, one tenant: accepted 284 → 3,490 events/s with no failed request. Profiled: rules compiled once per batch (Sigma stage 1.98 → 0.46 s per 500 events) and ClickHouse inserts moved off the worker's event loop: **591 events/s through detection** (was 188), detection 5 s behind storage ([runs](benchmarks/README.md#worker-fixes-2026-11-28)). Shared correlation state done ([deployment](deployment.md)): a tenant in `LOGFORGE_SPREAD_TENANTS` is spread over partitions and its correlation state kept in Redis (optimistic transactions, no lost updates between workers; 0.55 ms per matching event). Ingest speed, profiled again under load ([run](benchmarks/README.md#ingest-speed-2026-11-30)): rules an event can't match for lack of fields are skipped (Sigma stage 1.4× on Windows events, 2.6× on network, 32× on web; identical matches on every shipped rule), per-event work done once, ClickHouse write clients pooled, no session mutation per request: **1,869 events/s through detection** on the same host (was 622). Round 2 ([#23](https://github.com/miteshpant/Logforge/issues/23)): all required selections and their suffixes, prefixes and substrings indexed (Windows Sigma stage 2.33 → 1.03 s per 500 events, identical matches), quiet rule state once a minute, no log scan for quotas: **2,045 events/s** on one worker, **2,220/s** for one tenant spread over two (workers at 45% / 29% of a core; ClickHouse and the API on the same 4 vCPUs set the pace); roughly 2,500–3,000 web events/s per worker core. Raw Windows events through the windows pack (pipeline, ~1,900 rules): 828 events/s on one worker, the worker the limit ([run](benchmarks/README.md#windows-events-end-to-end)); the benchmark also found and fixed batches lost on a null field. **Open:** numbers on dedicated nodes (50,000 events/s would need ~17–20 worker cores plus matching ClickHouse) |
| 1.2 Query isolation | Done: per-tenant concurrent-query slots across replicas (Redis) with a 10 s queue then 429, `max_memory_usage` per query by plan, `lf-<tenant>-<uuid>` query ids, list and cancel running queries (API and a Cancel button). **Open:** ClickHouse 24, per-tenant storage sizes, search at 1 TB/day |
| 1.2 Promoted attributes | Done: 8 hot `attrs` keys as MATERIALIZED columns (migration 044) defined as exactly the compiler's expression, read automatically; a backfill script. At 100 M rows, questions over 5 s: 14 → 5 of 30, attrs questions 2.5–10× faster ([run](benchmarks/README.md#promoted-attributes-at-100-m-rows-2026-11-28)). Follow-ups done ([run](benchmarks/README.md#the-slow-analyst-questions-at-100-m-rows-2026-11-29)): typed numeric columns (migration 065), promoted keys no longer pre-filtered on the JSON, `lookup` as a scalar `transform()` instead of a join; over 5 s: 2 → 0 of 30 (q14 10.1 → 1.6 s, q07 6.2 → 1.7 s). Which attrs keys queries read is recorded per tenant and day (migration 066, `field_usage.py`), and `scripts/promotion_candidates.py` ranks the unpromoted ones by query time and prints their migration. **Open:** promoting is still a reviewed schema change for every tenant (one shared table), not automatic per tenant |
| 1.3 Helm in CI | Done: every PR installs the chart on kind, ingests and queries back, then upgrades under traffic: 424/424 acknowledged events stored, 0 refused ingest requests ([run](https://github.com/miteshpant/Logforge/actions/runs/46203023471)). Found and fixed a chart bug (first installs hung). Workers restart when their consumer stalls. Follow-ups done ([deployment](deployment.md#autoscaling-on-consumer-lag)): workers scale on consumer lag (a KEDA ScaledObject), a multi-AZ reference (`values-multi-az.yaml`: zone spread, budgets), and a monthly disaster-recovery drill (RPO 72.8 s, RTO 39.3 s on a small database; [results](deployment.md#disaster-recovery)). **Open:** EKS/GKE/AKS runs, which need cloud accounts |

### Exit criteria

- 100,000 events/s sustained for 24 hours on a published hardware spec, with
  0 acknowledged events lost through a chaos run of node, broker and replica
  kills.
- Searchable within 10 s at p95 under that load.
- p95 < 2 s for the 30 analyst questions over 30 days of a 1 TB/day tenant.
- A published cost model at 50 GB, 500 GB and 5 TB/day, on dedicated nodes,
  with the bill reproduced on a real cloud account.

## Phase 2: Data coverage

**Goal:** the 100 sources enterprises actually have, mapped to OCSF, with
content. **Duration:** months 2–8.

### 2.1 Collection

- **Pull connectors framework**: polling APIs with checkpoints, back-off,
  rate limits, secrets sealed like integrations, per-connector health on a
  status page. Covers SaaS and cloud APIs that can't push.
- **Logforge Collector**: a supported distribution of the OpenTelemetry
  Collector (or Vector) with Logforge defaults, plus **fleet management**:
  enroll, push config, see health and version of every collector.
- **Receivers**: syslog (RFC 3164/5424, TLS), CEF, LEEF, Windows Event
  Forwarding, Kafka, S3/SQS (CloudTrail, VPC Flow, ALB), Azure Event Hub,
  GCP Pub/Sub.

**Status (2026-11-29):**

| Deliverable | State |
|---|---|
| Pull connectors framework | Done ([connectors](connectors.md)): checkpoints saved only after ingest, exponential back-off honouring `Retry-After`, sealed write-only secrets, health per connector, Settings → Connectors, SSRF guard. Okta System Log, Microsoft Entra ID (sign-ins, directory audits), Google Workspace (login, admin and other Reports API applications), Microsoft 365 unified audit log (Exchange, SharePoint/OneDrive, Teams, Entra ID, DLP), AWS CloudTrail (from its S3 bucket, every account and region), S3 via SQS notifications (CloudTrail, VPC Flow, ALB, JSON lines, text; messages deleted only after ingest), Google Cloud Pub/Sub (Cloud Audit Logs and other log-sink entries, or any messages; acknowledged only after ingest), GitHub audit log, generic JSON API. GuardDuty and Security Hub findings through S3 via SQS (EventBridge to the queue). **Open:** the rest of 2.2's sources |
| Receivers | Syslog done ([syslog](syslog.md)): RFC 3164/5424 over UDP, TCP (both RFC 6587 framings) and TLS, posted with an ingest key; TCP backpressure, counted UDP drops; compose profile and Helm. RFC 5424 structured data now parsed correctly (it was cut at the first space). S3/SQS done (the `aws_s3_sqs` connector). Kafka done ([kafka receiver](kafka-receiver.md)): offsets committed only after the API accepted a batch, SASL/TLS, compose profile and Helm; it also reads Azure Event Hubs through their Kafka endpoint, and splits Azure Monitor's record batches. Pub/Sub done (the `gcp_pubsub` connector). Windows Event Forwarding done ([wef](wef.md)): a collector for source-initiated subscriptions over HTTPS with client certificates, bookmarks per host, acknowledged only after ingest, events in the windows pack's format; tested with messages written from MS-WSMV and over real TLS, not yet against a Windows host. Event Hubs over native AMQP done (`eventhub_receiver`, [docs](kafka-receiver.md#event-hubs-over-amqp); tested against the SDK's batches, not a live namespace). **Open:** Kerberos for WEF (client certificates are supported; Kerberos needs a KDC and a Windows host to test against, which this environment can't build); a shared checkpoint store for several Event Hubs replicas |
| Collector and fleet management | Fleet API done ([fleet](fleet.md)): enrollment tokens per group, a key per collector (logs and heartbeats only, its own tenant), heartbeats with health, versions and applied configuration, configuration per group pushed at the next heartbeat (failed applies reported), revocation. The Logforge Collector: a supervisor that runs Vector (enroll, heartbeat, validate and apply pushed configs, keep the last good one, restart on crash, stop when revoked), a systemd unit and an installer; tested end to end with real Vector. Settings → Fleet: health summary, collectors with versions and configuration state, moving between groups, revoking, enrollment tokens with the install command, and a configuration editor per group |
| Packs for pulled sources | Done: new `entra`, `github`, `m365` and `gcp` packs (pipelines to OCSF, 5 rules each with fixtures, searches, a dashboard); every connector sends what its pack takes, checked by running each pack's CI on connector output (it found the identity pack failing on every Okta event pulled) |
| Vendor and cloud packs | Done ([packs](packs.md)): `crowdstrike` (Falcon Data Replicator), `mde` (Defender for Endpoint streaming API), `panos` (PAN-OS TRAFFIC and THREAT over syslog), `zscaler` (ZIA web, NSS JSON feed), `aws-security` (GuardDuty, Security Hub), `azure` (Activity Log via Event Hubs). Each maps to OCSF at 100% of its classes' fields, has 5 rules with fixtures, 2 searches and a dashboard, and is tested on what its receiver or connector emits. New on the way: the Detection Finding class, Sigma's `cidr` modifier, the Kafka receiver splitting Azure Monitor's `{"records": [...]}` batches, the S3/SQS connector taking findings from EventBridge. The samples are written from each vendor's published format, not captured from live tenants. 16 source packs in all, plus the `overview` pack. Network, identity, email and SaaS packs done ([packs](packs.md)): `zeek`, `suricata`, `fortinet`, `cisco-asa`, `duo`, `pingone`, `proofpoint`, `slack` (osquery in Phase 8; vulnerability scanners as Phase 9 findings imports), with OCSF DNS, Email, Email URL, Entity Management and File Hosting classes. Duo, PingOne and Slack arrive through a collector posting each record to batch ingest: the generic JSON pull connector stores fields, not the raw record these pipelines read, and Duo needs signed requests. **Open:** pull connectors for Duo, PingOne, Slack and Proofpoint; checking PingOne's action names against a real export |

### 2.2 Sources, in priority order

| Category | Sources |
|---|---|
| Identity | Okta, Entra ID (sign-ins, audit), Google Workspace, Duo, Ping, Active Directory (via Windows events), JumpCloud |
| Cloud | AWS CloudTrail, GuardDuty, Security Hub, VPC Flow, Azure Activity and Defender for Cloud, GCP Audit and Security Command Center, Kubernetes audit |
| Endpoint | Sysmon, osquery, Velociraptor, Wazuh agent, **CrowdStrike FDR**, **Microsoft Defender for Endpoint**, SentinelOne, Carbon Black, macOS Unified Log, Linux auditd |
| Network | Zeek, Suricata, **PAN-OS**, Fortinet, Cisco ASA/FTD, Check Point, **Zscaler NSS (ZIA/ZPA)**, Cloudflare, AWS WAF, DNS (BIND, Windows DNS, Route 53) |
| SaaS | Microsoft 365 (unified audit), GitHub audit, Slack, Salesforce, Atlassian, Box, Dropbox |
| Email | M365 message trace, Google Workspace Gmail, Proofpoint, Mimecast |
| Vulnerability and posture | Tenable, Qualys, Rapid7, Trivy, Prowler, AWS Inspector (feeds Phase 9) |

Each source ships as a **content pack** (already the format): pipeline,
OCSF mapping with class and activity, sample data, fixtures, rules,
searches, a dashboard, and an acceptance test in pack CI.

### 2.3 Schema

- **OCSF everywhere**: Authentication, Process, Network, HTTP, DNS, File,
  API Activity, Account Change, Detection Finding, Compliance Finding.
- **Migrate shipped rules and dashboards to `ocsf.*`** fields (the Sigma
  mapping keeps old rules working).
- **A persistent field catalogue per tenant** with type history, replacing
  the sampled one.

**Status (2026-11-29):** the persistent field catalogue is done ([schema](schema.md#the-persistent-field-catalogue)): every event's fields counted per tenant, day, service and type for 400 days by a materialized view (migration 047), merged into `GET /v1/fields` with type history (`types`, `type_changed`) and `GET /v1/fields/history`, plus a backfill script for older events. OCSF conformance is checked in pack CI ([schema](schema.md#ocsf-classes-and-conformance)): every pack's sample events have an OCSF class and at least 95% of their class's fields; all ten packs pass (97.9% to 100%), across File System, Process, Event Log, Authentication, Account Change, Group Management, Network, HTTP and API Activity. Rules on the schema ([schema](schema.md#rules-on-the-schema)): failed logon now fires on every pack's failed sign-ins (five packs; before, only Linux), plus a process from a temporary directory (auditd, Sysmon) and cloud audit logging turned off (AWS, GCP), each checked against every pack's samples. Cross-source dashboards done ([overview packs](packs.md#overview-packs)): the `overview` pack's four dashboards (sign-ins, cloud and SaaS API activity, account and group changes, processes and network) and three searches use `ocsf.*` fields only, so one panel shows sign-ins from 7 sources. Pack CI checks that every panel shows data from the source packs' samples.

### Exit criteria

- 60 sources with packs passing pack CI, including all of identity, cloud
  and the vendor feeds in bold.
- 100 by the end of Phase 6.
- Every pack's events land in the right OCSF class with ≥ 95% of documented
  fields mapped, measured on sample data.

## Phase 3: Detection at enterprise quality

**Goal:** detections a SOC trusts, with measured coverage and noise.
**Duration:** months 3–10.

### 3.1 Content

- **1,500+ rules** across identity, cloud, endpoint, network and SaaS: vetted
  SigmaHQ, Logforge's own, and community contributions, every one with
  fixtures and a backtest.
- **ATT&CK coverage, measured**: ≥ 70% of Enterprise techniques relevant to
  the supported sources, shown per source in the Navigator export (already
  built).
- **Adversary emulation in CI**: Atomic Red Team and MITRE Caldera scenarios
  run against a lab, their telemetry replayed, and each expected detection
  asserted. Detections are proven, not just written.

**Status (2026-11-29):** vetted SigmaHQ import done ([SigmaHQ rules](sigmahq.md)):
1,575 SigmaHQ rules in the source packs at first (Windows 1,489, now 1,708 with 1,604; CloudTrail, Azure
Activity, auditd, GitHub, Okta, Google Cloud, Kubernetes), 144 ATT&CK
techniques. Each is translated onto the fields the pack keeps (Sigma's
wildcards, escapes, windash and base64offset as pySigma does), fired end to
end on a raw record of its source run through the pack's pipeline (replayed on
every pack load), and backtested on every pack's samples; 715 of the 2,290
SigmaHQ rules for these sources were left out, each with its reason in the
[report](sigmahq-report.md). A rule index and lazy condition evaluation keep
detection at 2.3 ms per Windows event with 1,494 rules (14.6 ms before that engine work).
Public attack data replayed in CI ([recorded attack data](sigmahq.md#recorded-attack-data)):
SigmaHQ's regression data (Windows events recorded on real hosts while each
technique ran) for 256 imported rules, 257 samples; each is parsed by the
windows pack and run through the detection engine, and its rule must fire
(all do; in 173 samples no other rule fires, at most 5 do).
PowerShell script-block (115 rules, 59 of them also matching SigmaHQ's
recorded events), proxy (15, on Zscaler) and web-server (3) rules are now
imported: 1,708 in all. ATT&CK coverage per source is measured
([ATT&CK coverage](detection-coverage.md)): Windows 76% of the techniques its
logs can show, every other source 3–26%. **The 70% target is met for Windows
only.** **Open:** rules for the other sources' gaps (the per-source `missing`
lists); recorded data for cloud and Linux rules (their fixtures are
synthesised) and Atomic Red Team / Caldera runs in a lab; Entra sign-in and
audit and M365 SigmaHQ rules.

### 3.2 Quality

- **False-positive rate per rule** from design partners (opt-in, aggregated,
  no raw data leaves), shown in the rule list; noisy rules get tuning
  suggestions (already built) or are demoted.
- **Risk-based alerting**: alerts raise entity risk (built in platform roadmap Phase 11);
  analysts work prioritised entities, not every alert. Target: 10× fewer
  items to triage than raw alerts, measured on the corpus and with partners.
- **Detection lifecycle**: draft → test → backtest → staged (alerts hidden,
  counted) → enabled; per-rule owner, review date and change history.

**Status (2026-11-29):** detection lifecycle done ([detection lifecycle](detection-lifecycle.md)):
draft → testing (owner, fixtures pass) → staged (backtest in the last 7
days; matches counted per day, not raised) → enabled, any stage → disabled;
owner, review date and every change and backtest kept; rules without a
lifecycle keep alerting. On the Rules page: counts per stage, a stage badge
per rule, and a lifecycle panel (moves, backtest, owner, staged matches,
history). **Open:** false-positive rates from design
partners; the 10× triage reduction measured with partners.

### 3.3 Analytics

- **UEBA at scale**: baselines and peer groups for every entity, computed in
  background jobs; learned peer groups (clustering by role).
- **Stored daily risk** per entity, so pages show how it moved.
- **Log patterns at scale**: templates kept per service by a background job,
  so `| patterns` covers months, not 1 M lines.

**Status (2026-11-29):** stored daily risk done ([risk over time](entities.md#risk-over-time)):
an hourly job keeps each entity's score per day for 400 days; days without a
run are replayed from the alerts; the entity page charts 30 days and the
risk list shows the change over a week. Log patterns kept per service
([patterns over days and months](entities.md#patterns-over-days-and-months)):
an hourly job stores each hour's templates per service and level, and
`| patterns` over a day or more on services and levels reads them. On the
demo tenant, 7 days took 0.01 s instead of 7.9 s, with every line counted
instead of the first 1 M. Behaviour baselines from hourly summaries
([baselines from hourly summaries](entities.md#baselines-from-hourly-summaries)):
a job aggregates each hour's activity per user, host and address once, and
baselines read those when they cover the 30 days. Locally 0.02 to 0.15 s
instead of 3.7 to 29 s per baseline. Learned peer groups
([peer groups](entities.md#peer-groups)): a user is compared with its
department, its smallest useful directory group, or a cluster of users of
the same services, instead of every user.

### 3.4 Threat intelligence

- Live **MISP** and **OpenCTI** connectors, **TAXII 2.1** collections with
  paging, OTX, abuse.ch with a key, and commercial feeds the customer already
  pays for.
- Indicators matched by a **ClickHouse dictionary** shared by all workers
  instead of an index per process.
- **Opt-in community intel**: indicators seen across consenting tenants,
  anonymised.

**Status (2026-11-29):** done ([threat intel](threat-intel.md)):
- **Paged feeds.** TAXII 2.1 collections, OpenCTI (GraphQL) and MISP
  (restSearch) are read page by page and incrementally: each run asks for
  what is new since the last one, and the cursor moves only once a source
  has been read to the end. Commercial feeds that speak TAXII use the
  TAXII kind.
- **Shared matching.** Matching can use a ClickHouse dictionary that every
  worker shares (`THREAT_INTEL_MATCHING=dictionary`). Measured locally:
  1 M indicators took 675 MB, held once, and a 500-event batch took 62 ms.
- **Community intel.** Opt-in community intel publishes an indicator only
  once 3 members shared it; contributors are keyed hashes, and emails,
  tags and descriptions are never shared.

**Open:** running against live MISP, OpenCTI and TAXII servers. The tests
use fake servers written from each specification.

### Exit criteria

- Every UC1–UC5 scenario detected by the Caldera/Atomic suite in CI.
- 1,500 rules, all fixture-gated and backtested.
- A measured false-positive rate published for the top 200 rules from at
  least 5 production deployments.

## Phase 4: Response that acts

**Goal:** close the loop from detection to containment, with approvals.
**Duration:** months 4–11.

| Action | Connectors |
|---|---|
| Identity | Okta, Entra ID, Google Workspace: suspend user, revoke sessions, reset MFA, force password reset |
| Cloud | AWS: disable access key, quarantine security group, snapshot instance; Azure and GCP equivalents |
| Endpoint | Contain/release host and kill process through **CrowdStrike**, **Defender for Endpoint**, SentinelOne APIs; collect artefacts with Velociraptor |
| Network | Block IP/URL/domain on **PAN-OS**, Fortinet, Zscaler, Cloudflare |
| Email | Purge a message from all mailboxes (M365, Google) |
| Ticketing | ServiceNow (with sync), Linear, Jira Service Management |
| Chat approvals | Approve or reject from Slack and Teams, with the same role check as in Logforge |

- Every action has a **dry run**, an approval policy, an audit entry, and
  where possible an **undo** (release host, re-enable user).
- **Guardrails for automation**: rate limits per action, allow-lists (never
  isolate the domain controllers), a kill switch per tenant.
- **Playbook library**: one per use case UC1–UC5, tested end to end against
  mocked services in CI and against real test tenants weekly.

**Status (2026-11-29):** built and tested against mocked services ([response actions](response.md)):

| Area | Covered |
|---|---|
| Identity | Okta, Entra ID, Google Workspace |
| Cloud | AWS (keys, EC2 quarantine, snapshots, restarting CloudTrail, re-blocking a bucket), Azure VM isolation, GCP isolation and keys |
| Endpoint | CrowdStrike (contain, RTR kill), Defender for Endpoint (isolate, quarantine a file, investigation package), SentinelOne |
| Network | PAN-OS (Dynamic Address Group tags), FortiGate, Zscaler, Cloudflare |
| Email | Microsoft 365 and Gmail purge |
| Ticketing | ServiceNow, Linear and Jira Service Management, with sync |
| Chat approvals | Slack (signed callbacks, the same role check as in Logforge), Teams (cards that open Logforge) |

Every action goes through a dry run, a kill switch, protected targets, rate
limits, the two-person rule or a playbook approval, an audit kept for 7
years, and undo, or is marked irreversible.

The playbook library has UC1–UC5, installable onto any of the products
above and tested end to end, from a pack sample event to the vendor call.

Kill-process is there for CrowdStrike, Defender for Endpoint (Live Response
with a library script) and SentinelOne (threat mitigation). Velociraptor
quarantines and collects artefacts (Phase 8). All are tested against fakes
of each vendor's API.

**Open:**
- The weekly runs against real test tenants, and the 5-minute measurement
  on them.

### Exit criteria

- UC1 and UC3 contained end to end against real test tenants in under 5
  minutes from first event, including a human approval.
- Every action reversible or explicitly marked irreversible in the UI.

## Phase 5: The AI SOC analyst

**Goal:** take tier-1 triage off analysts, measurably and safely.
**Duration:** months 3–12, continuous.

- **Record every evaluation with real models** (the harnesses exist; they
  need API keys) and enforce the baselines in CI.
- **Auto-triage**: for each alert, gather context (entity history, related
  alerts, intel, exposure), decide *benign / suspicious / malicious* with
  cited evidence, and propose the next step. Measured on an
  **analyst-labelled set** from design partners.
  - Target: auto-close benign alerts with ≥ 99% precision on the labelled
    set; everything else goes to a human with the reasoning attached.
- **Investigation agent**: the copilot runs multi-step read-only hunts with a
  budget, explains each step, and never acts without approval.
- **Local models** (Ollama, vLLM) for air-gapped customers, with the same
  evaluations.
- **Human sign-off of the AI security review** by an external reviewer
  before AI is on by default for paid customers.

**Status (2026-11-29):** auto-triage done ([auto-triage](ai.md#auto-triage)):

- **Verdict.** An alert gets benign, suspicious or malicious, with cited
  reasons and a next step, from:
  - threat intelligence;
  - how the same rule on the same entity was closed over 30 days;
  - whether the alert's other entities appeared in those false positives.

  A model must cite its reasons and can never turn a verdict into benign.
- **Auto-close.** It is opt-in per tenant, covers benign high-confidence
  verdicts at low and medium severity, and never closes critical alerts.
  It records its reasons, and `/v1/ai/auto-triage` reports the share of
  alerts handled without a person.
- **Measurement.** On a synthetic labelled set of 1,050 alerts:
  - closing precision is 0.976, and 69% of benign alerts are closed;
  - intel hits, confirmed repeats, novel attacks and attackers from a new
    source are never closed;
  - the documented blind spot is an insider indistinguishable from the
    rule's own noise.

The investigation agent (copilot) already runs budgeted read-only hunts,
and Ollama and OpenAI-compatible (vLLM) providers exist.

**Open:**
- The partner-labelled set of at least 2,000 alerts (the 99% target).
- Recorded evaluations with real models, which need API keys.
- The external review of the AI security review.

### Exit criteria

- Recorded evaluations in CI for every AI feature, with real models.
- Auto-triage precision ≥ 99% for "benign" on ≥ 2,000 labelled alerts from
  at least 3 partners; the share of alerts handled without a human
  published.

## Phase 6: Enterprise readiness

**Goal:** pass an enterprise security review and procurement. **Duration:**
months 3–14.

| Area | Deliverables |
|---|---|
| Identity and access | SAML 2.0 (with signed assertions, multiple IdPs), SCIM (done), MFA (done), fine-grained roles (done), just-in-time admin access with expiry, session policies |
| Data protection | Encryption at rest with customer-managed keys (AWS KMS, Azure Key Vault, GCP KMS, Vault); field-level masking (done); data residency per tenant (region-pinned storage); purge on request (GDPR) |
| Deployment options | Air-gapped install (offline images, packs and intel), FIPS 140-3 builds, Kubernetes on-prem, hardened images |
| Audit and compliance | Immutable audit log (write-once object storage), compliance evidence (done) extended to PCI DSS and HIPAA, auditor read-only role, retention per framework |
| Reliability | 99.9% availability design for the reference architecture, documented RPO ≤ 5 min and RTO ≤ 1 h, tested monthly |
| Assurance | External penetration test each major release, published summary; SOC 2 Type II and ISO 27001 for the company and the hosted offering |
| Usability | Accessibility (WCAG 2.1 AA), localisation, onboarding wizard per source, in-product docs |
| Support | 24/7 for critical severity on the top plan, named contacts, an escalation path |

**Status (2026-11-29):**

- **SAML 2.0: done** ([SAML 2.0](enterprise.md#saml-20)). Signed responses
  or assertions, several IdPs per tenant, wrapping and replay refused, and
  the same account and role rules as OIDC. Tested against a local signing
  IdP, not yet against each vendor.
- **Just-in-time admin access with expiry: done**
  ([JIT access](enterprise.md#just-in-time-admin-access)). Members ask for a
  role with a reason and a second admin approves. The grant ends at its expiry
  even through the auth cache, can be ended early, and every step is recorded.
- **Session policies: done** ([session policies](enterprise.md#session-policies)):
  maximum session length (which a refresh can't extend), idle timeout,
  allowed networks for sessions and API keys, and MFA required for password
  sign-ins.
- **Purge on request (GDPR): done** ([purge](enterprise.md#purge-on-request)):
  plan, second-person approval, partition-scoped deletes across logs,
  traces, entities and alerts, archived Parquet days rewritten, and a check
  that the counts reach zero. Cases are reported for review, not deleted.
- **Immutable audit log: done** ([immutable audit](enterprise.md#immutable-audit-log)).
  Hash-chained segments are written every five minutes to an Object Lock
  bucket in compliance mode. Verification catches altered, removed or
  unlocked segments, and audit rows changed in ClickHouse after sealing.
  The compliance officer role is the auditor's read-only role.
- **Customer-managed keys: done for stored secrets** ([CMK](enterprise.md#customer-managed-keys)).
  Supports AWS KMS, Azure Key Vault, Google Cloud KMS and Vault transit.
  Envelope encryption with crypto-shredding on revocation and rotation
  without re-encryption. Tested against fake KMS services and a stubbed AWS
  KMS, not yet against real tenant KMS accounts. Log data at rest uses the
  deployment's disk encryption, not a per-tenant key.
- **Data residency: done** ([residency](enterprise.md#data-residency)).
  There is one deployment per region, and tenants are pinned by a platform
  admin. Requests for a tenant pinned elsewhere, ingest included, get a 421
  that names the tenant's region API, and re-pinning away from the data is
  refused.
- **Compliance evidence extended to PCI DSS and HIPAA: done**
  ([compliance evidence](enterprise.md#compliance-evidence)). Ten controls
  per framework are checked against the tenant's records and settings. The
  compliance officer role is the auditor's read-only role. Retention per
  framework is the existing per-tenant retention, which these checks read.
- **Air-gapped install: done** ([air-gapped install](airgap.md)). A signed,
  checksummed bundle carries the images, chart, migrations, packs, rules and
  an intel snapshot, with verify and install steps. `LOGFORGE_OFFLINE=1`
  skips internet feeds and refuses external AI providers. A full install on
  an isolated host hasn't been run yet.
- **Hardened images and provenance: done** ([hardened images](deployment.md#hardened-images)).
  The production image is non-root, has no compiler and runs read-only; the chart's pods use a
  restricted security context. Releases attest SLSA build provenance and SBOMs.
- **RPO and RTO, tested monthly: done** ([disaster recovery](deployment.md#disaster-recovery)).
  A monthly drill loses the database and restores the newest backup: RPO 72.8 s, RTO 39.3 s on a
  small database. Replica failover is the chaos test; a multi-AZ reference is in the chart.
- **Accessibility and localisation: started** ([accessibility](accessibility.md)). axe-core's
  WCAG 2.1 AA rules run on 11 pages in CI. The serious and critical violations they found
  (contrast, unnamed buttons and selects) are fixed. The shell (navigation, header, sign-in) is in
  German and French, with English as the fallback.
- **Not done in Phase 6:** FIPS 140-3 builds; a manual WCAG review (keyboard, screen reader) and the
  remaining pages; translating the pages' own content; and the company items: pen test, SOC 2,
  ISO 27001, 24/7 support.

### Exit criteria

- A completed security questionnaire (SIG Lite, CAIQ) with no "planned"
  answers on the critical items.
- An external pen test with no open high or critical findings.
- SOC 2 Type I, then Type II.

## Phase 7: MSSP and multi-tenant at scale

**Goal:** make Logforge the platform MSSPs and MDR providers build on.
**Duration:** months 8–15.

- **Tenant hierarchy**: provider → customer → business unit, with content,
  roles and settings inherited and overridden per level.
- **Shared content**: one rule, pipeline or playbook deployed to many
  tenants, with per-tenant tuning; version pinning and staged rollout.
- **Cross-tenant operations** with explicit permission: hunts and dashboards
  across customers, a single queue of cases.
- **White-labelling**: logo, domain and email sender per provider.
- **Per-tenant metering and billing** (the billing run exists): usage
  exports for the provider's own invoicing.
- **Scale target**: 1,000 tenants on one cluster with isolation of noisy
  tenants.

**Status (2026-11-29):** built ([MSSPs](msp.md)):

- tenant hierarchy with consent-based delegation, inherited settings and audited cross-tenant access;
- a unified case queue and hunts across customers;
- provider packs rolled out in stages, with per-tenant tuning kept and version pins;
- white-labelling (sign-in page, invitations);
- usage exports per tenant for invoicing.

The 1,000-tenant test runs (`scripts/msp_scale_test.py`). It led to lower
priority and fewer threads for heavy queries, which took the median
slowdown during another tenant's hunt from 8× to about 1.3×. The per-tenant
2× bound is inconclusive on the 4-vCPU development machine: its own A/A noise
is 3.3×. A dedicated server is needed to settle it.

### Exit criteria

- 1,000 synthetic tenants on one cluster, each with its own content, with no
  tenant's p95 query latency above 2× its isolated latency while the largest
  tenant runs a heavy hunt.

## Phase 8: Endpoint visibility

**Goal:** endpoint telemetry and response for customers without an EDR, and
deeper context for those with one. **Duration:** months 10–20.

Building a prevention-grade EDR is a multi-year effort competing head-on with
CrowdStrike; Logforge doesn't start there. In order:

1. **Integrate the open tools**: osquery (fleet management through the
   Logforge Collector), Velociraptor (collection and response), Sysmon
   configuration packs, Linux auditd and eBPF (Tetragon, Falco).
2. **Read the commercial EDRs** (Phase 2) and **act through them** (Phase 4).
3. **Logforge Sensor**, only if partners ask for it: a lightweight
   eBPF-based Linux sensor for servers and containers (process, network, file
   events; no prevention), built on Tetragon or Falco rather than from
   scratch.

**Status (2026-11-29):** step 1 is built ([endpoint visibility](endpoint.md)):

- packs for osquery, Falco and Tetragon, with OCSF mapping, rules and
  sample replay in pack CI;
- a Sysmon configuration for the Windows pack;
- osqueryd run and configured by the Logforge Collector per fleet group;
- Velociraptor response actions: quarantine, release and triage collection
  over its gRPC API.

UC2 is detected from Sysmon and Tetragon samples and contained through
Velociraptor, end to end in tests, against a fake server that speaks
Velociraptor's API definition. Still to do:

- the CI lab with real hosts and a real Velociraptor server;
- step 3, the Logforge Sensor, which waits for partner demand.

### Exit criteria

- UC2 detected and contained on Windows and Linux hosts with only open tools
  installed, in the CI lab.

## Phase 9: Cloud and exposure context

**Goal:** prioritise alerts by what an attacker can actually reach, without
rebuilding a CNAPP. **Duration:** months 12–20.

- **Asset inventory**: AWS Config, Azure Resource Graph, GCP Asset Inventory,
  Kubernetes, and endpoint inventories, normalised into the entity model.
- **Findings ingestion** (OCSF Compliance and Vulnerability Finding): Prowler,
  Trivy, Steampipe/CloudQuery checks, Tenable, Qualys, and Wiz or Prisma
  Cloud exports for customers who have them.
- **Exposure on the alert**: an alert on a host or identity shows its open
  vulnerabilities, misconfigurations and internet exposure, and the risk
  score uses them (UC10).
- **Attack paths, lightweight**: identity → role → resource reachability
  from cloud IAM, used to rank cloud alerts (UC3).

**Status (2026-11-29):** built ([exposure](exposure.md)):

- asset imports from AWS Config, Azure Resource Graph, GCP Asset Inventory, Kubernetes and
  endpoint inventories, with criticality, owner and internet exposure;
- findings imports from Prowler, Trivy, Steampipe/CloudQuery, Tenable, Qualys, Wiz and Prisma
  Cloud, normalised to OCSF 2002/2003;
- an `exposure` factor in the entity risk score for alerting hosts and identities;
- attack paths from AWS, Azure and GCP IAM, followed through role chains, VM managed identities
  and service-account impersonation; AWS permission boundaries and SCPs are applied, and paths
  that rest on a condition are marked conditional and scored lower.

UC10 is shown in tests on synthetic data: the same alert ranks a host with a critical,
internet-facing exposure above one without. Still to do:

- the exit criterion on partner data;
- resource policies, session policies, Azure deny assignments and GCP group membership (not read).

### Exit criteria

- UC10 demonstrated: the same alert ranked differently with and without a
  critical exposure, on partner data.

## Running alongside: users, community, business

These start in month 1 and never stop.

**Design partners:** 5 by month 3, 20 by month 9, 50 by month 15. They run
Logforge on real data, label alerts, report false positives, and shape
priorities. Free commercial licenses in exchange.

**Community:** the rule and pack ecosystem is the moat. A public content
repository, contributor recognition, monthly releases of content, good first
issues (already in the roadmap), office hours.

**Offerings** (figures decided separately; the structure is):

| Offering | For whom |
|---|---|
| Free | Production up to 50 GB/day, one tenant, community support |
| Commercial self-hosted | Per GB/day bands above 50, enterprise features supported, SLAs |
| MSSP | Per tenant and per GB, white-labelling, multi-tenant |
| Logforge Cloud (from month 12) | Hosted, per GB, SOC 2 Type II |
| Services | Onboarding, detection engineering, migration from Splunk/Sentinel/QRadar |

**Migration tooling** is a sales lever: import Splunk SPL saved searches and
Sentinel KQL analytics rules into LogforgeQL and Sigma, with a report of what
didn't translate.

**Marketplaces:** AWS, Azure and GCP marketplaces for the cloud offering;
technology partnerships (OCSF, Sigma, MITRE).

## Timeline

| Months | 1–3 | 4–6 | 7–9 | 10–12 | 13–15 | 16–20 |
|---|---|---|---|---|---|---|
| 0 Foundations | ■■■ | | | | | |
| 1 Scale | ■■■ | ■■■ | | | | |
| 2 Data coverage | ■■ | ■■■ | ■■■ | | | |
| 3 Detection | ■ | ■■■ | ■■■ | ■■ | | |
| 4 Response | | ■■■ | ■■■ | ■■ | | |
| 5 AI analyst | ■ | ■■ | ■■ | ■■ | ■ | ■ |
| 6 Enterprise readiness | ■ | ■■ | ■■■ | ■■■ | ■■ | |
| 7 MSSP | | | ■ | ■■■ | ■■■ | |
| 8 Endpoint | | | | ■ | ■■ | ■■■ |
| 9 Exposure | | | | ■ | ■■ | ■■■ |

**Milestones:**

- **M3: credible free SIEM.** First release, 20 sources, ingest split,
  5 design partners in production.
- **M9: mid-market ready.** 100k events/s, 60 sources, response for identity
  and cloud, 1,000+ rules, SAML, SOC 2 Type I, 20 partners.
- **M15: enterprise and MSSP ready.** Auto-triage measured, 1,000 tenants,
  air-gapped and FIPS, SOC 2 Type II, Logforge Cloud.
- **M20: platform.** Endpoint and exposure context, 100+ sources.

## Team

The plan assumes it isn't done by one person. A minimum by phase:

| Role | When | Why |
|---|---|---|
| Founder/maintainer (architecture, product) | now | Direction, reviews, customers |
| 2 backend engineers (ingest, storage) | month 1 | Phase 1 is the critical path |
| 2 integrations engineers | month 2 | Phase 2 connectors and packs, Phase 4 actions |
| 2 detection engineers | month 3 | Phase 3 content, emulation lab, partner tuning |
| 1 frontend engineer | month 3 | Analyst workflow, onboarding, admin |
| 1 SRE/security engineer | month 4 | Releases, Helm, DR, pen tests, compliance |
| 1 ML/AI engineer | month 6 | Phase 5 evaluations and triage |
| Developer relations / community | month 3 | The content ecosystem |
| Solutions engineer, then sales | month 6 | Partners to paying customers |

About 8 people by month 6 and 12–15 by month 12. Community contributors and
design partners extend detection content and source coverage beyond what the
team writes.

## Measuring progress

Reviewed monthly and published in the docs where they're not confidential:

- **Scale:** events/s per node, time to searchable, cost per GB, p95 query
  latency at 30 days.
- **Coverage:** sources with packs, ATT&CK techniques covered and proven by
  emulation.
- **Quality:** false-positive rate per rule, share of alerts auto-triaged,
  auto-triage precision, mean time to detect and to contain in UC tests.
- **Adoption:** production deployments (opt-in count), GB/day under
  management, community rules and packs merged.
- **Business:** design partners, paying customers, net revenue retention.

## Risks

| Risk | Mitigation |
|---|---|
| **The BSL puts off some users** ("not open source") | Generous free tier; four-year conversion to Apache 2.0; clear LICENSING.md; honest messaging ("source-available") |
| **One maintainer** (bus factor) | Hire per the team plan; documentation and tests already carry the knowledge; CLA keeps licensing options open |
| **Scale target not reached in Python** | Profile early (Phase 1.1); move only the hot loop to Rust or Vector; ClickHouse already handles the storage side |
| **Large vendors respond on price** | Compete on openness, data ownership and detection-as-code, not on price alone; their per-GB models make deep cuts costly for them |
| **Liability for automated response** | Approvals by default, dry runs, guardrails, undo, contract terms for paid tiers |
| **AI errors in triage** | Precision targets on labelled data, cited evidence, never auto-close below threshold, human review |
| **Free-tier abuse above 50 GB/day** | Usage visible in the product; commercial terms for companies that care about compliance (most do); no technical enforcement that would break trust |
| **Security of Logforge itself** | Pen tests, bug bounty, dependency gates, threat model (exists), fast patch releases |
| **Content quality from the community** | Fixture gate and backtest in CI (exists), reviewers, staged rollout |

## What Logforge won't do

- **Prevention on endpoints** before Phase 8, and possibly never: integrate
  with the EDRs customers have.
- **A network proxy or SASE** (Zscaler's market): ingest it instead.
- **A full CNAPP** (Wiz's market): use its findings for context instead.
- **Phone home** without the customer's explicit opt-in.
- **Proprietary query or rule formats** that trap customers: LogforgeQL
  compiles to SQL, rules are Sigma.
