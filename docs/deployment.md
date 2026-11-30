# Deployment, scale-out and backups

Three ways to run Logforge:

| | For | How |
|---|---|---|
| Single node | development, small installs | `infra/docker/compose.yml` |
| Highly available, on one host | trying failover, the chaos test | `infra/docker/ha/compose.ha.yml` |
| Kubernetes | production | the Helm chart in `deploy/helm/logforge`, with ClickHouse, Keeper, Redpanda and object storage from their own operators or charts |

## What survives what

| Component | Replicated how | Losing one |
|---|---|---|
| API | stateless replicas behind a load balancer | in-flight requests fail and are retried; nothing acknowledged is lost |
| ClickHouse | `Replicated*MergeTree` tables in a `Replicated` database, coordinated by Keeper | queries and writes go to another replica; it catches up when back |
| Keeper | three nodes (Raft) | the other two keep a quorum |
| Redpanda | topics with replication factor 3 on three brokers | the partition leaders move |
| Object storage | the provider's (S3: across zones) | |

**Nothing acknowledged is lost when an API replica dies:**

1. `POST /v1/ingest/logs/batch` answers only after Redpanda has
   acknowledged the batch (`acks=all`). If it can't, it returns 503 and
   the shipper retries.
2. The ingest consumer commits a batch's offset only once the batch is
   written to ClickHouse. It retries a failing write for up to two minutes
   (a ClickHouse replica failing over takes seconds).
3. Batches a dead replica had read but not written are delivered again to
   another replica.

Delivery is at least once, but storage is deduplicated: every log insert
carries a token derived from the batch's content, and ClickHouse drops an
insert whose token it saw among the table's last 1000 (migration 038;
Replicated tables do this by default). A redelivered batch is therefore
stored once. The chaos run below predates this and still counted 60
duplicates; it hasn't been re-run since.

**Background schedulers run once per tick, not once per replica.** Saved
searches, scheduled reports, ticket sync and playbook dispatch run as loops
in every API process; each tick, the replica that takes the tick's Redis
lease (`logforge:lease:<scheduler>`, expiring just before the next tick)
does the work and the others skip it. If Redis is down, every replica runs
every tick, which can send a report or a search's alert twice. The hourly
retention job is a CronJob in Kubernetes instead (one runner per cluster).

## API and ingest workers

The API container runs in one of three roles (`LOGFORGE_ROLE`):

