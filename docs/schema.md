# Common schema

Logforge uses [OCSF](https://schema.ocsf.io/) 1.3.0 (the Open
Cybersecurity Schema Framework, used by AWS Security Lake and others) as its
common vocabulary for security events. Each field also lists its
[OpenTelemetry semantic-convention](https://opentelemetry.io/docs/specs/semconv/)
name, for observability data. A rule, query or dashboard written against
schema fields works for any source once that source is mapped.

## Using schema fields

Write `ocsf.<path>`:

- in detection rules: `ocsf.src_endpoint.ip: 203.0.113.9`;
- in LogforgeQL: `| where ocsf.status_id = 2 | stats count() by ocsf.actor.user.name`.

A schema field resolves when it is read ("schema-on-read"):

1. An explicit `attrs.ocsf.<path>` wins. A source's mapping pipeline sets
   it, for example `class_uid: 3002` for a Windows 4625 event.
2. Otherwise the field takes the first non-empty value among today's fields
   in the table below, converted where noted.

Nothing extra is stored for events that need only the generic mapping. The
mapping lives in `apps/api/config/schema/ocsf_mapping.yml`, and this table
is checked against it in CI.

## Mapping of today's fields

| OCSF field | Type | From today's fields | OpenTelemetry | Meaning |
|---|---|---|---|---|
| `time` | timestamp_t (epoch ms) | `ts` (epoch_ms) | `Timestamp` | When the event occurred. |
| `message` | string_t | `msg` | `Body` | The log message. |
| `severity` | string_t | `level` | `SeverityText` | The event's level as sent (info, warn, error, ...). |
| `severity_id` | integer_t | `level` (severity_id) | `SeverityNumber (different scale)` | OCSF severity: 1 Informational, 3 Medium (warn), 4 High (error), 5 Critical, 6 Fatal. |
| `class_uid` | integer_t | set by the source's pipeline | — | Event class, e.g. 3002 Authentication, 4002 HTTP Activity, 1007 Process Activity. |
| `class_name` | string_t | set by the source's pipeline | — | Event class name, e.g. Authentication. |
| `category_uid` | integer_t | set by the source's pipeline | — | Event category, e.g. 3 Identity & Access Management, 4 Network Activity. |
| `activity_id` | integer_t | set by the source's pipeline | — | Activity within the class; for Authentication 1 Logon, 2 Logoff. |
| `activity_name` | string_t | `attrs.event_type`, `attrs.action` | `event.name` | The activity, e.g. Logon. |
| `status` | string_t | `attrs.result`, `attrs.outcome`, `attrs.status_text` (status_name) | — | Success or Failure. |
| `status_id` | integer_t | `attrs.result`, `attrs.outcome`, `attrs.status_text` (status_id) | — | 1 Success, 2 Failure, 99 Other. |
| `status_detail` | string_t | `attrs.reason`, `attrs.failure_reason` | — | Why it failed (bad password, locked out, ...). |
| `metadata.product.name` | string_t | `service` | `service.name` | The product or service that produced the event. |
| `metadata.correlation_uid` | string_t | `trace_id` | `trace_id` | Correlation (trace) id. |
| `device.hostname` | string_t | `host`, `attrs.hostname` | `host.name` | The host the event came from. |
| `actor.user.name` | string_t | `user_id`, `attrs.user`, `attrs.username`, `attrs.user_name`, `attrs.account` | `user.name` | The user who performed the activity (the account logging in, for Authentication). |
| `user.name` | string_t | `attrs.target_user`, `attrs.TargetUserName` | — | The user acted upon, when different from the actor. |
| `src_endpoint.ip` | ip_t | `src_ip`, `attrs.src_ip`, `attrs.source_ip`, `attrs.client_ip`, `attrs.remote_addr` | `client.address / source.address` | Where the activity came from. |
| `src_endpoint.port` | port_t | `attrs.src_port`, `attrs.source_port` | `client.port / source.port` | Source port. |
| `dst_endpoint.ip` | ip_t | `attrs.dst_ip`, `attrs.dest_ip`, `attrs.destination_ip`, `attrs.server_ip` | `server.address / destination.address` | Where the activity went. |
| `dst_endpoint.port` | port_t | `attrs.dst_port`, `attrs.dest_port`, `attrs.port` | `server.port / destination.port` | Destination port. |
| `dst_endpoint.hostname` | string_t | `attrs.dest_host`, `attrs.dhost` | `server.address` | Destination host name. |
| `connection_info.protocol_name` | string_t | `attrs.protocol`, `attrs.proto` | `network.protocol.name` | Network protocol. |
| `http_request.http_method` | string_t | `attrs.method`, `attrs.http_method` | `http.request.method` | HTTP method. |
| `http_request.url.path` | string_t | `attrs.uri`, `attrs.path`, `attrs.http_path`, `attrs.request_uri` | `url.path` | Request path. |
| `http_request.url.url_string` | url_t | `attrs.url` | `url.full` | Full URL. |
| `http_request.user_agent` | string_t | `attrs.user_agent`, `attrs.http_user_agent` | `user_agent.original` | User agent. |
| `http_response.code` | integer_t | `attrs.status_code`, `attrs.response`, `status` (nonzero_int) | `http.response.status_code` | HTTP status code. |
| `api.operation` | string_t | set by the source's pipeline | `rpc.method` | The API call, e.g. ConsoleLogin, SetIamPolicy, MailItemsAccessed, create (Kubernetes verb). |
| `api.service.name` | string_t | set by the source's pipeline | `rpc.service` | The service called, e.g. iam.amazonaws.com, storage.googleapis.com, Exchange. |
| `cloud.provider` | string_t | set by the source's pipeline | `cloud.provider` | The cloud, e.g. AWS, GCP. |
| `finding_info.uid` | string_t | set by the source's pipeline | `finding.uid` | The finding's id in the product that raised it. |
| `finding_info.title` | string_t | set by the source's pipeline | `finding.title` | The finding's title. |
| `finding_info.types` | string_t | set by the source's pipeline | `finding.type` | The finding's type, e.g. a GuardDuty type or an ASFF type. |
| `cloud.account.uid` | string_t | set by the source's pipeline | `cloud.account.id` | The cloud account, e.g. an AWS account id. |
| `cloud.region` | string_t | set by the source's pipeline | `cloud.region` | The cloud region. |
| `resources.type` | string_t | set by the source's pipeline | — | The type of the resource acted on, e.g. AwsS3Bucket, pods. |
| `resources.name` | string_t | set by the source's pipeline | — | The resource acted on. |
| `group.name` | string_t | `attrs.group`, `attrs.group_name` | — | The group in a group membership change. |
| `process.name` | string_t | `attrs.process_name`, `attrs.Image` | `process.executable.name` | Process name or image. |
| `process.cmd_line` | string_t | `attrs.command_line`, `attrs.CommandLine` | `process.command_line` | Command line. |
| `process.pid` | integer_t | `attrs.process_id`, `attrs.pid` (int) | `process.pid` | Process id. |
| `process.parent_process.pid` | integer_t | `attrs.parent_process_id`, `attrs.ppid` (int) | `process.parent_pid` | Parent process id. |
| `file.name` | string_t | `attrs.file_name` | `file.name` | File name. |
| `file.path` | string_t | `attrs.file_path` | `file.path` | File path. |
| `query.hostname` | string_t | `attrs.query`, `attrs.dns_query` | `dns.question.name` | DNS query name. |
| `reg_key.path` | string_t | `attrs.registry_key`, `attrs.TargetObject` | — | Windows registry key. |

Conversions:
- **severity_id:** the level name becomes OCSF's 0–6 scale.
- **status_id / status_name:** success, ok, accepted and similar become 1 /
  Success; failed, denied, invalid and similar become 2 / Failure; anything
  else becomes 99 / Other.
- **epoch_ms:** the timestamp in milliseconds.
- **int:** a number. **nonzero_int:** the same, with 0 treated as absent (the `status` column defaults to 0).

## Source mappings

Fields such as `class_uid`, `activity_id` and `status_id` describe *what
happened*, so only a source-specific mapping can set them. Logforge ships
mapping pipelines for the sources below. Each one sets the OCSF
Authentication class (3002) with activity Logon (1) and a status, plus the
user, source address and reason:

| Source | Built-in pipeline | Recognises |
|---|---|---|
| Linux auth (sshd) | `linux-auth` | Accepted / Failed password, Invalid user |
| Windows Security | `windows-security` | Event IDs 4624 (logon), 4625 (failed logon) |
| Okta System Log | `okta` | `user.session.start` with outcome SUCCESS / FAILURE |

For your own application logs, write a pipeline that sets the same fields
(see the [guide](pipelines.md)). The rule `lf-schema-failed-logon` (and
`lf-schema-logon-brute-force`) then detects failed logins from all of them,
unchanged.

## Search-time fields

You don't have to extract a field at ingest to query it. LogforgeQL can
pull fields out of the stored text when the query runs (schema-on-read):

```text
| rex "Failed password for (?<user>\S+) from (?<ip>\S+)" | stats count() by user, ip
| parse "order * by *" as order_id, customer | where order_id > 1000
| json field=attrs.payload "user.name" as who, "action" | stats count() by who, action
```

- **`rex [field=<f>] "<regex>"`:** each named group `(?<name>...)` becomes
  a field. Patterns use RE2 syntax, so lookaround and backreferences are
  refused.
- **`parse [field=<f>] "<text with *>" as a, b`:** each `*` captures up to
  the next literal text. The last `*`, at the end of the pattern, takes the
  rest of the line.
- **`json [field=<f>] "<path>" [as name], ...`:** reads JSON text, a dotted
  path from the root.

The default field is `msg`. Extracted names can be used by later `where`
(numbers compare as numbers), `stats ... by` and `sort`, and each returned
log carries them under `extracted`. Patterns and paths are bound
parameters, never SQL text. Write `\"` for a quote inside a pattern. Names
must be new: `status` or `level` would be refused.

See [Benchmarks](benchmarks/README.md) for what extraction costs against a
field extracted at ingest.

## Field explorer

![Field explorer](images/field-explorer.png)

In the Log Explorer, **Fields** opens the field catalogue:
- every field in the latest events of the time range, with its type and
  how often it appears;
- then the common-schema fields that resolve for those events.

Click a field to see its exact top values and their share. Click **+** or
**−** on a value to add `| where field = value` (or `!=`) to the query.
The query bar also autocompletes these field names.

The same data is available through the API:
- `GET /v1/fields?window=24h`: the catalogue (see below);
- `GET /v1/fields/values?field=attrs.http.status&window=24h`: exact top
  values, plus total and distinct counts;
- `GET /v1/fields/history?field=attrs.status&window=31d`: per day, the
  events, how many had the field, each type it had, and the days its main
  type changed.

### The persistent field catalogue

Every field of every event is counted as it is stored (migration 047, a
materialized view into `field_index_mt`). The counts are kept per tenant,
day, service and type for 400 days. Covered fields:

- the top-level columns that have a value;
- `attrs` paths three levels deep (`attrs.a`, `attrs.a.b`, `attrs.a.b.c`).
  A deeper object is recorded as `object`.

Types are `string`, `number`, `boolean`, `array`, `object` and `ip` (a
string that parses as an address).

So the catalogue lists:

- every field in the window, including one that appeared in a single event
  a week ago, which a sample would miss;
- exact event counts and presence;
- first and last seen;
- every type a field has had: `types` and `type_changed`, for example a
  `status` that was a number and became a string after a shipper change.

Example values, cardinality and the derived `ocsf.*` fields still come from
a sample of the most recent events (2,000 by default). Fields marked
`indexed: false` are known only from that sample.

Events stored before migration 047 aren't in the index. Index them once with:

```bash
python scripts/backfill_field_index.py
```

It runs the view's own SELECT over `logs_raw_mt`, day by day, for events
older than the view. Run it once: running it again counts those days twice.

**What it costs.** Measured on ClickHouse 23.8 by inserting a million events
with ten `attrs` fields, three levels deep: 13.0 s with the index against
7.2 s without, about 6 µs more per event. The view expands each event into
one row per field and groups them. At this stack's measured end-to-end
ingest (about 180 to 1,900 events per second, bounded by detection;
[benchmarks](benchmarks/README.md)), that is roughly 1% of one ClickHouse
core. The end-to-end benchmark could not complete in the container where
this was built, so the end-to-end effect is not measured here.

## OCSF classes and conformance

Each pack's pipelines set an event's OCSF class (`attrs.ocsf.class_uid`) and
the class's fields. `apps/api/config/schema/ocsf_classes.yml` lists, for each
class the packs use, the fields an event of that class should carry. A
field is on the list only if the sources sending that class can supply it.
auditd's SYSCALL record, for example, has neither the command line nor the
file path, so neither is required of Process or File System Activity.

Pack CI checks every pack's sample events against it. Every event needs a
class, and at least 95% of the listed fields must resolve (as `ocsf.<path>`
does in a query). Samples marked `ocsf: false`, plain application lines, are
left out.

| Class | Fields checked |
|---|---|
| 1001 File System Activity | time, actor.user.name, process.name, device.hostname |
| 1007 Process Activity | time, actor.user.name, process.name, device.hostname |
| 1008 Event Log Activity | time, actor.user.name, device.hostname |
| 2004 Detection Finding | time, finding_info.uid, finding_info.title, severity_id |
| 3001 Account Change | time, actor.user.name, user.name, status, activity_name |
| 3002 Authentication | time, user.name (who signed in), status, status_id, activity_id (1 Logon, 2 Logoff), src_endpoint.ip |
| 3004 Entity Management | time, actor.user.name, entity.name, entity.type, activity_name |
| 3006 Group Management | time, actor.user.name, user.name, activity_name |
| 4001 Network Activity | time, src_endpoint.ip, dst_endpoint.ip, dst_endpoint.port, connection_info.protocol_name |
| 4002 HTTP Activity | time, src_endpoint.ip, http_request.http_method, http_request.url.path, http_response.code |
| 4003 DNS Activity | time, src_endpoint.ip, dst_endpoint.ip, query.hostname, query.type |
| 4009 Email Activity | time, email.from, email.to, email.subject, email.message_uid, src_endpoint.ip |
| 4012 Email URL Activity | time, email_uid, url.url_string, disposition |
| 6003 API Activity | time, actor.user.name, api.operation, src_endpoint.ip, status |
| 6006 File Hosting Activity | time, actor.user.name, file.name, src_endpoint.ip, activity_name |

Results on the shipped packs' samples (2026-11-29):

| Pack | Classes | Fields mapped |
|---|---|---|
| aws | Network Activity, API Activity | 100% |
| entra | Authentication, Account Change | 100% |
| gcp | API Activity | 100% |
| github | API Activity, Account Change | 100% |
| identity (Okta, Google Workspace) | Authentication, Account Change | 97.9%: one admin event names no target user |
| kubernetes | API Activity (container logs: none) | 100% |
| linux | Authentication, Process, File System Activity (syslog: none) | 98.4%: one file read by a system process has no login user |
| m365 | Authentication, API Activity | 100% |
| web | HTTP Activity (error log: none) | 100% |
| zeek, suricata, fortinet | Network, DNS, HTTP Activity, Detection Finding, Authentication | 100% |
| cisco-asa | Network Activity, Authentication, Detection Finding | 97%: AAA success (113004) carries no client address; ICMP has no port |
| duo, proofpoint, slack | Authentication, Account Change, Email and Email URL Activity, API and File Hosting Activity, Group Management | 100% |
| pingone | Authentication, Account Change, Entity Management | 98.5%: admin-console access checks carry no client address |
| windows | Authentication, Group Management, Process, Network, Event Log Activity | 100% |

The first measurement found 63% to 91% on six packs. The fixes:

- network events now set their protocol (VPC Flow, Sysmon);
- API events carry their operation and outcome (GitHub, Microsoft 365);
- sign-ins set `user.name`, the user who signed in (Okta, Google Workspace,
  sshd);
- sudo commands are Process Activity;
- auditd file opens are File System Activity and auditd logins are
  Authentication;
- Sysmon events carry the process name, and Windows group changes the member
  and the activity.

## Rules on the schema

These rules name OCSF fields only, so one rule covers every source mapped to
the class. `tests/test_schema_rules_across_packs.py` runs each one over
every pack's parsed samples. Each must fire on exactly the events it
describes, from at least two sources.

| Rule | Class | Fires on (pack samples) |
|---|---|---|
| `lf-schema-failed-logon`: a failed logon | Authentication: activity Logon, status Failure | every failed sign-in in crowdstrike, entra, identity (Okta and Google Workspace), linux (sshd), m365, mde and windows |
| `lf-schema-logon-brute-force`: 5 or more failed logons from one address in 5 minutes, counted across sources | the rule above | (a correlation, see `tests/test_schema_detection_across_sources.py`) |
| `lf-schema-process-from-temp`: a process started from a temporary directory | Process Activity | Linux auditd (`/tmp/.cache/xmrig`), Windows Sysmon (`AppData\Local\Temp\winupdate.exe`), Defender for Endpoint (`AppData\Local\Temp\procdump64.exe`) |
| `lf-schema-cloud-audit-logging-disabled`: a cloud audit trail stopped or deleted | API Activity | AWS CloudTrail `StopLogging`, GCP `DeleteSink` |

Before this check, the failed-logon rule fired only on Linux among the
packs. The Entra, Okta, Google Workspace, Microsoft 365 and Windows
mappings didn't set `activity_id`, and Windows didn't set `status_id`.
Authentication now requires both, so pack CI catches it if they go missing.

Each pack's own rules still use its flat fields (`event_type`, `outcome`
and so on), which its pipeline writes next to the OCSF ones. Both keep
working.
