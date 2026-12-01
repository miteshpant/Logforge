# Logforge

[![License](https://img.shields.io/badge/License-BSL_1.1-blue.svg)](./LICENSING.md)
[![CI](https://github.com/miteshpant/logforge/actions/workflows/ci.yml/badge.svg)](https://github.com/miteshpant/logforge/actions/workflows/ci.yml)
[![API docs](https://img.shields.io/badge/API-OpenAPI%203.1-6BA539.svg)](./docs/api/openapi.yaml)

**Logforge is a source-available, multi-tenant observability and SIEM platform, free in production up to 50 GB/day.**
It ingests logs, metrics and traces, stores them in ClickHouse, lets you query
them with a pipe-style query language, raises alerts, and runs Sigma detection
rules (with MITRE ATT&CK tags) over incoming logs to produce security events.

> **Active development.** Ingestion (JSON, OTLP, syslog, CEF and more),
> LogforgeQL, ClickHouse hot/warm/cold tiering, ~300 fixture-verified Sigma
> detection rules, cases, threat intel, SSO/SCIM and the AI features (each with
> a rule-based fallback) are live, tested in CI and benchmarked. What isn't done
> yet is listed plainly in [Feature status](#feature-status) and
> [docs/ROADMAP.md](./docs/ROADMAP.md); where it's headed, in the
> [enterprise plan](./docs/ENTERPRISE_PLAN.md).

## At a glance

Measured on one 4-vCPU VM running the whole compose stack, unless noted. Each row links to its raw results or method.

| | |
| --- | --- |
| **Rule backtest** | 7 days / **100 M events in 5–27 s** per rule; a single-event rule 5 s, chained correlation 27 s ([backtest](./docs/benchmarks/backtest.md)) |
| **Analyst questions at 100 M rows** | 30 published questions, each one LogforgeQL query and checked against Python in CI; counts by service, level and status **p95 133–323 ms** from hourly rollups; the most-queried event attributes are stored as columns, so the questions that read them once take **0.9–3.6 s** at 100 M (were 2.2–16 s); 5 of 30 still over 5 s ([results](./docs/benchmarks/README.md#promoted-attributes-at-100-m-rows-2026-11-28)) |
| **Queries at 10 M rows** | five common queries, **p95 117–311 ms** ([baseline](./docs/benchmarks/README.md#baseline-2026-11-17-single-node)) |
| **Fault tolerance** | ClickHouse replica and API replica each killed under load: **0 of 4,780 acknowledged events lost** (60 duplicate rows from retried batches) ([chaos run](./docs/benchmarks/2026-11-20-chaos.json)) |
| **Ingest, API + workers** | one tenant, API + 1 worker, everything on one 4-vCPU host: **2,045 events/s through storage and ~315 Sigma rules** (2,220/s with the tenant spread over two workers), 0 failed requests; was 622/s on the same host ([runs](./docs/benchmarks/README.md#ingest-speed-2026-11-30)). A worker core handles roughly 2,500–3,000 web events/s. Raw Windows events through the windows pack (its pipeline and ~1,900 rules): **828 events/s** on one worker ([run](./docs/benchmarks/README.md#windows-events-end-to-end)) |
| **Ingest, 2 API replicas** | **731 events/s accepted, 686/s stored**, 47,000 events, 0 failed requests ([run](./docs/benchmarks/2026-11-20-ingest-ha.json)) |
| **Log pattern clustering** | **1 M lines to templates in 8.5 s** (target 30 s) ([run](./docs/benchmarks/2026-11-20-patterns.json)) |
| **AI with no model** | investigation copilot finds the root cause in **90%** of 20 seeded scenarios with **0 fabricated evidence**; drafted detections pass the fixture gate **90%** of the time ([evaluations](./docs/ai.md)) |
| **API surface** | **427 paths / 515 operations**, OpenAPI 3.1 generated from code and checked in CI ([spec](./docs/api/openapi.yaml)) |
| **Detection content** | ~2,060 Sigma rules: 1,708 SigmaHQ rules in the source packs, each proven end to end on the pack's parsed data and backtested on every pack's samples ([how](./docs/sigmahq.md)), plus the default library and Logforge's own; correlation rules across batches ([rules](./packages/rules/)) |

## Architecture

```mermaid
flowchart LR
    subgraph Sources
        A[Apps / agents<br/>Vector · Fluent Bit · OTLP]
    end
    subgraph API["Logforge API (FastAPI · :7080)"]
        I[/v1/ingest/*/]
        Q[/v1/query/*/]
        AL[Alert engine]
    end
    subgraph Bus["RedPanda (Kafka API)"]
        T1[(log-events)]
        T2[(alert-events · usage-events · system-events …)]
    end
    subgraph Consumers
        W[Write buffer]
        N[Normalized writer]
        S[Sigma consumer]
    end
    subgraph Storage
        CH[(ClickHouse<br/>logs_raw_mt · logs_normalized_mt<br/>security_events_mt · metrics_mt · traces_mt)]
        M[(MinIO / S3<br/>cold storage)]
        R[(Redis<br/>rule cache · rate limits)]
    end
    UI[Tenant UI :3001] --> Q
    ADM[Admin UI :3002] --> API
    A --> I --> T1 --> W --> CH
    W -- logs.normalized --> T1
    T1 --> N --> CH
    T1 --> S --> CH
    S -.-> R
    Q --> CH
    AL --> CH
    CH -.tiering.-> M
```

**How a log travels through the system:**

1. A client sends `POST /v1/ingest/logs` (or `/batch`, `/otlp`, `/syslog`, …). The request is authenticated, parsed, validated and handed to a bounded worker pool.
2. The worker publishes the batch to the `log-events` topic and waits for delivery confirmation.
3. The log handler maps fields (`apps/api/config/field_mapping.yml`) and writes batches to `logs_raw_mt`. Writes it can't make go to a disk dead-letter queue.
4. A `logs.normalized` event fans out:
   - The **normalized writer** fills `logs_normalized_mt`.
   - The **Sigma consumer** evaluates the detection rules and writes matches to `security_events_mt`.
5. Queries, dashboards and alert rules read from ClickHouse. Every table is partitioned by tenant (`customer_id`).

For a full assessment (architecture, security posture, code quality and priorities), read [docs/CODE_ANALYSIS.md](./docs/CODE_ANALYSIS.md). A deeper architecture map is in [docs/ARCHITECTURE_MINDMAP.md](./docs/ARCHITECTURE_MINDMAP.md).

---

## Screenshots

<sub>Captured from the current build on a local stack, with the demo tenant seeded by `scripts/seed_demo_telemetry.py` (an hour of synthetic logs, traces and metrics, plus three small attacks that the shipped rules detect). Regenerate with `node scripts/capture_screenshots.js`.</sub>

| | |
| --- | --- |
| **Centrum** (tenant overview)<br>![Centrum](./docs/images/centrum.png) | **Log Explorer**<br>![Log Explorer](./docs/images/log-explorer.png) |
| **Tracing**<br>![Tracing](./docs/images/tracing.png) | **APM** (latency, error rate, Apdex)<br>![APM](./docs/images/apm.png) |
| **Service Map** (built from trace spans)<br>![Service Map](./docs/images/service-map.png) | **Detection Rules** (vendored SigmaHQ plus Logforge rules, correlation rules included)<br>![Detection Rules](./docs/images/detection-rules.png) |
| **Cases** (alerts grouped per source, host or user; SLA overview)<br>![Cases](./docs/images/cases.png) | **Case detail** (timeline, linked alerts, entities, evidence)<br>![Case detail](./docs/images/case-detail.png) |
| **Threat Intelligence** (feeds, indicators, sightings in your logs)<br>![Threat Intelligence](./docs/images/threat-intel.png) | **Ingest Pipelines** (parse, mask and shape logs on the way in; test against samples)<br>![Ingest Pipelines](./docs/images/pipelines.png) |
| **Field explorer** (every field, its top values, add to query; common-schema fields)<br>![Field explorer](./docs/images/field-explorer.png) | **Query builder** (a form that writes LogforgeQL)<br>![Query builder](./docs/images/query-builder.png) |
| **Query results** (a `timechart` as a chart and a table)<br>![Query results](./docs/images/query-results.png) | **Dashboards from queries** (LogforgeQL panels, Service and Level variables)<br>![Dashboards from queries](./docs/images/dashboard-queries.png) |
| **Content Packs** (one-step installs for common sources)<br>![Content Packs](./docs/images/content-packs.png) | **Content pack plan** (what installing or upgrading changes, before it does)<br>![Content pack plan](./docs/images/content-pack.png) |
| **AI answers** (cited sources, external-model indicator, audit log; off by default; shown with a scripted test stand-in)<br>![AI answers](./docs/images/ai-answer.png) | **Ask in plain English** (a LogforgeQL draft to run or edit; shown with AI off: the rule-based draft)<br>![Ask in plain English](./docs/images/ai-ask-query.png) |
| **Triage summary** (what happened, ATT&CK context, entities, related activity, next steps; every sentence cited; shown with AI off)<br>![Triage summary](./docs/images/ai-triage.png) | **Explain this event** (what it is, matching rules, field meanings, follow-up queries; shown with AI off)<br>![Explain this event](./docs/images/ai-explain.png) |
| **Pipeline draft from samples** (simulated before it's offered; shown with AI off: the heuristic drafter)<br>![Pipeline draft](./docs/images/ai-pipeline-draft.png) | **Investigation copilot** (searches the analyst approves, a cited timeline, where it likely started; pinning is the analyst's; shown with AI off)<br>![Investigation copilot](./docs/images/ai-copilot.png) |
| **Detection drafting** (a rule and its fixtures; it must pass the gate, then is backtested before it's enabled; shown with AI off)<br>![Detection drafting](./docs/images/ai-rule-draft.png) | **Case report** (management summary or post-incident review, every sentence cited; shown with AI off)<br>![Case report](./docs/images/ai-case-report.png) |
| **Entities by risk** (alerts with decay and rarity, ATT&CK progression, intel, anomalies; the factors behind each score)<br>![Entities](./docs/images/entities.png) | **Entity page** (why its score, unusual behaviour, events, alerts, cases, who and what it was seen with)<br>![Entity](./docs/images/entity.png) |
| **Log patterns** (`\| patterns`: 1 M lines to templates in seconds; new and rare ones against the week before)<br>![Log patterns](./docs/images/log-patterns.png) | **Storage & retention** (hot, warm and cold tiers; days searchable and archived per data type; archive search and rehydration)<br>![Storage and retention](./docs/images/storage.png) |
| **Ingest and cost** (per source and level; storage per tier; the monthly cost of the retention at this rate; noise a pipeline could drop)<br>![Ingest and cost](./docs/images/storage-costs.png) | **Playbooks** (alert and case triggers; enrich, notify, ticket, search; containment waits for a person to approve)<br>![Playbooks](./docs/images/playbooks.png) |
| **Integrations** (Slack, Teams, PagerDuty, Opsgenie, email, Jira, GitHub, webhooks, containment through your automation; secrets write-only)<br>![Integrations](./docs/images/integrations.png) | **Reports** (alerts, case response and SLAs, coverage, retention, automation; PDF, CSV, ATT&CK Navigator layer, emailed on a schedule)<br>![Reports](./docs/images/reports.png) |
| **Roles & access** (custom roles add permissions and can limit which services' logs their holders see, enforced by ClickHouse on every query)<br>![Roles and access](./docs/images/roles.png) | **Single sign-on and SCIM** (OIDC per tenant with groups mapped to roles; SCIM 2.0 provisioning)<br>![SSO and SCIM](./docs/images/sso.png) |
| **Self-monitoring** (Prometheus and Grafana for Logforge's own API and ingest: rates, errors, latency, queue, log loss)<br>![Self-monitoring](./docs/images/self-monitoring.png) | **Cancel a running query** (each organization's queries share its plan's slots and memory limit; cancel from the search page or `DELETE /v1/query/running/{id}`)<br>![Cancel a running query](./docs/images/query-cancel.png) |
| **Fleet** (Logforge Collectors: health, Vector and supervisor versions, whether each runs its group's configuration and why not; enrollment tokens; a configuration per group)<br>![Fleet](./docs/images/fleet.png) | **Detection lifecycle** (draft, testing, staged, enabled; an owner and a backtest before staging; staged rules count matches instead of paging; history per rule)<br>![Detection lifecycle](./docs/images/rule-lifecycle.png) |
| **Risk over time** (each entity's risk stored per day; the entity page charts 30 days, the risk list shows the change over a week)<br>![Risk over time](./docs/images/entity-risk-history.png) | **Sign-ins across sources** (one dashboard over every source's sign-ins through the OCSF fields; the users and addresses failing in several)<br>![Sign-ins across sources](./docs/images/overview-sign-ins.png) |

## Contents

- [At a glance](#at-a-glance)
- [Architecture](#architecture)
- [Screenshots](#screenshots)
- [Feature status](#feature-status)
- [Quick start](#quick-start)
- [Authentication](#authentication)
- [API reference](#api-reference)
- [Shipping logs](#shipping-logs)
- [Repository layout](#repository-layout)
- [Configuration](#configuration)
- [Development and testing](#development-and-testing)
- [Contributing](#contributing)
- [License](#license)

---

## Feature status

| Area | Status | Where |
| --- | --- | --- |
| Log ingestion: JSON, batch, OTLP, syslog, nginx, CEF, plain text | ✅ Implemented | `apps/api/routers/ingestion.py`, `parsers.py` |
| Back-pressure (bounded worker pool, `429` + `Retry-After`) | ✅ Implemented | `apps/api/ingest_pipeline.py` |
| Metrics and trace ingestion, APM, service map | ✅ Implemented | `apps/api/routers/observability_api.py` |
| Query: JSON DSL, aggregations, time series | ✅ Implemented | `apps/api/query_engine.py` |
| **LogforgeQL**, a pipe language: `where`, `eval` (35 functions), `stats` (percentiles, distinct counts, ...), `timechart`, `top`, `rare`, `dedup`, `bin`, `eventstats`, `lookup`, `join`, `rex` / `parse` / `json`; `$variables` | ✅ Implemented | `apps/api/logql_pipeline.py`, [reference](./docs/query-language.md) |
| Lookup tables (CSV) and managed lists; saved and scheduled searches with alerts and CSV reports; dashboard panels from queries, with variables | ✅ Implemented | `apps/api/lookup_tables.py`, `apps/api/saved_searches.py`, `apps/api/dashboard_queries.py` |
| Query performance: hourly-count projection for counts by service / level / status, skip indexes, cost estimate and per-plan scan limits | ✅ Implemented (queries reading `attrs` over 100 M events take seconds, see [benchmarks](./docs/benchmarks/README.md)) | `apps/api/query_cost.py`, `config/query_limits.yml` |
| Query isolation per organization: concurrent-query slots across replicas with a short queue (429 after), a memory limit per query by plan, list and cancel running queries | ✅ Implemented | `apps/api/query_isolation.py`, `GET/DELETE /v1/query/running` |
| **Content packs**: Linux, nginx/Apache, AWS CloudTrail and VPC Flow Logs, Okta and Google Workspace, Microsoft Entra ID, Microsoft 365 unified audit, Google Cloud audit logs, GitHub audit, Windows Security and Sysmon, Kubernetes; each with pipelines, rules, searches and a dashboard; plan, install, upgrade (keeping local changes) and remove per tenant; checked in CI against sample data | ✅ Implemented | `packages/packs/`, `apps/api/pack_manager.py`, [guide](./docs/packs.md) |
| **AI foundation**: one provider interface (OpenAI-compatible, Anthropic, Ollama), read-only tools that run with the asker's permissions, citations checked on every answer, redaction before data leaves, per-tenant opt-in, audit log, token budgets and rate limits; off by default, rule-based answers when off | ✅ Implemented (no recorded model evaluations yet) | `apps/api/ai/`, [guide](./docs/ai.md) |
| **AI features**: ask in plain English (LogforgeQL drafts), cited alert and case triage summaries, explain this event, pipeline drafts from sample logs checked by simulation; each works with AI off (rule-based, template or heuristic) | ✅ Implemented (fallbacks evaluated; model evaluations not recorded yet) | `apps/api/ai/`, [guide](./docs/ai.md#features-phase-9) |
| **AI investigation and authoring**: investigation copilot (approved read-only searches, cited timeline, root-cause candidates, reversible pins), detection rules drafted with fixtures and gated by the fixture gate and a backtest, cited case reports, grounded RCA; each works with AI off | ✅ Implemented (fallbacks evaluated; model evaluations not recorded yet) | `apps/api/ai/`, [guide](./docs/ai.md#investigation-and-authoring-phase-10) |
| **Entity analytics (UEBA)**: users, hosts, addresses, services and cloud accounts with first/last seen and relationships; risk scores (decay, rarity, ATT&CK progression across linked entities, intel, anomalies) with their factors; behaviour baselines and peer groups; log pattern clustering (`\| patterns`, new and rare patterns, alerting through saved searches) | ✅ Implemented | `apps/api/entities.py`, `entity_risk.py`, `log_patterns.py`, [guide](./docs/entities.md) |
| **Storage tiers and retention**: hot (local disk), warm (S3-backed ClickHouse volume) and cold (Parquet archives) tiers; per-tenant retention per data type, archived and verified before deletion; archive search with the same query language; rehydration; ingest and storage cost per tenant with projections | ✅ Implemented | `apps/api/storage_tiers.py`, `tier_manager.py`, `storage_costs.py`, [guide](./docs/storage.md) |
| **Response automation**: integrations (Slack, Teams, PagerDuty, Opsgenie, email, Jira, GitHub, webhooks, containment through your own automation) with sealed secrets; YAML playbooks on alerts and cases (enrich, notify, ticket, search, approval), containment only after a person approves; tickets that follow their case both ways; SOC and compliance-evidence (SOC 2, ISO 27001) reports as PDF or CSV, ATT&CK Navigator export, scheduled email | ✅ Implemented | `apps/api/integrations/`, `playbooks/`, `reports.py`, [guide](./docs/response.md) |
| **Enterprise access**: OIDC and SAML 2.0 single sign-on per tenant (PKCE; signed assertions, several IdPs; groups to roles, accounts created on first sign-in); SCIM 2.0 provisioning; custom roles with extra permissions and data scopes (which services' logs a user reads, enforced by ClickHouse); password reset, invitations and email verification by email | ✅ Implemented | `apps/api/sso/`, `scim/`, `custom_roles.py`, `data_scope.py`, [guide](./docs/enterprise.md) |
| **Supply chain and self-monitoring**: dependency audits with a reviewed allowlist, image scans and SBOMs in CI; signed releases (cosign); a threat model; Prometheus and Grafana for Logforge's own metrics | ✅ Implemented (release workflow not run yet) | [security](./docs/security.md), [self-monitoring](./docs/deployment.md#self-monitoring) |
| Alerting: threshold, pattern, anomaly and saved-search rules | ✅ Implemented | `apps/api/alert_engine.py` |
| Notifications: webhook, Slack, email, PagerDuty, Teams, Discord | ✅ Implemented (off by default) | `apps/api/services/notification_service.py` |
| Sigma detection engine: ~300 fixture-verified rules (vendored SigmaHQ + Logforge's own `packages/rules/`) | ✅ Implemented | `apps/api/sigma_engine.py`, `apps/api/content/rules/`, `packages/rules/` |
| Vetted SigmaHQ import: 1,575 rules for Windows (Sysmon, Security, System), CloudTrail, Azure Activity, Okta, GitHub, Google Cloud, Kubernetes and auditd, each translated onto the pack's fields, fired end to end on a raw record through the pack's pipeline and backtested; 256 also replayed in CI on the attack events SigmaHQ recorded for them, every one detected; a rule index keeps detection at 2.3 ms per Windows event with 1,494 rules | ✅ Implemented | `apps/api/sigmahq_import.py`, [guide](./docs/sigmahq.md), [report](./docs/sigmahq-report.md) |
| Correlation rules: thresholds, distinct counts, sums and sequences per entity, windowed across batches | ✅ Implemented | `apps/api/correlation.py`, `packages/rules/correlations/` |
| Rule backtesting over stored logs (7 days / 100 M events in 20–27 s) | ✅ Implemented | `apps/api/backtest.py`, [benchmarks](./docs/benchmarks/backtest.md) |
| Detection tuning: exclusions, throttles, suggestions from false positives | ✅ Implemented | `apps/api/detection_tuning.py` |
| Detection-as-code: sync rules from git through the gate, YAML export | ✅ Implemented | `apps/api/detection_as_code.py`, [guide](./docs/detection-as-code.md) |
| Cases: automatic grouping of alerts, timeline, evidence, merge/split, SLA metrics, audit export | ✅ Implemented | `apps/api/cases.py`, `apps/api/routers/cases_api.py`, [guide](./docs/cases.md) |
| Anomaly detection and forecasting (z-score / EWMA) | ✅ Implemented | `apps/api/services/anomaly_detector.py`, `predictive_analytics_service.py` |
| Multi-tenancy, roles, API keys, quotas, subscription tiers | ✅ Implemented | `tenant_api.py`, `authn_authz_middleware.py`, `config/pricing.yml` |
| Server-sent event streams (metrics, alerts, security, …) | ✅ Implemented | `apps/api/routers/streaming_api.py` |
| Live log tail (`/v1/stream/logs`) | ✅ Implemented | `apps/api/routers/streaming_api.py` |
| MITRE ATT&CK coverage (`/v1/security/mitre-coverage`), shown on the SIEM page | ✅ Implemented | `apps/api/routers/security_api.py` |
| Threat intel and enrichment: abuse.ch, OTX, MISP, STIX and CSV feeds; ingest-time matching; retro-hunting; GeoIP/ASN, asset and user lookups | ✅ Implemented | `apps/api/threat_feeds.py`, `apps/api/ingest_enrichment.py`, [guide](./docs/threat-intel.md) |
| Ingest pipelines: 29 processors (grok, kv, json, CEF, LEEF, date, mask, hash, script, ...), routing by service/condition/header, test against samples, versioned, dead-letter queue with replay; nginx, syslog, CEF and text are built-in pipelines | ✅ Implemented | `apps/api/pipelines.py`, `apps/api/pipeline_processors.py`, [guide](./docs/pipelines.md) |
| Pull connectors: Okta System Log, Microsoft Entra ID, Google Workspace, Microsoft 365 unified audit log, AWS CloudTrail (S3 listing or SQS notifications, also VPC Flow, ALB and any files in S3), Google Cloud Pub/Sub (GCP audit logs), GitHub audit log and any JSON API polled on a schedule, with checkpoints, back-off, health and write-only secrets | ✅ Implemented | `apps/api/connectors/`, [guide](./docs/connectors.md) |
| Syslog receiver: RFC 3164/5424 over UDP, TCP and TLS, with TCP backpressure; posts with an ingest key | ✅ Implemented | `apps/api/syslog_receiver.py`, [guide](./docs/syslog.md) |
| Kafka receiver: consumes your Kafka, Redpanda, MSK, Confluent or Event Hubs topics; offsets committed only after the API accepted a batch; SASL/TLS; compose profile and Helm | ✅ Implemented | `apps/api/kafka_receiver.py`, [guide](./docs/kafka-receiver.md) |
| Collector fleet: enrollment tokens, a narrow key per collector, heartbeats with health and version, configuration per group pushed to collectors, revocation; the Logforge Collector supervisor runs Vector under it; Settings → Fleet | ✅ Implemented | `apps/api/fleet/`, `apps/api/routers/fleet_api.py`, `packages/collector/`, [guide](./docs/fleet.md) |
| Detection lifecycle: draft → testing (fixtures) → staged (backtest; matches counted, not raised) → enabled, with owner, review date and history | ✅ Implemented | `apps/api/rule_lifecycle.py`, [guide](./docs/detection-lifecycle.md) |
| Common schema (OCSF 1.3 with OpenTelemetry names): schema-on-read `ocsf.*` fields in rules and queries; Linux auth, Windows Security and Okta mapped; search-time `rex` / `parse` / `json`; field catalogue and explorer | ✅ Implemented | `apps/api/ocsf_schema.py`, `apps/api/field_catalogue.py`, [guide](./docs/schema.md) |
| Enterprise readiness: SAML 2.0, just-in-time admin and session policies, customer-managed keys (AWS KMS, Azure Key Vault, GCP KMS, Vault), data residency, GDPR purge, an immutable hash-chained audit log, PCI DSS / HIPAA evidence reports, air-gapped install bundles | ✅ Implemented | `apps/api/sso/saml.py`, `apps/api/access/`, `apps/api/cmk.py`, `apps/api/privacy/`, `apps/api/audit_chain.py`, [air-gapped install](./docs/airgap.md) |
| MSSPs: tenant hierarchy with consent-based delegation, shared content with staged rollouts, cross-tenant cases and hunts, white-labelling, usage per tenant | ✅ Implemented | `apps/api/msp/`, [guide](./docs/msp.md) |
| Endpoint visibility: osquery, Falco and Tetragon packs, a Sysmon configuration, osqueryd run by the Collector, Velociraptor quarantine and triage | ✅ Implemented (tested against a fake Velociraptor server; no real-host lab yet) | `packages/packs/osquery/`, `apps/api/integrations/response_velociraptor.py`, [guide](./docs/endpoint.md) |
| Cloud and exposure context: asset inventories (AWS Config, Azure Resource Graph, GCP, Kubernetes, endpoints), findings (Prowler, Trivy, Steampipe, Tenable, Qualys, Wiz, Prisma Cloud), exposure in the risk score, AWS IAM attack paths | ✅ Implemented (shown on synthetic data) | `apps/api/exposure/`, [guide](./docs/exposure.md) |
| Legacy root-cause engine behind `/v1/ai/investigate` and `/v1/ai/analyze-incident` (superseded by the grounded RCA above) | 🟡 Partly placeholder | `apps/api/services/rca_engine.py` |
| Legacy `/v1/ai/*` query and recommendation endpoints (superseded by the AI features above) | 🧪 Keyword templates and canned output | `apps/api/services/ai_service.py` |
| Billing | 🟡 Usage metering and invoices computed, no payment provider | `apps/api/routers/usage_api.py` |
| Tenant web UI (Next.js) | ✅ Screens are wired to the API | `apps/ui/` |
| Platform admin UI (Next.js) | ✅ Tenants, users, usage, audit, billing (monthly run, bill PDFs, rates), features by plan, support tickets | `apps/admin-ui/`, [guide](./docs/admin.md) |

---

## Quick start

### Prerequisites

- Docker with Docker Compose v2
- About 4 GB of free RAM
- `curl` and `jq` for the examples below

### 1. Start the stack

```bash
git clone https://github.com/miteshpant/logforge.git
cd logforge
./deploy.sh
```

The first run compiles MinIO from its official source (`infra/docker/minio/`), which takes a couple of minutes. The upstream image is no longer published on Docker Hub.

| Service | URL / port | Notes |
| --- | --- | --- |
| API | http://localhost:7080 | Interactive docs at http://localhost:7080/docs |
| Tenant UI | http://localhost:3001 | |
| Admin UI | http://localhost:3002 | Platform administration; sign in as a platform admin |
| ClickHouse | http://localhost:8124 (HTTP), `9001` (native) | user `logforge` / `logforge123` |
| MinIO | http://localhost:9004 (console), `9003` (S3 API) | `minio` / `minio123` |
| RedPanda | `19092` (Kafka), `18081` (schema registry), `18082` (HTTP proxy) | |
| Redis | `6379` | |

> ⚠️ These default credentials are for local development only. See [SECURITY.md](./SECURITY.md) before you expose Logforge anywhere.

### 2. Create the first platform admin

```bash
# Get a one-time setup token. It is valid for 24 h and can be used once.
SETUP_TOKEN=$(curl -s -X POST http://localhost:7080/v1/auth/setup/init | jq -r .setup_token)

curl -s -X POST http://localhost:7080/v1/auth/setup \
  -H 'Content-Type: application/json' \
  -d "{\"setup_token\":\"$SETUP_TOKEN\",\"name\":\"Admin\",\"email\":\"admin@example.com\",\"password\":\"Change-Me-Now-123!\"}"
```

Passwords need at least 12 characters, with upper and lower case, a digit and a symbol.

### 3. Log in, create a tenant and send your first log

```bash
TOKEN=$(curl -s -X POST http://localhost:7080/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"admin@example.com","password":"Change-Me-Now-123!"}' | jq -r .access_token)

# Platform admins act on the special "platform" scope
TENANT_ID=$(curl -s -X POST http://localhost:7080/v1/tenants \
  -H "Authorization: Bearer $TOKEN" -H 'X-Customer-ID: platform' \
  -H 'Content-Type: application/json' \
  -d '{"name":"Acme","type":"startup","primary_contact_name":"Ops","primary_contact_email":"ops@example.com"}' \
  | jq -r .tenant_id)

# Ingest a log into that tenant
curl -s -X POST http://localhost:7080/v1/ingest/logs \
  -H "Authorization: Bearer $TOKEN" -H "X-Customer-ID: $TENANT_ID" \
  -H 'Content-Type: application/json' \
  -d '{"service":"checkout","level":"error","msg":"payment declined","attrs":{"order_id":"42"}}'

# Query it back with LogforgeQL. A leading bare word is a full-text search on
# the message, so start with `where` to filter on fields only.
curl -s -X POST http://localhost:7080/v1/query/logql \
  -H "Authorization: Bearer $TOKEN" -H "X-Customer-ID: $TENANT_ID" \
  -H 'Content-Type: application/json' \
  -d '{"query":"where service = \"checkout\" and level = \"error\" | limit 10","since":"1h"}' | jq
```

### 4. Create a tenant user and open the UI

The tenant UI is for tenant users. A platform admin can't log into it, because there is no tenant called `platform`.

```bash
USER_ID=$(curl -s -X POST http://localhost:7080/v1/users \
  -H "Authorization: Bearer $TOKEN" -H 'X-Customer-ID: platform' \
  -H 'Content-Type: application/json' \
  -d '{"name":"Dana Ops","email":"dana@acme.example","password":"Acme-Demo-Pass-123!"}' | jq -r .id)

curl -s -X POST http://localhost:7080/v1/users/$USER_ID/roles \
  -H "Authorization: Bearer $TOKEN" -H 'X-Customer-ID: platform' \
  -H 'Content-Type: application/json' \
  -d "{\"tenant_id\":\"$TENANT_ID\",\"role\":\"tenant_admin\"}"

# New users start as "pending" and can't log in (403) until activated
curl -s -X PUT http://localhost:7080/v1/users/$USER_ID \
  -H "Authorization: Bearer $TOKEN" -H 'X-Customer-ID: platform' \
  -H 'Content-Type: application/json' -d '{"status":"active"}'
```

Open http://localhost:3001 and sign in as `dana@acme.example`.

`python scripts/bootstrap_demo.py` runs steps 2–4 for you (idempotently) and also puts the tenant on the enterprise plan.

New tenants start on the `startup` plan, which doesn't include batch ingestion (`/v1/ingest/logs/batch` returns `403 feature_not_subscribed`). A platform admin can change a tenant's plan with `PUT /v1/admin/tenants/{tenant_id}/subscription`.

**Useful commands:** `make logs`, `make down`, `make clean` (this also deletes volumes), `make health`.

---

## Authentication

Every request outside a small public set (`/health`, `/docs`, `/openapi.json`, `/v1/auth/login`, `/v1/auth/setup*`, …) needs `Authorization: Bearer <token>`.

| Token type | How to get it | Tenant selection |
| --- | --- | --- |
| **JWT** (contains `.`) | `POST /v1/auth/login` (refresh with `POST /v1/auth/refresh`) | **Required** `X-Customer-ID: <tenant_id>` header (`platform` for platform-wide admin calls). Server-sent event streams accept `?token=…&customer_id=…`. |
| **API key** (`lf_…`) | `POST /v1/enterprise/auth/api-keys` | Taken from the key, so no header is needed. Use this for log shippers. |

**Roles:**

- **Platform:** `super_admin`, `admin`, `support_admin`, `billing_admin`.
- **Tenant:** `tenant_admin`, `security_analyst`, `devops_engineer`, `compliance_officer`, `viewer`.

Each endpoint is mapped to a permission such as `logs:write:tenant` in `apps/api/authn_authz_middleware.py`.

---

## API reference

The API has **427 paths (515 operations)**. The OpenAPI 3.1 spec is generated from the code and committed in two equivalent forms:

- **[`docs/api/openapi.yaml`](./docs/api/openapi.yaml)** and **[`docs/api/openapi.json`](./docs/api/openapi.json)**. Import either into Postman, Insomnia or Swagger Editor, or generate a client with `openapi-generator`. GitHub displays these files as source rather than as rendered API docs.
- **Hosted docs:** once GitHub Pages is enabled, the [Publish docs](./.github/workflows/pages.yml) workflow builds the documentation site at `https://miteshpant.github.io/Logforge/` (MkDocs, from `docs/`), with the Redoc API reference at `/api/` and both spec files alongside it.
- **On a running stack:** Swagger UI at http://localhost:7080/docs and ReDoc at http://localhost:7080/redoc.

If you change an endpoint, regenerate both files. CI fails when either is stale:

```bash
pip install -r apps/api/requirements.txt
python scripts/export_openapi.py
```

---

## Shipping logs

Ready-made Vector and Fluent Bit configurations are in [`packages/shipper-recipes/`](./packages/shipper-recipes/). Point them at `/v1/ingest/logs/batch` and authenticate with an `lf_` API key. For a source a [content pack](./docs/packs.md) covers, send its logs with the service names the pack lists (for Linux, `vector/vector-linux-pack.toml` does). Batch ingestion needs a plan that includes the `ingestion.batch` feature; the default `startup` plan doesn't.

---

## Repository layout

```
apps/
  api/                FastAPI backend (Python 3.12)
    routers/          HTTP endpoints, one file per area
    services/ dao/    Business logic and ClickHouse access
    events/           Kafka publishers, consumers, handlers
    config/           Field mappings, topics (events.yml), pricing, quotas, MITRE catalogue
    content/rules/    Vendored SigmaHQ detection rules (DRL 1.1)
  ui/                 Tenant web UI (Next.js 15)
  admin-ui/           Platform admin UI (Next.js 15)
packages/
  rules/              Logforge's own Sigma rules, correlation bundles and content pack (loaded at startup)
  packs/              Source content packs: pipelines, rules, searches, dashboards, samples (docs/packs.md)
  shipper-recipes/    Vector and Fluent Bit configs
infra/docker/         compose.yml, ClickHouse schema (init_simple.sql) and migrations
config/               Storage deployment profiles (S3, GCS, MinIO, GovCloud)
docs/                 API spec, architecture map, roadmap, enhancement log
scripts/              Developer tooling (OpenAPI export)
tests/                pytest suites (tests/routes_tests needs live infrastructure)
```

The `*.py` scripts at the repository root (`simulate_tenant_logs.py`, `data_generator.py`, `test_*_flow.py`, …) are manual load and integration scripts that run against a live stack. pytest does not collect them. Configure them with the `LOGFORGE_*` variables listed in [CONTRIBUTING.md](./CONTRIBUTING.md).

---

## Configuration

These are the main environment variables for the API. In development none of them is required.

| Variable | Purpose |
| --- | --- |
| `ENVIRONMENT` | `development` (default). In `production`, `staging` and similar, startup **fails** if any of the next three are left at their weak defaults. |
| `JWT_SECRET` | Key used to sign JWTs. |
| `CLICKHOUSE_HOST` / `CLICKHOUSE_PORT` / `CLICKHOUSE_PASSWORD` | ClickHouse connection. Outside Docker use `localhost` / `8124`. |
| `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` | Object storage credentials. |
| `LOGFORGE_SECRET_KEY` | Encrypts stored notification-channel credentials. |
| `LOGFORGE_NOTIFICATIONS_ENABLED` | Turns on automatic alert delivery (off by default). |
| `LOGFORGE_MAX_QUERY_WINDOW_DAYS` | Widest query time range allowed (default 31). |
| `THREAT_INTEL_ENABLED` | Turns on the legacy detection-time IOC enricher (off by default). Ingest-time matching runs whenever a tenant has indicators. |
| `THREAT_FEEDS_SCHEDULER` | `off` stops scheduled feed fetches in this process (on by default). |
| `ABUSECH_AUTH_KEY` / `OTX_API_KEY` | API keys for the URLhaus/ThreatFox and OTX feeds; read from the environment, never stored. |
| `GEOIP_CITY_CSV` / `GEOIP_ASN_CSV` / `ASSETS_CSV` / `USERS_CSV` / `REVERSE_DNS` | Enrichment files and options; see the [threat-intel guide](./docs/threat-intel.md#enrichment-processors). |
| `QUOTA_RESET_*` | Quota reset schedule; see [`.env.quota.example`](./.env.quota.example). |

---

## Development and testing

```bash
# API: unit tests that need no infrastructure (the same set CI runs). Run from the repo root.
python -m venv .venv && . .venv/bin/activate
pip install -r apps/api/requirements.txt
pytest tests/ --ignore=tests/routes_tests

# API: route tests (need the Docker stack running)
pytest tests/routes_tests

# API with hot reload against the Docker infrastructure
cd apps/api && CLICKHOUSE_HOST=localhost CLICKHOUSE_PORT=8124 uvicorn main:app --reload --port 7080

# Tenant UI (deploy.sh serves a production build on :3001; for hot reload in
# Docker add the dev override:
#   docker compose -f infra/docker/compose.yml -f infra/docker/compose.dev.yml up -d)
cd apps/ui && npm install && npm run dev        # http://localhost:3000
cd apps/ui && npx playwright test               # E2E; needs a running API
# Against the compose stack, after `python scripts/bootstrap_demo.py`:
#   PLAYWRIGHT_BASE_URL=http://localhost:3001 npx playwright test --project=chromium tests/0[5-8]-*.spec.ts

# Admin UI
cd apps/admin-ui && npm install && npm run dev  # http://localhost:3002
```

CI ([`.github/workflows/ci.yml`](./.github/workflows/ci.yml)) runs on every pull request:

- API tests and the OpenAPI freshness check
- Route tests and Playwright end-to-end tests against the full Docker stack
- Ruff lint
- pip-audit, bandit and gitleaks
- Production builds of both UIs

---

## Contributing

Contributions are welcome! Here is the short version:

1. **Fork** the repo (or create a branch if you have write access). Branch off `main`.
2. Make your change, add tests, and regenerate the OpenAPI spec if you touched the API.
3. **Open a pull request against `main`.** `main` is protected: every change needs a passing CI run and an approving review from a maintainer, and nobody pushes to it directly.

Read [CONTRIBUTING.md](./CONTRIBUTING.md) for details ([CHANGELOG](./CHANGELOG.md), [support](./SUPPORT.md), [releases and upgrades](./docs/releases.md), [trademarks](./TRADEMARKS.md)), and see [docs/ROADMAP.md](./docs/ROADMAP.md) for concrete, scoped tasks, including good first issues. Please follow the [Code of Conduct](./CODE_OF_CONDUCT.md). Report security issues privately as described in [SECURITY.md](./SECURITY.md).

---

## License

Logforge is source-available under the [Business Source License 1.1](./LICENSE).
In plain terms ([LICENSING.md](./LICENSING.md)):

- **Free**: evaluation, development and testing at any scale, and production
  use up to **50 GB/day** of ingest (30-day average), for one organization
  and one tenant, not offered to others as a service. No key or
  registration.
- **Commercial license**: production above 50 GB/day, several tenants, or
  offering Logforge to others (managed SIEM/SOC, MSSP, hosting, embedding).
- **Each version becomes Apache 2.0** four years after its release.
  Versions up to and including commit `b3d3fc0` were released under Apache
  2.0 and stay under it.

Contributions are accepted under the [Contributor License Agreement](./CLA.md).
The vendored SigmaHQ rules in `apps/api/content/rules/` remain under the [Detection Rule License 1.1](./apps/api/content/rules/LICENSE).