| Role | Does | Scale on |
|---|---|---|
| `api` | HTTP API and ingest gateway: authenticates, meters and queues ingest to Redpanda (answering once the broker has it), queries, the UIs' live streams, schedulers | requests |
| `worker` | ingest processing: consumes the ingest, alert and usage topics, runs pipelines and detection, writes to ClickHouse | ingest volume (up to 10 replicas: the log topic's partitions) |
| `all` | both, in one process (the default for a bare `uvicorn main:app`) | |

The compose stack and the Helm chart run `api` and `worker` separately
(`worker.replicas`, default 2, with an optional autoscaler); Helm's
`worker.enabled=false` goes back to one `all` process. Scale workers in
compose with `docker compose up -d --scale ingest-worker=3`.

Splitting them keeps ingest processing from competing with the API for CPU:
in one process, sustained ingest made the API CPU-bound (requests slowed to
seconds and some failed) while ClickHouse idled. Kafka delivers each batch to
one worker of the consumer group; a worker that stops mid-batch leaves it
uncommitted, so another worker processes it, and storage deduplicates
(migration 038).

Measured on one 4-vCPU host with everything else on it, one tenant: the
single process accepted 284 events/s and failed requests; with workers,
one tenant's events go through storage and detection at **591/s**, none
failing and detection 5 s behind storage ([benchmarks](benchmarks/README.md#worker-fixes-2026-11-28)).

**A large tenant can use many workers.** By default events are keyed by
tenant, so all of a tenant's batches go to one partition and one worker, in
order, and that worker holds the tenant's correlation state in memory. More
workers process more tenants at once, but don't speed up a single tenant.

To spread a tenant over partitions, list it in `LOGFORGE_SPREAD_TENANTS`
(comma-separated ids, or `*` for all) on the API and the workers. Its
batches are then keyed by event id, so they land on every partition and
every worker shares the load. Its correlation state moves to Redis
(`correlation.SharedCorrelationStore`), so each worker sees the whole
window:

- each (tenant, rule, group) is one Redis key, updated in an optimistic
  transaction (WATCH, then MULTI/EXEC, retried with jittered back-off), so
  two workers adding to the same group never lose an event;
- a key expires one window after its newest event;
- only events that match a correlation's base rule touch Redis: about
  0.55 ms each against a local Redis, against 3 µs in memory;
- if Redis can't be reached, a worker falls back to its own memory (counted
  in `fallbacks`) and correlation sees only that worker's share, as it did
  before.

`CORRELATION_STATE=redis` uses the shared store for every tenant without
spreading them. Spreading gives up ordering: a tenant's events may be
processed out of order across batches, which the correlation windows already
allow, since they're defined on event time.

Workers process large batches for whole seconds, so the consumer-group
limits are generous: `LOGFORGE_KAFKA_SESSION_TIMEOUT_MS` (45000),
`LOGFORGE_KAFKA_HEARTBEAT_INTERVAL_MS` (3000),
`LOGFORGE_KAFKA_REBALANCE_TIMEOUT_MS` (60000) and
`LOGFORGE_KAFKA_MAX_POLL_INTERVAL_MS` (300000). With aiokafka's 10 s
default, two workers kept dropping out of the group and nothing was stored.

The HA compose below still runs its two API replicas as `all`.

**A stalled worker is restarted.** A worker's liveness probe is
`/health/consumers`: it fails when the consume loop has ended, or when an
assigned partition has messages waiting and the worker's position hasn't
moved for `LOGFORGE_CONSUMER_STALL_SECONDS` (default 300). Kubernetes then
restarts the pod and its partitions move to another worker. (A worker was
once seen holding a partition, idle, after a rebalance; it didn't recur in
testing, and this makes it recover on its own if it does.)

## Helm in CI

Every pull request that touches the API, the chart or the schema installs
the chart on a one-node [kind](https://kind.sigs.k8s.io/) cluster
(`.github/workflows/helm-kind.yml`):

1. builds the API, migrations and MinIO images and loads them into kind;
2. starts test-only ClickHouse, Redpanda, Redis and MinIO
   (`deploy/helm/ci/deps.yaml`, single replicas, no persistence);
3. `helm install` with `deploy/helm/ci/values-kind.yaml` (2 API pods, 2
   workers), the migrations hook creating the schema;
4. inside the cluster, bootstraps a tenant, ingests 50 events and waits
   until a query returns all of them (`scripts/helm_smoke.py smoke`);
5. `helm upgrade` that rolls every API and worker pod while a client ingests
   an event every half second, then checks that every acknowledged event
   was stored (`scripts/helm_smoke.py traffic`).

The first run found a chart bug: the schema migrations run as a
pre-install hook and read the chart's Secret, which Helm creates only after
pre-install hooks, so a first install with chart-managed secrets hung. The
Secret is now a hook too, created first. Like every hook it stays after
`helm uninstall`; delete it by hand (or use `secrets.existingSecret`).

First passing run ([46203023471](https://github.com/miteshpant/Logforge/actions/runs/46203023471)):
install and migrations in 31 s; 50 events searchable 2.3 s after ingest;
during the upgrade (both API and both worker pods replaced) a client
ingesting every half second for 240 s had **424 of 424 acknowledged events
stored**, no ingest request refused, and one failed health check.

It doesn't cover replicated ClickHouse, several nodes or real cloud
clusters; those are open in the [enterprise plan](ENTERPRISE_PLAN.md).

## The HA compose

```bash
docker compose -f infra/docker/ha/compose.ha.yml -p logforge-ha up -d --build
```

```bash
LOGFORGE_API_URL=http://localhost:7180 python scripts/bootstrap_demo.py
```

```bash
python scripts/chaos_test.py
```

What it runs:

- **Keeper:** one node; production runs three.
- **ClickHouse:** two replicas, ch1 and ch2.
- **Redpanda, Redis.**
- **API:** two replicas.
- **HAProxy:** the API on :7180 and ClickHouse on :8180.

HAProxy sends every ClickHouse query to ch1 while it is up, and to ch2
only when ch1 is down. Replication is asynchronous, so round-robin reads
could miss a write made a moment earlier on the other replica. That
happened in testing: platform setup failed when the setup token written
through one replica was read through the other.

The init container creates the `Replicated` database on both replicas,
then applies the schema and migrations once
(`infra/docker/clickhouse/apply_schema.sh` with `REPLICATED_ENGINES=true`).

ClickHouse 23.8 needs one setting for this (`ha/profile.xml`):
`allow_experimental_database_replicated`. The `Replicated` database engine
is marked experimental in 23.8, and production-ready in later releases.
(API mutations bind their timestamps as parameters rather than calling
`now()`, so replicas apply identical values and
`allow_nondeterministic_mutations` isn't needed; a unit test keeps it so.)

23.8 also doesn't turn `MergeTree` into replicated tables by itself, so
`REPLICATED_ENGINES=true` creates every MergeTree-family table as its
`Replicated*` engine. Without that, DDL replicates but data doesn't (the
first try showed exactly that).

### Chaos test

`scripts/chaos_test.py`:

- **Load:** a loader sends numbered batches through HAProxy, retrying a
  failed batch the way a shipper does; a reader runs a query every second.
- **Faults:** the test kills ClickHouse replica ch1 (SIGKILL) and starts it
  again, then does the same to API replica api1.
- **Checks:** every acknowledged event is stored on both replicas, and
  there is no stretch over 10 s without a successful write and a
  successful read.

Results are in [Phase 12 results](#phase-12-results).

## Kubernetes (Helm)

```bash
helm install logforge deploy/helm/logforge \
  --set secrets.jwtSecret=$(openssl rand -hex 32) \
  --set secrets.clickhousePassword=... --set secrets.s3AccessKey=... --set secrets.s3SecretKey=... \
  --set clickhouse.host=clickhouse-logforge --set redpanda.brokers=redpanda:9092 \
  --set objectStorage.endpoint=https://s3.us-east-1.amazonaws.com
```

The chart deploys:

- the API: two replicas spread across nodes, a disruption budget keeping
  at least one, rolling updates that never go below the replica count,
  and an optional autoscaler;
- the UI;
- the schema migrations: a pre-install/pre-upgrade hook, using the image
  from `infra/docker/clickhouse/Dockerfile.migrations`;
- the hourly retention CronJob: one runner per cluster, so the API
  replicas don't run it;
- the daily backup CronJob.

It doesn't deploy ClickHouse, Keeper, Redpanda, Redis or object storage;
it takes their addresses. ClickHouse needs:

- the storage policy and the `logforge_archive` and `logforge_backups`
  named collections from
  `infra/docker/clickhouse/config.d/s3_storage.xml`, with credentials from
  the server's environment;
- `named_collection_control` for the Logforge user
  (`infra/docker/clickhouse/users.d/archive_access.xml`);
- a cluster named `logforge` (`remote_servers`), the `{shard}` and
  `{replica}` macros, and Keeper (`infra/docker/ha/clickhouse-node.xml`
  shows all three);
- the two settings in `infra/docker/ha/profile.xml`.

`helm lint` and the rendered manifests are checked in CI
(`tests/test_helm_chart.py`).

### Hardened images

The API image's default build target, `production`, is what releases publish and the chart runs:

- no compiler, and the base image's packages updated;
- non-root (uid and gid 10001);
- the code owned by root, so the process reads it but can't change it;
- no `--reload`.

The `development` target (compose) keeps a compiler, mounts the code from the host and reloads it.

The chart runs every pod that uses the API image under a restricted security context
(`security.hardened`, on by default):

- `runAsNonRoot` as uid 10001;
- a read-only root filesystem;
- no privilege escalation, all capabilities dropped, and the `RuntimeDefault` seccomp profile.

Only `/tmp` and `/var/lib/logforge` are writable, each an emptyDir. `/var/lib/logforge` holds the
dead-letter queue (`LOGFORGE_DLQ_DIR`).

CI's kind job builds the production target and installs it this way. Locally, the API was checked
under the same constraints and came up healthy in 21 s: uid 10001, `--read-only`, `--cap-drop ALL`,
`no-new-privileges`, writes refused under `/app`.

Releases sign every image with cosign. They also attest its SLSA build provenance and its SBOM with
GitHub artifact attestations, pushed to the registry beside the image. To check an image:

```bash
gh attestation verify oci://ghcr.io/<owner>/logforge-api:<tag> --owner <owner>
```

A FIPS 140-3 build isn't provided yet. It needs a base image with a validated OpenSSL module, and
`cryptography` built against it rather than its bundled OpenSSL, and neither is done.

### Autoscaling on consumer lag

CPU is a poor signal for ingest workers: a worker waiting on ClickHouse is idle but behind. With
[KEDA](https://keda.sh) installed in the cluster,
`worker.autoscaling.enabled=true,worker.autoscaling.kafkaLag.enabled=true` replaces the CPU
autoscaler with a `ScaledObject` on the ingest consumer group's lag:

- it reads group `logforge-events-logs` on topic `log-events`;
- it adds a worker for each `lagThreshold` events behind (default 5000), up to `maxReplicas`;
- the topic's partitions bound it: 10 by default.

For a broker with SASL or TLS, give it a KEDA `TriggerAuthentication` in `authenticationRef`.

### Multi-AZ

`deploy/helm/logforge/values-multi-az.yaml` is the reference for three availability zones:

- API and worker replicas are spread over zones as well as nodes (`zones.spread`, with
  `DoNotSchedule`), three of each;
- disruption budgets keep two of each through a zone drain;
- workers scale on lag.

The chart doesn't run the stateful services, so run them across the same three zones:

- ClickHouse: one replica per zone in the `logforge` cluster;
- Keeper: three nodes, one per zone;
- Redpanda: three brokers with replication factor 3;
- Redis: with a replica in another zone, or managed.

Losing a zone then loses a third of the stateless replicas and one ClickHouse replica, which the
[chaos test](#chaos-test) shows is survived without losing acknowledged data.

### Disaster recovery

The plan's targets are RPO ≤ 5 minutes and RTO ≤ 1 hour. The [chaos test](#chaos-test) covers losing a
replica; `scripts/dr_drill.py` covers losing the whole database:

1. A drill database gets the log table's schema, and a loader inserts numbered events.
2. A full backup is taken, then an incremental one every interval, as the backup CronJob runs them.
3. After the load period, the database is dropped.
4. The newest backup is restored into a new database and verified against its manifest.

RPO is the time between the loss and the newest event the restore holds. RTO is from the loss to a
verified restore. It doesn't include noticing the outage or standing up a new cluster.
`.github/workflows/dr-drill.yml` runs it monthly with backups every minute, and
`tests/test_dr_drill_live.py` runs a short version on every change.

Run on 2026-11-29 on the development host (one ClickHouse, MinIO), 60 s backup interval, 10 minutes
of load:

| | Result | Target |
|---|---|---|
| RPO | **72.8 s** (176 of 7,424 events, all after the last backup) | 300 s |
| RTO | **39.3 s** (restore and verify) | 3,600 s |
| Restore | verified against the backup's manifest | |

The drill database is small, about 7,000 events. RTO grows with the data restored, so a production
database will take longer. The incremental backups took 10, 16, 56, 51, 32, 27 s each while other work shared the
host. The interval has to cover a backup's own run time for the RPO to hold, so set the CronJob's
schedule from the restore and backup times measured on your hardware.

## Backups

`python -m backup create` backs up the whole ClickHouse database with
ClickHouse's own `BACKUP`, to `<bucket>/<name>/` in object storage, through
the `logforge_backups` named collection. That covers data and every piece
of tenant configuration: users, roles, rules, pipelines, searches,
dashboards, packs, retention, cases and AI settings.

```bash
python -m backup create
```

```bash
python -m backup create --base logforge-20261120-024100
```

```bash
python -m backup list
```

```bash
python -m backup restore logforge-20261120-024100 --as logforge_check
```

```bash
python -m backup verify logforge-20261120-024100 --database logforge_check
```

- `--base` makes an incremental backup on top of an earlier one.
- Restoring into a new database first lets you inspect it.
- `verify` compares each table's rows with the manifest taken at backup
  time. Replacing, Summing and Aggregating tables are counted with
  `FINAL`: their raw rows shrink after a restore with nothing lost.

A restored database's materialized views still read from the database
they were defined on, so drop an inspection copy when done.

CI backs up the whole database, restores it into a new database and
verifies every table. Locally, the 105 M-row database (3.1 GiB, mostly on
the warm tier) backed up in 20 s and restored in 51 s, with every table
verified.

An `s3_plain` backup disk was tried first. Its restores failed on the
tiered logs table (ATTEMPT_TO_READ_AFTER_EOF on 23.8), and a regular `s3`
disk keeps the backup's file names on the server's local disk, so a lost
server's backups couldn't be restored.

## Phase 12 results

### Chaos test

13 runs after the first durability fix (`docs/benchmarks/2026-11-20-chaos-runs.json`):

- **Before the fixes:** two runs lost 40 and 20 acknowledged events when
  the API replica was killed.
- **What fixed it:** each loss was traced and fixed in turn: the
  consumer's offset commits, the endpoint answering before Kafka had the
  batch, and the producer's batch buffer (which lost 100 events in run 2).
- **With all three fixes (runs 4–13):** no acknowledged event lost.
- **Latest run (13):**
  - 4,780 events acknowledged, all stored on both replicas, plus 60
    duplicates;
  - longest gap without a successful write 4.4 s, without a successful
    read 5.0 s.

The gaps stayed under the 10 s target in every run but two:

- run 4 had a 52 s outage, while another heavy test shared the 4-vCPU
  host;
- run 9 went to 10.6 s with slower health checks, which were reverted.

### Ingest throughput

`tests/bench/ingest_bench.py`: 8 shippers sending 500-event batches for
60 s, through HAProxy, to two API replicas.

| | Events/s | Failed requests |
|---|---|---|
| Accepted | 731 | 0 |
| Stored in both ClickHouse replicas | 686 | |

That is about 343 events/s per API replica, on one 4-vCPU host that also
runs both ClickHouse replicas, Keeper and Redpanda. Dedicated nodes should
do better; this is the number measured.

The first run returned 503s for 11,092 requests. Under load an API
replica answered `/health` in over a second, the check's timeout, so
HAProxy marked both replicas down. Checks may now take 5 s.

### Reference architecture: 50 GB/day, a year of retention

`python scripts/reference_architecture.py`
(`docs/benchmarks/2026-11-20-reference-architecture.json`) uses the
measured sizes (297 B raw, 29 B in ClickHouse, 33 B in Parquet per
event), 30 days searchable (7 hot, 23 warm) and 365 days archived, two
ClickHouse replicas, and peak = 3 × average.

| | Size | Monthly |
|---|---|---|
| Events | 168 M a day (1,948/s average, 5,845/s peak) | |
| Hot, both replicas | 64 GiB on gp3 (100 GiB per node) | $16 |
| Warm, both replicas | 209 GiB on S3 | $5 |
| Cold Parquet | 1,733 GiB on S3-IA | $22 |
| Redpanda disks, S3 requests | | $23 |
| ClickHouse, 2 × 16 vCPU / 64 GiB | | $1,121 |
| Keeper, 3 × 2 vCPU | | $91 |
| Redpanda, 3 × 4 vCPU | | $420 |
| API, 18 replicas at 343 events/s each | | $1,261 |
| UI and jobs | | $70 |
| **Total** | | **$3,030 (≈ $36,400 a year)** |

**The target, $2,000 a month, set before measuring, is not met.**

- **Storage is cheap:** a year of retention costs $65 a month in storage.
- **Compute is the cost,** and ingest throughput per API replica most of
  all.
- **Prices:** on-demand AWS list prices (late 2026), assumptions rather
  than quotes; change `PRICES` in the script for yours.

## Self-monitoring

The API serves Prometheus metrics at `/metrics`. Set
`LOGFORGE_METRICS_TOKEN` and scrapers must send it as a bearer token. In
Prometheus that's `authorization: {credentials_file: /etc/prometheus/metrics-token}`
on the job. Without a token the endpoint is open: keep it on the internal
network. The compose stack has a `monitoring` profile with
Prometheus and Grafana:

```bash
docker compose -f infra/docker/compose.yml --profile monitoring up -d prometheus grafana
```

Grafana (port 3030, `admin` / `GRAFANA_ADMIN_PASSWORD`) has the "Logforge:
API and ingest" dashboard:

- request rate by status and the share of 5xx;
- p95 latency of the slowest routes, and requests in flight;
- the ingest queue against its capacity, and the write buffer;
- log loss: events the broker refused, logs dead-lettered or dropped at
  ingest. These should stay at 0.

Prometheus is on port 9091. Its scrape config is
`infra/docker/monitoring/prometheus.yml`.

![Self-monitoring](images/self-monitoring.png)

OpenTelemetry tracing of Logforge itself isn't there yet.

