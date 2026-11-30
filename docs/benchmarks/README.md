# Performance benchmarks

Measured with [`tests/bench/perf_bench.py`](https://github.com/miteshpant/Logforge/blob/main/tests/bench/perf_bench.py)
against a running compose stack, in a dedicated benchmark tenant so synthetic
rows never reach real data. Each release should add a results file here and a
row to the history table.

## How to run

```bash
# once: a tenant and user just for benchmarks
TENANT_NAME=Bench DEMO_USER_NAME="Bench Runner" DEMO_USER_EMAIL=bench@bench.example \
  DEMO_USER_PASSWORD='Bench-Pass-123!' python scripts/bootstrap_demo.py

BENCH_EMAIL=bench@bench.example BENCH_PASSWORD='Bench-Pass-123!' \
  python tests/bench/perf_bench.py --rows 1000000 10000000 --out docs/benchmarks/<date>-<setup>.json
```

What it measures:

| Metric | How |
|---|---|
| Ingest throughput | 50 batches of 1,000 events posted back to back to `/v1/ingest/logs/batch` by one client |
| Ingest → searchable | Time from posting one log until `GET /v1/logs` returns it |
| Query latency | 20 runs each of five fixed queries, p50/p95, after seeding the tenant to each dataset size directly in ClickHouse. Result-cached endpoints get a distinct window per run, so the cache is not measured |

## Baseline: 2026-11-17, single node

Setup: the compose stack on one 4-vCPU VM (API, ClickHouse, Redpanda, Redis
and MinIO sharing it); API container in its default single-process mode.
Raw results: [`2026-11-17-single-node.json`](./2026-11-17-single-node.json).

### Ingest

| Metric | Result |
|---|---|
| Sustained ingest, one client, 1,000-event batches | **277 events/s** (50,000 events in 180 s) |
| A single 1,000-event batch on an idle stack | 60–95 ms (≈ 11,000–16,000 events/s if sustained) |
| Ingest → searchable | **36.8 s** |

The gap between the single-batch and the sustained numbers is the main
finding. Under sustained load the API container sits at ~100% CPU while
ClickHouse is at ~2%, and request latency climbs from ~0.1 s to several
seconds. Post-ingest work (normalisation and running ~274 detection rules on
every event) runs inside the same single Python process that serves requests.
That is the likely bottleneck; it has not been profiled yet. Profiling the
ingest path, moving detection to separate workers and running the API with
multiple workers are tracked in [ROADMAP.md](../ROADMAP.md).

### Ingest workers: 2026-11-28

Phase 1.1 of the [enterprise plan](../ENTERPRISE_PLAN.md): the API only
accepts and queues ingest (`LOGFORGE_ROLE=api`); separate workers
(`LOGFORGE_ROLE=worker`) consume it, run pipelines and detection and write to
ClickHouse. 8 concurrent writers, 500-event batches, ~45 s, on the same
4-vCPU host as everything else (`tests/bench/ingest_bench.py --writers 8
--seconds 45`). Raw results:
[`2026-11-28-ingest-workers.json`](./2026-11-28-ingest-workers.json).

One tenant; "fully processed" is when detection (~300 Sigma rules and
correlation) has also caught up, the consumer group's lag back at 0.

| Setup | Accepted | Stored | Fully processed | Events | Failed requests |
|---|---|---|---|---|---|
| One process (`all`) | 284/s | 209/s | not measured | 15,500 | 8 |
| API + 1 worker | 3,847/s | 742/s | **180/s** (in 971 s) | 175,000 | 0 |
| API + 2 workers | 3,490/s | 908/s | **188/s** (in 849 s) | 160,000 | 0 |

Every accepted event was stored and went through detection. What changed:

- **The API no longer falls over under load.** It answers once the broker
  has the batch: it accepts 3,500–3,800 events/s with no failed request,
  where the single process accepted 284/s and failed 8 requests. Bursts
  queue in Redpanda instead of timing out at the client.
- **Detection is the limit: ~180–190 events/s for one tenant** on this
  host. A 500-event batch takes about 1.5 s of CPU in the Sigma stage.
  Storage keeps up well ahead of it.
- **A second worker doesn't speed up one tenant.** A tenant's correlation
  state lives in one worker's memory, so all its events go to one
  partition and one worker; more workers serve more tenants in parallel.
  Spreading a tenant's storage batches over partitions was tried and was
  slower here (378 events/s stored): the worker with the tenant's detection
  partition also got storage partitions.

### Worker fixes: 2026-11-28

Profiling the worker then found two things, fixed in this order (same setup,
API + 2 workers, one tenant; raw results under `after_worker_fixes` in the
JSON):

1. **Each rule was rebuilt and each condition re-parsed for every event**:
   500 events × 311 rules = 147,500 rule conversions and condition parses
   per batch, ~65% of the Sigma stage. Now once per batch (conditions
   cached). The Sigma stage went from **1.98 s to 0.46 s** per 500-event
   batch (`tests/bench/sigma_batch_profile.py`; before and after in
   [profiles/](./profiles/2026-11-28-sigma-stage.txt)). The detection
   evaluation shows no change in what is detected. End to end it changed
   nothing on its own (178 events/s): the worker was waiting, not computing.
2. **ClickHouse inserts ran on the worker's event loop.** A sampling
   profile of the worker under load (py-spy) showed it ~40% of the time
   blocked in a synchronous `insert` waiting for ClickHouse, with nothing
   else able to run. Client creation and inserts now run in a thread.

| After | Accepted | Stored | Fully processed | Detection caught up |
|---|---|---|---|---|
| Fix 1 | 3,344/s | 505/s | 178/s | 551 s after storage |
| Fixes 1 + 2 | 1,890/s | 612/s | **591/s** | **5 s** after storage |

Detection now keeps up with storage: one tenant goes from 188 to **591
events/s fully processed**, 3.1×, on the same host. Accepted is lower
because the worker now uses the CPU it used to wait out, and the API shares
the 4 vCPUs with it; a deployment gives them separate cores.

Next ([enterprise plan](../ENTERPRISE_PLAN.md) 1.1, open): share
correlation state so one tenant can use many workers, and measure on
dedicated nodes.

Two bugs were found on the way, and these runs include both fixes:

- **Partitioning.** The publisher chose a partition with Python's `hash()`,
  which is salted per process: each API replica and worker sent the same
  tenant to a different partition, and a restart moved it, so a tenant's
  batches reached several workers, each with its own correlation state.
  Earlier runs today (1,530 and 1,884 events/s stored with one and two
  workers, kept under `superseded` in the JSON) were inflated by it. Kafka's
  key partitioner now chooses, the same in every process.
- **Rebalancing.** The first two-worker run stored nothing: a worker
  spending seconds on a batch missed aiokafka's 10 s session timeout, was
  dropped from the consumer group and rejoined, and the group never stopped
  rebalancing. The consumer now uses a 45 s session, 60 s rebalance and
  300 s poll limit (`LOGFORGE_KAFKA_*`).

### Ingest speed: 2026-11-30

The worker was the limit again: at 100% of its core, with the Sigma stage about half of it. Each step below was
profiled under load (py-spy on the worker, ClickHouse's query and part logs), fixed, tested and measured again.
Same setup each time: one tenant with ~315 Sigma rules and correlation, API + 1 worker, 8 writers for 30 s, every
service on one 4-vCPU host whose `logs_raw_mt` already held 109 M rows. "Fully processed" counts until the
detection consumer group's lag was back at 0. Raw results:
[2026-11-30-ingest-speed.json](./2026-11-30-ingest-speed.json).

| After | Accepted | Stored | Fully processed | Detection caught up |
|---|---|---|---|---|
| Before | 2,764/s | 1,684/s | **622/s** | 86.5 s after storage |
| 1. Rules skipped for lack of fields | 2,989/s | 1,755/s | 1,483/s | 8.6 s |
| 2. Field names mapped once; alert logs converted once per batch | 2,402/s | 2,154/s | 1,804/s | 6.5 s |
| 3. Pooled ClickHouse write clients; session activity every 5 min | 3,243/s | 2,663/s | **1,869/s** | 15.1 s |

1. **Rules an event can't match are skipped.** 273 of the tenant's 299 per-event rules couldn't be indexed by
   value (`contains`/`endswith` on `command_line`, `process_name`, ...), so every event was checked against all
   of them. The engine's own matcher now says which fields each selection needs; the condition is evaluated in
   three-valued logic, and a rule is dropped only when it's false whatever its other selections do. Every
   shipped rule on every event we have gives identical matches with and without it
   (`tests/test_rule_presence_filter.py`); the detection suites and evaluation baseline are unchanged. Sigma
   stage per 500 events:

   | Events | Rules | Without | With |
   |---|---|---|---|
   | Web (the benchmark's) | 315 | 0.419 s | 0.013 s (32×) |
   | Network (replay corpus) | 1,924 | 0.456 s | 0.178 s (2.6×) |
   | Other sources (replay corpus) | 1,924 | 0.486 s | 0.316 s (1.5×) |
   | Windows (replay corpus) | 1,924 | 1.885 s | 1.312 s (1.4×) |

   **Windows events against the full SigmaHQ Windows pack stay the heaviest case**: ~380 events/s per core for
   detection alone. They carry the fields the rules test, so few rules can be skipped.
2. **Per-event work done once.** Field mapping worked out each field name's standard name for every field of
   every event (up to ten `re.sub` per unmapped name): now once per name (12.0 → 3.1 ms per 500 events, same
   output). The alert processor turned every log into a dict again for each alert rule, and converted batches
   before checking whether the tenant had any alert rules.
3. **Per-batch and per-request round trips.** The worker created a ClickHouse client for every write (a
   connection and two queries; 2,060 times in one run): clients are now pooled. Every request with a session
   token ran `ALTER TABLE user_sessions_mt UPDATE last_activity`, a mutation that rewrites parts: now at most
   once per 5 minutes per session (idle sign-out keeps its own clock).

The worker now averages 62% of a core. ClickHouse (104% mean, peaks of 334%), the API (51%) and MinIO share the
same 4 vCPUs, so this host is the limit, not the worker. What the ClickHouse logs still show per batch, for later:
about ten single-row inserts (usage, quota, rule state, audit, stats), each a new part to merge; an `entities_mt`
insert of ~100 ms; and the storage-quota job's `SELECT DISTINCT customer_id FROM logs_raw_mt`, a full scan
(2.4 s of CPU) that runs every 30 minutes in each process.

#### Round 2 (issue #23)

| After | Accepted | Stored | Fully processed | Detection caught up |
|---|---|---|---|---|
| Round 1 (above) | 3,243/s | 2,663/s | 1,869/s | 15.1 s after storage |
| Round 2, API + 1 worker | 2,801/s | 2,214/s | **2,045/s** | 2.3 s |
| Round 2, API + 2 workers, tenant spread, correlation in Redis | 2,625/s | 2,282/s | **2,220/s** | 0.1 s |

- **Windows detection.** The value index used only each rule's first required selection (`lf_source`: service,
  channel), so a process-creation event was still evaluated against up to ~940 rules. Now every required
  selection's equalities are indexed (service, channel *and* event_id), and the `endswith` / `startswith` /
  `contains` keys of required selections must be met before a rule is evaluated (suffix and prefix tables, a
  trigram index for substrings, compared as the matcher compares). Field values are cached per event, and the
  index is built once per set of detections (~0.2 s for 1,900 rules, every batch before) and bound to each
  batch's rule objects. 500 Windows events (the pack's fixtures) x 1,924 rules: **2.33 → 1.03 s**, rules
  evaluated per event (median) 164 → 70, identical matches (666); web events unchanged.
- **Per-batch writes.** An alert rule's quiet evaluations are written once a minute with their count instead
  of a read and a write per rule per batch; a trigger or a failure is written at once. Usage, quota, stats and
  audit records stay immediate.
- **The quota job's scan** of `logs_raw_mt` (a full scan every 30 minutes per process) now reads the tenants
  with recent rows in `ingestion_stats_mt`, which gives the same answer.
- **Several workers for one tenant** (`LOGFORGE_SPREAD_TENANTS`, `CORRELATION_STATE=redis`, now passed
  through by compose): detection kept up with storage (0.1 s behind), and the two workers averaged 45% and
  29% of a core. On this host ClickHouse (106%) and the API (48%) set the pace, so a second worker adds little
  here. From `docker stats` samples (rough): **~2,500–3,000 web events/s per worker core**, so 50,000 events/s
  would need on the order of 17–20 worker cores plus ClickHouse to match, which is a dedicated-node run.

#### Windows events end to end

`ingest_bench.py --events windows --install-pack` sends raw Windows records as a collector would (nxlog Security
and Winlogbeat Sysmon JSON in `msg`, parsed by the windows pack's pipeline): routine activity (logons, process
creation by common programs, Sysmon process / network / file events) with 1% of the pack's 1,604 raw attack
records, against the full pack (~1,600 rules plus the tenant's ~315). API + 1 worker, same host.

| After | Accepted | Stored | Fully processed | Detection caught up |
|---|---|---|---|---|
| Null-field fix (below) | 3,100/s | 850/s | **718/s** | 17.0 s after storage |
| Rule list kept 5 s and prepared once | 3,108/s | 858/s | **828/s** | 0.1 s |

- **A data-loss bug, found by this benchmark.** The pack's pipeline sets `src_ip` to null for events without an
  IP (Sysmon process and file events, 4688); the writer passed the None to a non-Nullable column, the whole
  batch's insert failed, and after its retry budget the message was skipped: 36 batches lost in the first run.
  Null fields are now written as the column's empty value, and a message skipped after its retry budget is kept
  in `$LOGFORGE_DLQ_DIR/skipped/` instead of vanishing.
- **Per-batch rule handling.** With ~1,900 rules every batch read the rule list from Redis and decoded it (~8% of
  the worker) and turned each rule into a SigmaRule (~14%). The rule cache now keeps the list for
  `LOGFORGE_SIGMA_RULES_LOCAL_TTL_S` (5 s; invalidating in this process drops it at once) and the engine prepares
  a list once. Detection went from 37% to 19% of the worker.
- The worker averages 83% of a core: on Windows events it is the limit, with the pack's parsing pipeline (~25%)
  now its largest stage, then detection (~19%) and storage.

**Still open** (enterprise plan 1.1): numbers on dedicated nodes, a spread tenant over several workers, and the
50,000 events/s per node target, which this profile says needs detection for Windows-heavy tenants outside Python's
single core per process (more worker processes per node, or the rule matcher compiled).

### Query latency

| Query | 1 M rows p50 / p95 | 10 M rows p50 / p95 |
|---|---|---|
| Latest 100 logs (last hour) | 113 / 144 ms | 177 / 247 ms |
| Service filter, 100 logs (24 h) | 91 / 106 ms | 128 / 158 ms |
| LogforgeQL: errors by service (24 h) | 70 / 157 ms | 89 / 117 ms |
| LogforgeQL: full-text search (24 h) | 102 / 119 ms | 233 / 311 ms |
| Count by level (24 h) | 108 / 123 ms | 140 / 172 ms |

Queries stay well under a second at 10 M rows; full-text search grows fastest
with data size.

## Threat-intel enrichment: 2026-11-18

Phase 3 acceptance: ingest throughput must drop by less than 10% with
threat-intel matching on. Measured with
[`tests/bench/enrichment_bench.py`](https://github.com/miteshpant/Logforge/blob/main/tests/bench/enrichment_bench.py)
on the same 4-vCPU single-node stack, against 100,000 synthetic indicators
(60% IPs, 30% domains, 10% URLs). Raw results:
[`2026-11-18-enrichment.json`](./2026-11-18-enrichment.json).

| Measurement | Without indicators | With 100,000 indicators |
|---|---|---|
| In process: `enrich_events` per event (30,000 events, median of 5) | 0.03 µs | 12.0 µs |
| Live: `POST /v1/ingest/logs/batch`, 10 × 1,000 events, median of 4 rounds | 2,868 events/s | 3,100 events/s |

Per round, the live runs were 2,803 / 3,684 / 2,833 / 2,904 events/s
without indicators and 3,160 / 2,882 / 3,039 / 3,186 with them.

**Correction (2026-11-19).** The live row measured how fast the API
*accepts* batches, not how fast it processes them. `POST
/v1/ingest/logs/batch` returns once a batch is queued; normalisation,
enrichment, detection and storage run afterwards in the ingest worker. The
live A/B therefore did not include enrichment, and its "no measurable drop"
says nothing about it. The evidence is the in-process cost: 12 µs per event.
Against the end-to-end cost of an event on this stack (about 590 µs,
measured by the pipeline benchmark below, which times until events are
stored), that is about **2%**, under the 10% limit. GeoIP, asset and
reverse-DNS lookups were not enabled.

These numbers are higher than the 277 events/s baseline above because this
run times smaller bursts with the API drained between them. The baseline
measured 50 batches back to back, with detection work piling up.

## Ingest pipelines: 2026-11-19

Phase 4 acceptance: with a 10-processor pipeline, ingest must stay within
20% of the Phase 0 baseline (277 events/s), so at least 222 events/s.
Measured with
[`tests/bench/pipeline_bench.py`](https://github.com/miteshpant/Logforge/blob/main/tests/bench/pipeline_bench.py)
on the same 4-vCPU stack. It runs a typical 10-processor pipeline (kv,
2 × convert, lowercase, rename, set, script, mask, conditional set,
remove) as the tenant's default. Unlike the Phase 3 run, this benchmark
times **end to end**: 5,000 events are posted and the clock stops when all
5,000 are stored in `logs_raw_mt`. Raw results of the 5-round run:
[`2026-11-19-pipelines.json`](./2026-11-19-pipelines.json).

| Measurement | Without a pipeline | With the 10-processor pipeline |
|---|---|---|
| In process: the pipeline alone, per event | — | 21–22 µs |
| Smart-ingestion stage per 1,000-event batch (the API's own timing log) | ~114 ms | ~158 ms (+44 µs per event) |
| End to end, run 1 (3 rounds) | 1,996 / 1,712 / 334 events/s | 1,458 / 437 / 452 events/s |
| End to end, run 2 (5 rounds) | 328 / 329 / 338 / 338 / 335 events/s | 331 / 437 / 462 / 1,650 / 326 events/s |

**Result: criterion met.** Every run with the pipeline (8 of 8) stored at
least 326 events/s, above the 222 events/s floor and above the Phase 0
baseline itself.

**What the end-to-end numbers can't show.** On this shared single-node
stack, whole runs drop several-fold at random to a ceiling of about
330 events/s, with or without the pipeline. In run 2 every run without a
pipeline landed in that slow phase, while one run with the pipeline did
not, so comparing medians or best runs between the sides would mostly
measure the noise. The cost of the pipeline itself comes from the API's
own per-batch timing: about 44 µs per event. That is about 7% of the
~590 µs an event costs end to end when the stack is in its fast phase.

The 44 µs is the processors (22 µs) plus the runner (stats per step, a
snapshot of each routed event for the dead-letter queue), plus more fields
for normalisation to handle. The likely cause of the slow phase, quota
counters updated by a ClickHouse mutation on every request, is tracked in
[ROADMAP.md](../ROADMAP.md).

## Search-time extraction: 2026-11-19

Phase 5 acceptance: search-time extraction on 10 M rows must complete
within 2× the cost of the same query on an ingest-time field. Measured with
[`tests/bench/extraction_bench.py`](https://github.com/miteshpant/Logforge/blob/main/tests/bench/extraction_bench.py)
on the same 4-vCPU stack. The benchmark tenant held 10,000,000 rows over 7
days, and each query counted `region = "eu-west-1"` (about 3.2 M rows) over
all of them, once from the stored `attrs.region` and once extracted at query
time. Medians of 7 runs, server time; raw results:
[`2026-11-19-extraction.json`](./2026-11-19-extraction.json).

| Search-time stage | Ingest-time field | Search-time | Ratio | Same answer |
|---|---|---|---|---|
| `rex field=attrs "\"region\":\"(?<region>[^\"]+)\""` | 622 ms | 738 ms | **1.19×** | yes |
| `parse field=attrs "\"region\":\"*\"" as region` | 613 ms | 748 ms | **1.22×** | yes |
| `json field=attrs "region" as reg` | 608 ms | 398 ms | **0.66×** | yes |

**Result: criterion met** for all three. The `json` extraction is faster
than the stored-field path, because the stored-field path also checks the
legacy envelope location (`JSONHas` + fallback).

Found by this benchmark, and fixed:
- a first run put `parse` at 2.02×, because its wildcards compiled to a
  lazy `(.*?)`, which is slow in RE2. Before a single-character delimiter
  it now compiles to `([^c]*)`, which matches the same text;
- the benchmark's own patterns exposed a LogforgeQL bug: `\"` inside a
  quoted pattern ended the string early.

## Analyst questions at 100 M rows: 2026-11-19

Phase 6 acceptance: a published set of 30 analyst questions
([`tests/eval/analytics/questions.yml`](https://github.com/miteshpant/Logforge/blob/main/tests/eval/analytics/questions.yml))
must each be answerable in one query, and their p95 latency must stay within
the Phase 0 targets at 100 M rows. Phase 0 set no number. Its baseline,
"well under a second" (p95 117–311 ms at 10 M rows), is the bar used here.

- **Answerable in one query: met.** Each question is one LogforgeQL query.
  `tests/test_analyst_questions_live.py` seeds a week of auth, HTTP and DNS
  events and three lookup tables, and checks every answer against the same
  answer computed in Python. All 30 match. It runs in CI.
- **Latency at 100 M rows: not met.** Measured with
  [`tests/bench/analytics_bench.py`](https://github.com/miteshpant/Logforge/blob/main/tests/bench/analytics_bench.py)
  on the same 4-vCPU single-node stack. The benchmark tenant held
  99,999,668 events in the last 7 days, and every question covered all
  of them. Each question ran 10 times through `POST /v1/query/logql`; p50
  and p95 are over runs 2–10 (the first run took about as long). Raw
  results: [`2026-11-19-analytics.json`](./2026-11-19-analytics.json).
  - **p95 under 1 s: 8 of 30.** These are the counts over service, level
    and status (answered from the hourly counts), plus questions that only
    read stored columns.
  - **1–2.5 s: 7.**
  - **2.5–5 s: 2.**
  - **Over 5 s: 13.** Every one of these reads `attrs` (the JSON of event
    attributes) for every event in the week.

| # | Question | p50 | p95 | Rows read | Hourly counts |
|---|---|---|---|---|---|
| 01 | Top 10 source IPs by failed logins per hour this week | 9.10 s | 11.19 s | 100.8 M |  |
| 02 | Errors per service | 122 ms | 133 ms | 1.3 M | yes |
| 03 | Error rate per service | 847 ms | 912 ms | 100.8 M |  |
| 04 | p95 and p99 latency per service | 6.99 s | 7.34 s | 100.8 M |  |
| 05 | The 5 slowest endpoints at p95 with at least 50 requests | 11.11 s | 11.76 s | 100.8 M |  |
| 06 | HTTP requests per day by status class | 208 ms | 224 ms | 2.0 M | yes |
| 07 | Users with more than 3 failed logins and no successful login | 15.72 s | 16.26 s | 201.6 M |  |
| 08 | Distinct users who logged in, per country | 8.88 s | 9.14 s | 100.8 M |  |
| 09 | How many users logged in from more than 2 countries | 8.91 s | 9.30 s | 100.8 M |  |
| 10 | The 5 hosts with the most errors, with their share | 178 ms | 233 ms | 11.0 M |  |
| 11 | The 3 rarest user agents | 6.05 s | 6.46 s | 100.8 M |  |
| 12 | Failed logins from outside the internal network, by source IP | 3.97 s | 4.14 s | 100.7 M |  |
| 13 | Activity from blocklisted IPs | 1.08 s | 1.46 s | 92.4 M |  |
| 14 | Events per department | 7.23 s | 8.37 s | 100.7 M |  |
| 15 | Errors per team that owns the host | 990 ms | 1.03 s | 11.0 M |  |
| 16 | Daily event volume per service | 139 ms | 147 ms | 3.4 M | yes |
| 17 | The busiest hour of the day | 856 ms | 894 ms | 100.7 M |  |
| 18 | The 10 users who transferred the most bytes | 7.03 s | 7.38 s | 100.7 M |  |
| 19 | Average response size and request count by HTTP method | 10.19 s | 10.54 s | 100.7 M |  |
| 20 | The latest event from each host | 3.25 s | 3.46 s | 4.0 M |  |
| 21 | First and last seen, and event count, per user | 1.11 s | 1.14 s | 100.7 M |  |
| 22 | Requests slower than 3x their service's average, per service | 14.93 s | 15.51 s | 201.4 M |  |
| 23 | Server errors per endpoint, with ids normalised | 1.53 s | 1.66 s | 100.7 M |  |
| 24 | The 5 most queried DNS names | 1.05 s | 1.36 s | 15.4 M |  |
| 25 | How many DNS names were queried by only one host | 1.08 s | 1.14 s | 15.4 M |  |
| 26 | HTTP status code distribution | 144 ms | 164 ms | 1.1 M | yes |
| 27 | Distinct source IPs every 6 hours | 2.08 s | 2.15 s | 100.7 M |  |
| 28 | Latency histogram in 250 ms buckets | 13.46 s | 13.80 s | 100.7 M |  |
| 29 | User and host pairs with 5 or more failed logins | 8.29 s | 8.58 s | 100.6 M |  |
| 30 | Each service's share of all errors | 291 ms | 323 ms | 2.4 M | yes |

**Why the slow ones are slow.** Reading one `attrs` key from 100 M events
means decompressing and scanning about 15 GB of JSON. On 4 vCPUs that alone
takes about 3 s (`visitParamExtractString`, the cheapest ClickHouse JSON
read) to 5 s (a full JSON parse). Questions that read several keys, or read
them twice, cost more. The questions that meet the bar read stored columns
or the hourly counts. Closing the gap needs frequently queried attributes
stored as columns: done on 2026-11-28, see
[promoted attributes](#promoted-attributes-at-100-m-rows-2026-11-28).

Found by this benchmark, and fixed (the numbers above are after the fixes):

- an `attrs` field read every row's JSON twice (`JSONHas`, then the
  value). It is now read once, with the legacy location as a fallback:
  attrs questions got 15–35% faster;
- `eventstats` used a window function, which sorted all 100 M rows by the
  partition. It now computes the group values with `GROUP BY` and joins
  them back. Question 22: 36 s → 15 s;
- `dedup` sorted every event to keep the latest per key. It now finds each
  key's latest time first. Question 20: 11.6 s → 3.3 s through the API
  (1.7 s in ClickHouse);
- `not cidrmatch(...)` never matched anything (operator precedence in the
  generated SQL). This was found by the answer checks;
- a query over the 30 s limit returned a bare 500. It is now a 504 that
  says how to narrow the query.

## The slow analyst questions at 100 M rows: 2026-11-29

Enterprise plan 1.2's open items: the questions still over 5 s, and typed numeric columns. Three
changes to the compiler, each keeping every answer the same (the live analyst-question test still
checks all 30 against Python):

- **A promoted key skips the JSON pre-filter.** `attrs.outcome = "failure"` compiled to
  `position(attrs, 'failure') > 0 AND attr_outcome = 'failure'`. With no skip index on `attrs`, the
  pre-filter pruned nothing and read the whole JSON column, which promoting is meant to avoid. Keys
  that aren't promoted keep it.
- **Typed numeric columns** (migration 065): `attr_duration_ms_num` and `attr_bytes_num`, each
  `Nullable(Float64)` defined as exactly `toFloat64OrNull` of its string column, read by
  arithmetic, comparisons and numeric aggregates.
- **`lookup` reads the lookup once, as a scalar,** and matches each event with `transform()` (a hash
  lookup). It was an `ANY LEFT JOIN` of every event against the lookup table. Lookups are at most
  100,000 rows.

The same 101.4 M events as on 2026-11-28, the same 4-vCPU host. This time each question was compiled
and run directly against ClickHouse (`max_threads` 4), 4 runs, p50 / p95 over runs 2–4. "Before" is
commit `0b4b0b8`'s compiler on the same data the same day, not the 2026-11-28 numbers: background
merges since then made several questions faster with no code change (q20 4.9 s → 1.9 s). Raw
results: [`2026-11-29-slow-questions.json`](./2026-11-29-slow-questions.json).

| p95 | Before | After |
|---|---|---|
| under 1 s | 12 | 15 |
| 1–2.5 s | 9 | 13 |
| 2.5–5 s | 7 | 2 |
| over 5 s | 2 | 0 |

| # | Question | Before p50 / p95 | After p50 / p95 |
|---|---|---|---|
| 01 | Top 10 source IPs by failed logins per hour this week | 2.47 / 2.61 s | 0.85 / 0.92 s |
| 02 | Errors per service | 0.06 / 0.07 s | 0.05 / 0.06 s |
| 03 | Error rate per service | 0.91 / 1.02 s | 1.03 / 1.04 s |
| 04 | p95 and p99 latency per service | 1.62 / 1.67 s | 1.89 / 1.89 s |
| 05 | The 5 slowest endpoints at p95 with at least 50 requests | 1.58 / 1.65 s | 2.28 / 3.16 s |
| 06 | HTTP requests per day by status class | 0.16 / 0.18 s | 0.23 / 0.35 s |
| 07 | Users with more than 3 failed logins and no successful login | 6.20 / 7.66 s | 1.71 / 1.86 s |
| 08 | Distinct users who logged in, per country | 2.96 / 3.08 s | 1.00 / 1.04 s |
| 09 | How many users logged in from more than 2 countries | 2.90 / 2.95 s | 0.98 / 1.00 s |
| 10 | The 5 hosts with the most errors, with their share | 0.35 / 0.35 s | 0.23 / 0.30 s |
| 11 | The 3 rarest user agents | 1.36 / 1.62 s | 1.30 / 1.40 s |
| 12 | Failed logins from outside the internal network, by source IP | 2.46 / 2.53 s | 0.86 / 0.93 s |
| 13 | Activity from blocklisted IPs | 0.03 / 0.03 s | 0.03 / 0.03 s |
| 14 | Events per department | 10.06 / 10.20 s | 1.58 / 1.61 s |
| 15 | Errors per team that owns the host | 0.33 / 0.35 s | 0.25 / 0.26 s |
| 16 | Daily event volume per service | 0.09 / 0.12 s | 0.07 / 0.07 s |
| 17 | The busiest hour of the day | 0.84 / 0.88 s | 0.86 / 1.00 s |
| 18 | The 10 users who transferred the most bytes | 1.92 / 1.92 s | 1.41 / 1.48 s |
| 19 | Average response size and request count by HTTP method | 0.80 / 0.83 s | 0.58 / 0.60 s |
| 20 | The latest event from each host | 1.92 / 1.99 s | 2.00 / 2.27 s |
| 21 | First and last seen, and event count, per user | 1.17 / 1.19 s | 1.20 / 1.26 s |
| 22 | Requests slower than 3x their service's average, per service | 3.74 / 3.96 s | 3.84 / 4.95 s |
| 23 | Server errors per endpoint, with ids normalised | 1.52 / 2.02 s | 0.77 / 0.79 s |
| 24 | The 5 most queried DNS names | 0.35 / 0.36 s | 0.30 / 0.32 s |
| 25 | How many DNS names were queried by only one host | 0.41 / 0.42 s | 0.40 / 0.42 s |
| 26 | HTTP status code distribution | 0.07 / 0.07 s | 0.06 / 0.07 s |
| 27 | Distinct source IPs every 6 hours | 2.37 / 2.49 s | 2.18 / 2.28 s |
| 28 | Latency histogram in 250 ms buckets | 2.52 / 2.74 s | 1.88 / 1.91 s |
| 29 | User and host pairs with 5 or more failed logins | 2.49 / 4.24 s | 0.90 / 0.93 s |
| 30 | Each service's share of all errors | 0.15 / 0.17 s | 0.15 / 0.16 s |

q14 (events per department, a lookup on every event) went from 10.1 s to 1.6 s and q07 (a join of
two aggregates) from 6.2 s to 1.7 s. Questions filtering on a promoted key (q01, q08, q09, q12, q29)
went from 2.5–3 s to under 1 s. The "after" runs of q04, q05 and q22 overlapped other work on the
host. Isolated runs of them earlier the same day, with the typed columns, took 1.20 s, 1.46 s and
2.79 s, against 1.62 s, 1.58 s and 3.74 s before. q22 (`eventstats`) still needs two passes over
every event. q20 (latest event per host) and q27 are about 2 s.

## Promoted attributes at 100 M rows: 2026-11-28

Enterprise plan 1.2: the `attrs` keys the slow questions read (`outcome`,
`duration_ms`, `uri`, `country`, `method`, `bytes`, `user_agent`, `query`)
are stored as their own columns (migration 044,
[`promoted_attrs.py`](https://github.com/miteshpant/Logforge/blob/main/apps/api/promoted_attrs.py)),
each defined as exactly the expression the compiler used to read, so the
answers are the same; the live analyst-question test still checks all 30
against Python. The same 100 M events as on 2026-11-19 (101.4 M in the
window), the same 4-vCPU host, 4 runs per question; p50 / p95 over runs
2–4, so p95 is close to the slowest run and noisy for single runs.
"Before" is measured today with the columns not yet backfilled (read from
the JSON as before). Raw results:
[`2026-11-28-promoted-attrs.json`](./2026-11-28-promoted-attrs.json).

| p95 | Before | After |
|---|---|---|
| under 1 s | 7 | 10 |
| 1–2.5 s | 8 | 9 |
| 2.5–5 s | 1 | 6 |
| over 5 s | 14 | 5 |

| # | Question | Before p50 / p95 | After p50 / p95 |
|---|---|---|---|
| 01 | Top 10 source IPs by failed logins per hour this week | 9.32 / 16.01 s | 2.53 / 2.62 s |
| 02 | Errors per service | 0.34 / 0.42 s | 0.26 / 0.27 s |
| 03 | Error rate per service | 1.14 / 1.16 s | 0.99 / 1.05 s |
| 04 | p95 and p99 latency per service | 8.47 / 8.76 s | 1.80 / 1.85 s |
| 05 | The 5 slowest endpoints at p95 with at least 50 requests | 10.94 / 12.89 s | 1.76 / 1.81 s |
| 06 | HTTP requests per day by status class | 0.48 / 0.52 s | 0.44 / 0.47 s |
| 07 | Users with more than 3 failed logins and no successful login | 18.17 / 20.86 s | 5.52 / 8.37 s |
| 08 | Distinct users who logged in, per country | 9.99 / 12.76 s | 3.08 / 3.23 s |
| 09 | How many users logged in from more than 2 countries | 9.87 / 9.97 s | 3.07 / 3.56 s |
| 10 | The 5 hosts with the most errors, with their share | 0.39 / 0.39 s | 0.50 / 0.54 s |
| 11 | The 3 rarest user agents | 7.77 / 8.00 s | 1.63 / 1.64 s |
| 12 | Failed logins from outside the internal network, by source IP | 8.98 / 9.23 s | 2.46 / 2.82 s |
| 13 | Activity from blocklisted IPs | 1.82 / 2.40 s | 2.70 / 6.14 s |
| 14 | Events per department | 8.00 / 8.20 s | 8.42 / 8.65 s |
| 15 | Errors per team that owns the host | 1.23 / 1.24 s | 1.20 / 1.23 s |
| 16 | Daily event volume per service | 0.27 / 0.27 s | 0.32 / 0.34 s |
| 17 | The busiest hour of the day | 0.96 / 0.96 s | 1.06 / 1.08 s |
| 18 | The 10 users who transferred the most bytes | 8.82 / 11.79 s | 2.17 / 2.27 s |
| 19 | Average response size and request count by HTTP method | 9.48 / 9.63 s | 0.94 / 0.95 s |
| 20 | The latest event from each host | 4.35 / 4.66 s | 4.94 / 5.45 s |
| 21 | First and last seen, and event count, per user | 1.42 / 1.56 s | 1.50 / 1.52 s |
| 22 | Requests slower than 3x their service's average, per service | 16.74 / 19.59 s | 4.25 / 4.52 s |
| 23 | Server errors per endpoint, with ids normalised | 2.16 / 2.17 s | 0.88 / 0.88 s |
| 24 | The 5 most queried DNS names | 1.35 / 1.36 s | 0.53 / 0.61 s |
| 25 | How many DNS names were queried by only one host | 1.48 / 1.52 s | 0.76 / 0.85 s |
| 26 | HTTP status code distribution | 0.24 / 0.25 s | 0.30 / 0.30 s |
| 27 | Distinct source IPs every 6 hours | 2.36 / 2.50 s | 2.40 / 5.48 s |
| 28 | Latency histogram in 250 ms buckets | 8.23 / 8.32 s | 1.91 / 1.94 s |
| 29 | User and host pairs with 5 or more failed logins | 9.06 / 12.27 s | 2.65 / 2.91 s |
| 30 | Each service's share of all errors | 0.58 / 0.70 s | 0.52 / 0.52 s |

Every question that reads a promoted key got 2.5–10× faster (q19, average
response size by method: 9.6 s → 0.95 s). Still over 5 s: q07 and q22
(two passes over all events: a join, `eventstats`), q14 (a lookup join on
every event), q20 (latest event per host) and, in this run, q13 and q27,
whose p50 didn't change (1.8–2.7 s and 2.4 s) but had one slow run each.
None of those reads `attrs`.

Backfilling took 189–200 s per column for the 100 M events, and the eight
columns take 1.03 GiB on disk (`attr_bytes` 279 MiB, `attr_duration_ms`
242 MiB, `attr_user_agent` 200 MiB, the rest 37–120 MiB).

## Content pack walkthrough: 2026-11-19

`scripts/pack_walkthrough.py` installs the Linux pack, creates an ingest
key, runs Vector 0.41.1 in Docker with
`packages/shipper-recipes/vector/vector-linux-pack.toml` on a scratch
`/var/log`, appends 11 auth.log and 5 audit.log lines and waits for the
results through the API. Single node, 4 vCPU. Results:
[`2026-11-19-pack-walkthrough.json`](./2026-11-19-pack-walkthrough.json).

| Seconds after the install | |
|---|---|
| 0.3 | ingest key created, Vector started |
| 4.8 | all 16 events searchable and parsed |
| 5.0 | the pack's dashboard: 7 of 7 panels show data |
| 10.6 | all 4 rules enabled, each with alerts for the new lines |

The time is the system's part of the 15-minute target in
[docs/packs.md](../packs.md); a person's time is not included.

## History

| Date | Setup | Ingest (events/s) | Ingest → searchable | Slowest query p95 @ 10 M |
|---|---|---|---|---|
| 2026-11-30 | single node, 4 vCPU; Windows events through the windows pack (pipeline, ~1,900 rules), 1 worker | 3,108 accepted, 858 stored, **828 through detection** | — | — |
| 2026-11-30 | single node, 4 vCPU; ingest speed round 2 (required selections and suffix/prefix/substring index, rule state once a minute), one tenant | 1 worker: 2,045 through detection; 2 workers, tenant spread: 2,220 (workers at 45% / 29% of a core) | — | — |
| 2026-11-30 | single node, 4 vCPU; ingest speed (rules skipped for lack of fields, per-event work once, pooled clients), one tenant, API + 1 worker | 3,243 accepted, 2,663 stored, **1,869 through detection** (was 622 on the same host) | — | — |
| 2026-11-17 | single node, 4 vCPU | 277 | 36.8 s | 311 ms (full-text search) |
| 2026-11-18 | single node, 4 vCPU; enrichment, in process | +12 µs per event with 100k indicators (request acceptance only was timed live; see the correction) | — | — |
| 2026-11-28 | single node, 4 vCPU; promoted attributes, 30 analyst questions, 100 M rows | — | — | over 5 s: 14 → 5 of 30; attrs questions 2.5–10× faster |
| 2026-11-28 | single node, 4 vCPU; worker fixes (rules compiled per batch, inserts off the event loop), one tenant | 1,890 accepted, 612 stored, **591 through detection** | — | — |
| 2026-11-28 | single node, 4 vCPU; API + ingest workers, 8 writers, one tenant | 3,490–3,847 accepted, 742–908 stored, 180–188 through detection (one process: 284 / 209) | — | — |
| 2026-11-19 | single node, 4 vCPU; 10-processor pipeline, end to end | 326–1,650 with the pipeline (8 runs; Phase 0 floor 222) | — | — |
| 2026-11-19 | single node, 4 vCPU; search-time extraction, 10 M rows | — | — | rex 1.19×, parse 1.22×, json 0.66× of the ingest-time field |
| 2026-11-19 | single node, 4 vCPU; 30 analyst questions, 100 M rows, 7 days | — | — | p95 < 1 s for 8 of 30 (counts and stored columns); 6–16 s for the 13 that read `attrs` over all 100 M events |
