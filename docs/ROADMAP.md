# Roadmap and where to help

These tasks are concrete and scoped, and each was checked against the code. To
claim one, open an issue (or comment on an existing one) so nobody duplicates
the work. Items marked **good first issue** are self-contained and need little
knowledge of the system.

The long-range product plan (phased path to a unified, AI-assisted security
and observability platform) is in [PLATFORM_ROADMAP.md](./PLATFORM_ROADMAP.md).
Where it goes next, to an enterprise product (scale, data coverage,
response, enterprise readiness, MSSP), is in the
[enterprise plan](./ENTERPRISE_PLAN.md).
This file lists the short, claimable tasks.

A full code analysis (architecture, security, quality, priorities) is in
[CODE_ANALYSIS.md](./CODE_ANALYSIS.md). Historical design notes and the full
enhancement log are in
[ENHANCEMENTS.md](./ENHANCEMENTS.md). Its `Status` column is out of date: many
of those tickets are already fixed in the code (look for `LF-0xx` / `ENH-0xx`
markers).

## Blocked: needs something from outside the repository

These can't be finished by changing code alone. Each is also tagged
**Blocked** where it appears below.

| Item | What it needs |
|---|---|
| Record real model answers for the AI evaluations (Phases 8, 9, 10), so the CI gates start enforcing | An LLM provider API key, and someone to pay for the runs |
| Enable AI in production | A human sign-off of the [AI security review](./security.md) by someone other than its author |
| Live URLhaus and ThreatFox feeds | An abuse.ch Auth-Key (anonymous downloads return 410) |
| Independent risk scenarios, copilot scenarios, analysts' own NL2Query questions, an analyst-rated triage set, held-out sample formats | People other than the authors of the scoring, signals and drafter: evaluations written by the author grade their own homework |
| Ingest throughput and cost on dedicated nodes | Dedicated hardware: every figure so far is from one shared 4-vCPU host |
| ServiceNow and Linear ticket sync; Slack and Teams interactive approvals; Okta, Entra ID and AWS containment connectors | Test instances or accounts for each service to develop and test against |
| A 24-hour soak of the correlation engine | A host that can run for a day; the CI soak is 200k events |
| The first release and `cosign verify` | A maintainer pushing the first version tag |

## Bugs and gaps

- **One tenant's ingest: 591 events/s through detection on one 4-vCPU host**
  (the measured numbers on dedicated nodes are **Blocked:** dedicated
  hardware) ([benchmarks](./benchmarks/README.md#worker-fixes-2026-11-28)).
  Done: separate workers (`LOGFORGE_ROLE=worker`); the API only queues
  ingest; rules compiled once per batch; inserts off the worker's event loop
  (was 188/s). Correlation state can be shared in Redis, so one tenant
  can use many workers (`LOGFORGE_SPREAD_TENANTS`,
  [deployment](./deployment.md)).
- ~~**The normalizer maps `hostname` onto the DNS `query` field**~~: done;
  the mapping is gone and the detection evaluation in CI still passes.
- **Detection engine follow-ups from Phase 1**
  ([platform roadmap](./PLATFORM_ROADMAP.md)): ~~sequence rules have no `until`
  (abort) condition~~ (done: `until:` rules abandon a group's partial
  sequence); ~~no correlation over alerts~~ (done: correlations can
  reference `alerts`, e.g. the shipped "3+ techniques on one host in an
  hour"); git sync is push-from-CI only (no server-side
  pull on a schedule or webhook); synced correlations can't reference the
  shipped library; the streaming state has a 200k-event soak test, not a
  24 h one (**Blocked:** a host that runs for a day); correlation state is per process (lost on restart, not shared
  between API replicas).
- **Cases follow-ups from Phase 2**
  ([platform roadmap](./PLATFORM_ROADMAP.md)): ~~merge and split need UI~~
  (done: pick alerts to split off, merge another open case, on the case page); ~~@mentions are recorded on notes but not delivered~~
  (done: a bell in the header and email, also for assignments); ~~"create
  case" should be available wherever an alert is shown~~ (done: SIEM
  dashboard and Centrum incidents, whose Acknowledge and Resolve buttons
  also work now); a case
  per host splits lateral movement across hosts (link source and
  destination hosts); ~~the grouping lock is per API process~~ (done: a Redis
  lock per tenant and entity, with the local lock as fallback); ~~SLA targets
  should be configurable per tenant~~ (done: Cases page, `/v1/security/cases/sla`).
- **Threat-intel follow-ups from Phase 3**
  ([guide](./threat-intel.md)): URLhaus and ThreatFox need an abuse.ch
  Auth-Key (anonymous downloads return 410; **Blocked:** a key), so those feeds have only been
  tested against fixtures, never live; in the reference compose setup the
  API container has no outbound DNS, so feed fetches fail until egress is
  allowed; matching is an in-memory index per API process (no ClickHouse
  dictionary), and each replica reloads it separately; MISP and TAXII are
  read as exported documents (no live MISP API, no TAXII collection
  paging); GeoIP has been tested with DB-IP-format fixtures, not the full
  download; impossible-travel rules (which need GeoIP) are still to be
  written; matches are stamped as `attrs.threat`, not ECS
  `threat.indicator.*`.
- **Ingest pipeline follow-ups from Phase 4** ([guide](./pipelines.md)):
  `route` only records a destination in `attrs.route` (separate tables
  and retention tiers are not implemented); pipeline metrics are per API
  process and reset on restart; the editor takes processors as JSON, with
  no form-based builder; the OTLP and JSON parsers and the normalizer's
  field mappings (`field_mapping.yml`, schema registry) are not expressed
  as pipelines yet, only nginx, syslog, CEF and text are; the legacy
  parser classes remain as the reference for the parity tests; the runner
  costs about 39 µs per event against the processors' 22 µs (stats are
  taken per step and each routed event is snapshotted for the dead-letter
  queue), which could be trimmed.
