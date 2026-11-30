# Entities and behaviour analytics

Logforge keeps track of the **users, hosts, IP addresses, services and cloud
accounts** in your events, scores how risky each one is, learns what is
normal for it, and groups log lines into patterns. Security → **Entities**
shows them.

![Entities](images/entities.png)

## Entities

Every event's user (`user_id`, or `attrs.user`), host (`host`, or
`attrs.hostname`), addresses (`src_ip`, `attrs.src_ip`, `attrs.dst_ip`),
service, and cloud account (CloudTrail `recipientAccountId`, or OCSF
`cloud.account.uid`) is an entity. ClickHouse keeps, as events arrive
(migration 026, materialized views over `logs_raw_mt`):

- each entity's **first and last seen** and its **event count**;
- which entities appear **together** in an event: a user on a host, an
  address reaching a host or signing in as a user, a service on a host.

The migration also fills them from the last 30 days of events already
stored.

## Risk

An entity's risk, 0 to 100, comes from the last 14 days:

| Factor | Points |
|---|---|
| Each alert naming it | low 5, medium 15, high 35, critical 60, halved every 3 days |
| Repeats of one rule | the k-th most recent counts 1/2^k, so a rule firing 300 times weighs at most twice its first alert |
| Rules common across the tenant | scaled by 1 / (1 + log2(n)), n = entities of that type the rule fired on: daily churn and a scanner sweeping hosts say little about any one of them |
| ATT&CK progression | among its rare alerts within 24 hours, 15 per tactic beyond the first, 20 more from an early stage (initial access, execution, credential access) to a late one (lateral movement, collection, command and control, exfiltration, impact) |
| Linked entities | entities named together in a rare alert (an attacker's address, the account it signed in as, the host) share the larger progression |
| Threat intelligence | up to 30, by the indicator's confidence (one hit per address) |
| Behaviour anomalies | low 5, medium 10, high 20 (below) |

The raw sum maps to 0–100 as `100 · (1 − e^(−raw/120))`. Every score lists
the factors behind it, with their points.

![An entity's page](images/entity.png)

### Evaluation

`tests/eval/ueba` holds 10 scenarios of 14 days and about 930 alerts each.
The alerts include:

- daily churn of low and medium alerts over 150 users, 80 hosts and 200
  addresses;
- an admin host with true but benign daily alerts;
- an internal scanner tripping two high-severity rules hundreds of times;
- failed-login bursts and low-confidence intel hits;
- an intrusion of three to five steps in the last hours.

The target is that the compromised entities (attacker address, user, host)
rank in the top 5. **Met in 10 of 10 scenarios**, all within the top 4
(`tests/test_entity_risk_eval.py`, run on every change).

The first scoring, without the rarity weights and with progression over the
whole window, met it in 0 of 10. The scenarios were written by the same
author as the scoring, so they show the method works on these noise
patterns, not on every environment.

### Risk over time

![Risk over 30 days](images/entity-risk-history.png)

Risk is computed when a page asks for it. To show how it moved, a
background job also stores each entity's score per day (migration 049,
`apps/api/entity_risk_history.py`):

- **Hourly**, for each tenant with alerts in the last 14 days, the job
  writes today's ranking: the score, alerts, tactics and main factor of up
  to 5,000 entities, highest first. A day keeps its last run.
- **Days without a run** are replayed from the stored alerts as each day
  ended. This covers the last 13 days, so a new install or a tenant the job
  hasn't seen before doesn't start with an empty history, and a stretch the
  job was off doesn't leave gaps. The replay reads at most 20,000
  alerts, newest first, so on a very busy tenant the oldest replayed days
  can be lower than they were.
- Stored scores come from alerts and intel, today's as well as replayed
  days, so the series is consistent. Baseline anomalies aren't stored: they
  would cost queries per entity type for every tenant each hour. So an
  entity's current score on its page can be higher than today's stored one.
- On a day the job ran, an entity without a row had no alert risk, so its
  score is 0. Below the top 5,000 it is also stored as 0.

The entity page charts the last 30 days. Hovering a day shows its score,
alerts and main factor. The risk list shows the change since a week ago.

The job runs in the API process, in its own thread so it doesn't hold up
requests. With several API replicas, one runs each pass, through the
schedulers' Redis lease. Without Redis, each replica runs it; the rows they
write are the same and replace each other. `LOGFORGE_RISK_HISTORY_JOB=off`
turns it off on a replica.

## Behaviour baselines

For a user, host or address, its last 24 hours against its last 30 days:

| Anomaly | When |
|---|---|
| Unusual hours | activity at hours holding under 2% of its usual activity (needs 20+ events over 5+ days) |
| New country | activity from a country it has never been seen in (GeoIP enrichment, `attrs.geo.country`) |
| Volume | today's events above 3 standard deviations of its daily counts (the 3-sigma rule and severity scale of `services/anomaly_detector.py`) |
| Peer group | its spread today (hosts a user or address touches, users on a host) above 3× its peers' median and their 95th percentile, and at least 5 |

The entity page lists them, and the risk ranking adds the anomalies of the
top 30 users, hosts and addresses. If the baselines can't be read in time,
the ranking falls back to alerts and intel only, with a flag.

### Peer groups

A user's spread today (the hosts it touched) used to be compared with every
user of the tenant. Next to the sales team, an administrator always looked
unusual. Each user now has a peer group (migration 052,
`apps/api/peer_groups.py`): the first of these with at least 5 members.

1. **Department**, from `attrs.department` on the user's events. Zscaler NSS
   sends it, and any pipeline can set it.
2. **Directory group**: the smallest group the user belongs to, of at most
   500 members, so Domain Users says nothing. Memberships come from Group
   Management events (OCSF class 3006, such as Windows 4728, 4732 and 4756).
   A later removal takes the user out. The Windows pipeline now also records
   the group on removals (4729, 4733, 4757), which it didn't before.
3. **Activity**: users clustered by the services their events came from
   over 30 days (from the hourly summaries). Two users are linked when the
   Jaccard similarity of those sets is at least 0.5. Services more than 80%
   of all users have (a VPN, single sign-on) are left out, since they say
   nothing about a role.

A user is compared with the members of its group who were active today,
when there are at least 5 others. Otherwise, as before, it is compared with
everyone. The anomaly names the group ("14 distinct hosts today; its peer
group group: Server Admins (5 active) median 12 ..."). User names match
case-insensitively, without a `DOMAIN\` prefix or an `@domain` suffix.
Groups are refreshed daily by the entity activity job.

`tests/test_peer_groups_live.py` checks:

- Departments, directory groups (a removal taking a user out) and activity
  clusters are read from ClickHouse.
- An administrator who touched 14 hosts is usual among administrators, and
  is flagged when compared with everyone.
- Clustering separates developers from finance, and a cluster's services
  leave out the ones everyone has.

### Baselines from hourly summaries

Read from the logs, a baseline costs four scans of a tenant's last 30 days,
for every entity page and every risk ranking. A background job aggregates
each completed hour once instead (migration 051,
`apps/api/entity_activity.py`). For every user, host and address it stores
the events per service and country, and the other entities seen with it.

- **Hourly**, for all tenants at once, ten minutes after the hour ends. One
  `INSERT ... SELECT` per hour runs inside ClickHouse. A new install fills
  the last 31 days over its first runs (48 hours per run). To fill them at
  once, run `python apps/api/entity_activity.py backfill`.
- **Baselines read the summaries when they cover the period:** every hour of
  the 30 days aggregated, and the job at most 3 hours behind. Otherwise they
  read the logs as before. With summaries, "the last 24 hours" end at the
  last aggregated hour, so they lag the logs by up to about 2 hours.
- **The same anomalies.** `tests/test_entity_activity_live.py` runs one
  scenario both ways (a user at office hours from Germany for 20 days, then
  at 03:00 from Romania on 12 hosts) and compares the anomalies for users and
  hosts. The peer spread uses `uniq` (approximate above a few thousand)
  instead of `uniqExact`.
- **Data scopes** apply: the service is part of each row.
- **One replica runs it**, through the schedulers' Redis lease. The rows
  add up, so two replicas aggregating the same hour would double it. Without
  Redis, set `LOGFORGE_ENTITY_ACTIVITY_JOB=off` on all replicas but one. The
  pattern index job (`LOGFORGE_PATTERN_INDEX_JOB`) takes the same lease; its
  rows replace each other, so a second run costs only work.
- A repair aggregates one tenant's hour again
  (`ActivityStore.aggregate_hour(hour, tenant_id)`). An hour the job
  aggregated twice (stopped between the insert and its record) is deleted and
  aggregated again.

Locally, aggregating 31 days took 293 s for 109 M log rows (0.4 s per hour)
and stored 15 M rows (138 MiB; the benchmark data has many distinct users
and addresses). Baselines for the demo tenant took 0.02 to 0.15 s from the
summaries, against 3.7 to 29 s from the logs (three runs each, ClickHouse
with its parts on local MinIO).

## Log patterns

`| patterns`, the last stage of a LogforgeQL query, groups the lines the
query selects into templates. Variable parts become `<*>`:

```text
| where service = "sshd" | patterns
  436  authentication <*>
  242  Accepted <*> for <*> from <*> port <*> ssh2
   83  Failed <*> for <*> from <*> port <*> ssh2
```

![Log patterns](images/log-patterns.png)

It needs no language model. Lines are masked (addresses, UUIDs, hex ids,
versions, numbers), bucketed by length and first token, and joined to the
template they differ from least. At most 30% of a template's positions (at
least one) can become wildcards by merging. A fixed similarity ratio,
tried first, merged 64 distinct messages into one.

- `| patterns new` keeps the templates the same query never produced in the
  7 days before the window. `| patterns rare` keeps the new ones plus those
  seen at most twice.
- **Alerting on a sudden new pattern** is a saved search on
  `| where level = "error" | patterns new` with the condition "rows > 0".
  It uses the usual schedule, throttle and notification channels.
- **Speed:** 1 M lines (with a 200 k-line baseline) reduce to 20 templates
  in 8.5 s on 4 vCPUs. The target is under 30 s
  (`tests/bench/patterns_bench.py`, `docs/benchmarks/2026-11-20-patterns.json`).

### Patterns over days and months

Reading lines stops at 1 M per query. Over a long window, the lines after
that are never clustered, and a rare pattern in them is missed. So a
background job keeps each hour's templates (migration 050,
`apps/api/pattern_index.py`):

- **Hourly**, for each tenant with logs in the last 7 days, the job clusters
  every completed hour not indexed yet, per service and level. A run takes at
  most 48 hours with logs per tenant, oldest first, so a backlog catches up
  over a few runs. Hours without logs are recorded as indexed. For older
  hours, run
  `python apps/api/pattern_index.py backfill --tenant ID --days N` (ClickHouse
  from `CLICKHOUSE_HOST`, `CLICKHOUSE_PORT` and the other usual variables).
- **Busy hours are sampled.** An hour with more than 200,000 lines has its
  first 200,000 clustered, and their counts are scaled up to the hour's
  total. Counts in such hours are estimates.
- **Which queries use it.** `| patterns` over a day or more, on all logs or on
  services and levels, uses the index. For example: `| patterns`,
  `| where service = "api" | patterns new`, or
  `| where service = "api" and level = "error" | patterns`. Any other query
  (text search, other fields, `or`) reads the lines as before. The stored
  templates are clustered again by their counts. `new` compares against the
  stored templates of the 7 days before. Windows are rounded to whole hours.
- **The last hours** (the current one, and the last if the job hasn't reached
  it) are read from the logs and added. `query_info.patterns` in the
  response says where a result came from (`source`: `index` or `lines`) and
  how many of the window's hours aren't indexed (`hours_not_indexed`).
- **Data scopes** apply to the stored templates as to the logs.

On the demo tenant's last 7 days, `| patterns` from the lines took 7.9 s and
stopped at the 1 M-line cap, finding 2 patterns. From the index it took
0.01 s, counted all 2.8 M lines and found 10 patterns, including the rare
ones past the cap. One local run, 4 vCPUs. Indexing those 7 days took 9.6 s.

Clustering per hour and then by count gives the same templates and counts
as clustering all the lines in the tests. On real data, templates can be a
little finer, because services and levels are clustered apart before they
are merged.

## API

All need `security:read` (tenant admins, security analysts):

| Call | Returns |
|---|---|
| `GET /v1/entities?type=&q=` | entities, most recently seen first |
| `GET /v1/entities/risk?type=&limit=` | entities ranked by risk, each with its top factors and `score_7d_ago` (null when the job didn't run that day) |
| `GET /v1/entities/{type}/{value}` | summary, risk and rank, factors, `risk_history` (score per day over 30 days), anomalies, alerts, cases, related entities, and the query for its events |

`| patterns` runs through `POST /v1/query/logql` like any query.