- **Common schema follow-ups from Phase 5** ([guide](./schema.md)): only
  OCSF Authentication has source mappings (Linux sshd, Windows Security,
  Okta); Process Activity, Network Activity, HTTP Activity and DNS have
  only the generic field mapping, with no class, activity or status. The
  shipped Sigma and Logforge rules still use today's field names (the
  Sigma field mapping covers them) and aren't migrated to `ocsf.*`.
  Dashboards aren't migrated either. The field catalogue is computed from
  a sample of the latest events per request (cached 60 s), not a
  persistent per-tenant index with type history. LogforgeQL extraction
  uses RE2, so no lookaround or backreferences, and allows at most 32
  extracted fields per query.
- **Enterprise follow-ups from Phase 14** ([enterprise access](./enterprise.md), [security](./security.md)):
  - ~~**Next.js 15.5+ for both UIs**~~: done. Both run Next.js 15.5.29 and
    React 19; the audit allowlist and `trivyignore` are empty.
  - **SAML** sign-in. (MFA is done: TOTP with backup codes, enforced at
    sign-in; see [enterprise.md](./enterprise.md#two-step-sign-in-totp).)
  - ~~**Data scopes for traces, metrics and alerts**, archive search under a
    scope~~: done. Traces, metrics, the topology and security events are
    filtered by service; alert instances are hidden under a scope (they don't
    record their services); archive reads carry the filter. Field-level
    masking is done too ([masked fields](./enterprise.md#masked-fields)). Still
    open: alerts filtered rather than hidden, and masking values inside free
    text (use an ingest `mask` processor for that).
  - ~~**API key scopes**~~: done; a key's permissions are checked on every
    route ([security](./security.md)).
  - ~~**Authentication on `/metrics`**~~: done; set `LOGFORGE_METRICS_TOKEN`
    ([self-monitoring](./deployment.md#self-monitoring)).
  - **Run the release workflow** on the first tag, and check `cosign verify`.
    **Blocked:** a maintainer pushing the first version tag.
  - ~~**Admin UI** billing, features and support pages~~: done. Billing
    (bills across tenants, an idempotent server-side monthly run, bill PDFs,
    feature rates), features by plan, and support tickets that tenant
    members open and platform admins answer ([platform administration](./admin.md)).
  - ~~**Retire the Enterprise RBAC and OIDC-config routes**~~: done. They,
    `/v1/enterprise/auth/providers` and `/v1/enterprise/auth/mfa/setup` answer
    410 Gone naming `/v1/roles/custom`, `/v1/sso/providers` or `/v1/auth/mfa`.
- **Response follow-ups from Phase 13** ([response automation](./response.md)):
  - ~~**Compliance reports**~~: done. `GET /v1/reports/compliance` (JSON,
    CSV, PDF) gives evidence for named SOC 2 and ISO 27001 controls: access
    review with MFA and last sign-in, API keys, audit trail, retention,
    legal holds and incident response ([reports](./response.md#reports)).
  - **More ticket systems with sync:** ServiceNow and Linear. Today they
    can only be reached by a webhook action. **Blocked:** test instances.
  - **Approve from Slack or Teams** (interactive messages), with the same
    role check as in Logforge. **Blocked:** a Slack app and a Teams tenant
    to test against.
  - **Built-in containment connectors** (Okta and Entra ID user disable,
    AWS security groups), each behind an approval. **Blocked:** test
    tenants and an AWS account.
  - ~~**Branches and parallel steps in playbooks**, and a run history kept
    longer than 180 days~~: done (step `if`, `parallel` groups; runs kept 400
    days).
  - ~~**A Unicode font in the PDF report**~~: done (embedded DejaVu when a
    report has non-Latin-1 text). Still open: CJK, and subsetting the fonts
    to shrink those PDFs.
  - ~~**Retire the older `/v1/enterprise/integrations` API**~~: done; it answers
    410 Gone naming `/v1/integrations`. Its tables (`integrations_mt`,
    `enterprise_integrations_mt`) are kept: dropping them deletes data, so it
    is left to an explicit migration once deployments have checked them.
- **Storage and scale follow-ups from Phase 12** ([storage](./storage.md), [deployment](./deployment.md)):
  - **Ingest throughput, for the cost target:**
    - measure per-replica throughput on dedicated nodes;
    - run several uvicorn workers per pod;
    - move the log consumer out of the API process.

    The reference architecture needs 18 API replicas at today's 343 events/s.
  - ~~**Exactly-once ingest**~~: done. Every log insert carries an
    `insert_deduplication_token` derived from the batch's content (not from
    `ingested_at`, which a redelivery restamps), and both log tables keep a
    1000-insert deduplication window (migration 038): a retried or redelivered
    batch is stored once. Not re-run: the HA chaos test that counted 60
    duplicate rows.
  - **ClickHouse 24.x:** a production-ready Replicated database that
    converts MergeTree tables itself, so `REPLICATED_ENGINES` can go.
  - ~~**Bind mutation timestamps as parameters.**~~ Done: 15 mutations
    bind the time (`mutation_time.now_param`), the HA profile no longer sets
    `allow_nondeterministic_mutations`, and a test fails if a mutation
    calls `now()` again.
  - **Three Keepers and three Redpanda brokers in the HA compose**, and the
    chaos test killing them too.
  - ~~**Install the Helm chart on a real cluster in CI** (kind)~~: done
    (`.github/workflows/helm-kind.yml`: install, ingest and query back,
    rolling upgrade under traffic with 424/424 events stored). Open:
    publish the images the chart names.
  - **Exact per-tenant hot/warm sizes:** tenants share parts, so they're
    estimated from rows by age.
- **Entity analytics follow-ups from Phase 11** ([guide](./entities.md)):
  - **Stored risk:** keep each entity's daily risk, so pages show how it
    moved and ranking doesn't recompute 14 days of alerts.
  - **Learned peer groups:** cluster by role (hosts used, services) instead
    of comparing with every entity of a type.
  - **Baselines for every entity in the ranking**, not just the top 30.
  - **Patterns at scale:** cluster in a background job per service and keep
    templates, so `| patterns` covers more than 1 M lines.
  - **Independent scenarios:** risk scenarios written by someone other than
    the author of the scoring. **Blocked:** another author.
- **AI follow-ups from Phase 10** ([guide](./ai.md#investigation-and-authoring-phase-10)):
  - **Record the models:** `record_copilot.py` (needs ClickHouse) and
    `record_rule_draft.py`, then commit the recordings and baselines.
    **Blocked:** an LLM API key.
  - **Unseen attacks:** add copilot scenarios and drafting behaviours written
    by someone other than the author of the signals and the drafter.
    **Blocked:** another author.
  - **Signals beyond keywords:** use rarity (first time a process, domain or
    address is seen for a host or user) so roots with no known signal, like
    a payload download, are found.
  - **Case report evaluation:** a labelled set with required facts.
  - **Drafting:** count and correlation rules are out of scope for drafts.
- **AI follow-ups from Phase 9** ([guide](./ai.md#features-phase-9)):
  - **Record the models:** run `tests/eval/ai/record_nl2query_exec.py`,
    `record_triage.py`, `record_pipeline_draft.py` and `record_explain.py`
    with a provider (needs an API key and, for the first, ClickHouse) and
    commit the recordings and baselines. Then check plain-English queries
    against the ≥ 85% target. **Blocked:** an LLM API key.
  - **Rate triage:** build an analyst-rated set (helpfulness and factual
    accuracy) for triage summaries. **Blocked:** analysts to rate them.
  - **Real questions:** add analysts' own questions to the NL2Query sets
    beside the templated ones. **Blocked:** analysts' questions.
  - **Held-out formats:** add sample files the drafter and the explain
    reference were not developed against. **Blocked:** samples from
    someone other than their author.
  - **Replace the old services:** move `/v1/ai/query` and the AI service's
    template answers onto the Phase 9 features.
  - **Explain gaps:** epoch timestamps aren't recognised by the pipeline
    drafter; ATT&CK techniques with several tactics show one.
- **AI follow-ups from Phase 8** ([guide](./ai.md)):
  - **Record the evaluations:** record a real model's answers for `nl2query`
    and `summaries` (`tests/eval/ai/run_ai_eval.py --record`, needs an API
    key) and commit the baseline, so the CI gate starts enforcing.
    **Blocked:** an LLM API key.
  - ~~**Share the limits.**~~ Done: the rate limit is a Redis counter per
    tenant and minute shared by all replicas (per process only while Redis
    is down). The budget check already re-reads the month's usage from the
    audit log before every model call.
  - ~~**Redact renamed values**~~: done. The AI's query tool refuses a query
    that names a redacted field (the tenant's `redact_fields` or the asker's
    masked fields), so a value can't come back under another name.
  - ~~**Enforce API key scopes**~~: done; checked on every route.
  - ~~**Fix the rule-based NLQ.**~~ Done: per-intent permission checks,
    every value bound as a parameter, refused under a data scope, and open
    to `ai:read` again. Its latency question read a column that doesn't
    exist and now reads trace spans.
  - **Get a human sign-off** of the security review before enabling AI in
    production. **Blocked:** a reviewer other than its author.
- **Content pack follow-ups from Phase 7** ([guide](./packs.md)): packs
  come only from the catalogue shipped with the deployment; add a registry
  (or git source) with signed packs, and per-tenant uploads. An install that
  fails part-way is not rolled back: objects written so far stay and no
  manifest is saved, so the next plan reports them as conflicts. Let the
  installer choose which rules to enable. An object kept when a pack is
  removed shows as a conflict on reinstall; offer to adopt it. Windows
  events must arrive as JSON (NXLog or Winlogbeat), not XML or WEF; the
  Workspace pipeline reads only the first event of an activity; CRI partial
  lines are not joined. Good first issues: more packs (PostgreSQL, MySQL,
  Cisco ASA, Palo Alto, Fortinet, Microsoft 365, Azure activity, GCP audit,
  GitHub audit, Cloudflare), each from `packages/packs/_template`.
- **Query language follow-ups from Phase 6** ([reference](./query-language.md)):
  done: frequently queried attributes are promoted to columns the compiler
  reads instead of the JSON (2.5–10× faster at 100 M events,
  [benchmarks](./benchmarks/README.md#promoted-attributes-at-100-m-rows-2026-11-28)).
  Open: keys that aren't promoted still scan every event's JSON; choose
  promoted keys per tenant from query statistics; 5 of the 30 analyst
  questions (joins, `eventstats`, lookups) still take over 5 s. The hourly counts cover only
  service, level and status (not host or attributes). `join` reads at most
  50,000 subsearch rows and keeps one row per key. ~~The saved-search
  scheduler runs inside each API process~~ (done: saved searches, scheduled
  reports, ticket sync and playbook dispatch take a Redis lease per tick, so
  one replica runs each tick). Dashboard
  panels have one query each and no per-panel time range. The query builder
  writes `where`, `stats`, `timechart`, `sort` and `head` only. Queries the
  first LogforgeQL accepted still run on the original engine.
- ~~**Per-request quota mutations.**~~ Done: usage is appended to
  `quota_usage_events_mt` (migration 036) and read through `tenant_quotas_v`,
  which adds it to the stored baseline since the last reset. No mutation per
  request, and concurrent requests no longer lose increments (10 concurrent
  calls counted 10). Not re-measured: whether this removes the run-to-run
  swings in the end-to-end ingest benchmarks.
- ~~**OpenTelemetry metric aliases ignore units.**~~ Done: values are
  converted to the canonical unit, from the unit they were sent with (`1` to
  `%`, `s`/`us`/`ns` to `ms`) or a per-alias factor in
  `metric_name_mappings.yml` (`system.cpu.utilization` x100). The original
  value and unit are kept on the record.

## Remove demo / fake data from the UI

- ~~The admin UI `billing`, `features` and `support` pages are "Coming soon"
  placeholders~~: done ([platform administration](./admin.md)).

## Features

- ~~**Threat-intel feed clients**~~: done in Phase 3 (abuse.ch, MISP and
  STIX/TAXII exports, CSV and plain lists; [threat intel](./threat-intel.md)).
  Still open: a live MISP API client and TAXII collection paging, and OTX.
- ~~**Pluggable LLM backend**~~: done in Phase 8 (a provider interface chosen
  per tenant, none enabled by default; [AI](./ai.md)). The older keyword
  templates of `/v1/ai/query` remain (see the Phase 9 follow-ups).
- A dead-letter queue for the event bus; OpenTelemetry self-tracing (Grafana
  dashboards for Logforge's own metrics came in Phase 14).

## Recently completed

For reference, these were on this list and are now done:

- `logforge_pe001-privilege-escalation` no longer fires on every successful
  `sudo` (0 false positives on the benign corpus, down from 127); sudo
  abuse is covered by `lf-c-sudo-failure-burst`.
- Rules for the four detection gaps the evaluation found: T1105, T1059.004,
  T1569.002 and T1069.002.
- Pattern alert rules in the `conditions` list format now match.
- `logs_raw_mt.attrs` stores only the caller's attributes.
- Tenant metric names are listed in the Metrics Explorer
  (`GET /v1/observability/metrics/names`).
- The query result cache key includes an engine fingerprint.
- Route tests are collected by pytest (216 tests) and run in CI against the
  compose stack; Playwright specs 05–08 run in CI too.
- Duplicate `GET /v1/tenants/{tenant_id}/usage` route removed.
- `GET /v1/stream/logs` live tail endpoint.
- Playwright global setup, Makefile auth, and a single ClickHouse settings
  source.
- Ingestion `500`s no longer leak exception text.
- Dead root scripts and the unmounted `events_api` router deleted.
- Dashboard editor and security pages no longer fake data or successes;
  `AiChatAssistant.tsx` deleted.
- `GET /v1/security/mitre-coverage` and `/v1/security/mitre-attack/techniques`;
  the SIEM page uses the server-side matrix.
- Setup tokens are persisted (hashed) in ClickHouse.
- `packages/rules/` is loaded at startup through the fixture gate.
- Shipper recipes authenticate, use `/v1/ingest/logs/batch` (which now accepts
  a bare JSON array), and a Fluentd recipe exists.
- Production UI images, the admin UI in compose and `deploy.sh`, and Python
  3.12 in the API image.
- The OpenAPI spec is also published as `docs/api/openapi.yaml`.
- `count()` rules load through batch fixtures (the brute-force rule now fires),
  and Sigma rules see fields kept under `attrs`.
- Failed UI mutations reject (`ApiError`), every call site is checked by a
  test, and `get()` no longer drops `{ params }` filters.
- Playwright specs 01–04 rewritten; the whole suite (43 tests) runs in CI.
- gzip-compressed request bodies are accepted (bounded), and the shipper
  recipes compress.
- The admin login page no longer shows non-existent demo credentials, and the
  admin UI is branded Logforge (it said "MrLogSec").
