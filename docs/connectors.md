# Pull connectors

Some sources can't send logs: SaaS and cloud APIs only answer when asked.
A **connector** polls one of them on a schedule and ingests what's new, through
the same path as `POST /v1/ingest/logs/batch` (pipelines, detection, storage,
the ingest meter). Settings → **Connectors**, or `/v1/connectors`.

| Connector | Polls | Needs |
|---|---|---|
| Okta System Log (`okta`) | `/api/v1/logs`, following Okta's own cursor | the Okta domain; an API token that can read the System Log |
| Microsoft Entra ID (`entra_id`) | Microsoft Graph `auditLogs/signIns` and `auditLogs/directoryAudits` | the directory (tenant) ID; an app registration's client ID and secret with `AuditLog.Read.All` and `Directory.Read.All` (application permissions); sign-ins need Entra ID P1 or P2 |
| Google Workspace (`google_workspace`) | Admin SDK Reports API, per application (`login`, `admin` by default; also `token`, `drive`, `saml` …) | a service account key (JSON) with domain-wide delegation of `admin.reports.audit.readonly`, and a super admin it acts as |
| Microsoft 365 audit log (`m365_audit`) | Office 365 Management Activity API: starts a subscription per content type (`Audit.AzureActiveDirectory`, `Audit.Exchange`, `Audit.SharePoint`, `Audit.General` by default; also `DLP.All`), lists its content blobs a day at a time and reads each blob once | auditing on in Microsoft Purview; the directory (tenant) ID; an app registration's client ID and secret with the Office 365 Management APIs permission `ActivityFeed.Read` (`ActivityFeed.ReadDlp` for DLP), admin-consented. Commercial, GCC, GCC High and DoD clouds. Microsoft keeps content for 7 days, so a first run reads at most that |
| AWS CloudTrail (`aws_cloudtrail`) | the S3 bucket the trail delivers to: every account (organization trails too) and region under `AWSLogs/` | the bucket (and its key prefix, if any); an access key with `s3:ListBucket` and `s3:GetObject` on it |
| AWS S3 via SQS (`aws_s3_sqs`) | an SQS queue receiving the bucket's `ObjectCreated` notifications (directly, through SNS or through EventBridge); reads each object named, gzip or plain: CloudTrail, VPC Flow Logs, ALB access logs, JSON lines or text, detected from the key or set | the queue URL; an access key with `sqs:ReceiveMessage`, `sqs:DeleteMessage` and `sqs:ChangeMessageVisibility` on the queue and `s3:GetObject` on the bucket (`kms:Decrypt` for KMS-encrypted objects) |
| Google Cloud Pub/Sub (`gcp_pubsub`) | a pull subscription: GCP Cloud Audit Logs and other Cloud Logging entries a log sink routes to the topic, or any messages | the subscription (`projects/PROJECT/subscriptions/NAME`, ack deadline 60 s or more); a service account key (JSON) with `roles/pubsub.subscriber` on it |
| GitHub audit log (`github_audit`) | `/orgs/{org}/audit-log`, oldest first | GitHub Enterprise Cloud (or Server, with its API URL); a token with `read:audit_log` |
| JSON API (`http_json`) | any HTTPS URL returning a JSON list of events and accepting a "newer than" parameter | the URL, the time field, the parameter name; optionally an `Authorization` header |

## How a run works

- Every 30 seconds one API replica checks which connectors are due (each
  has its own interval, 1 minute to 1 day).
- A run fetches up to 20 pages from the connector's **checkpoint** (where
  it stopped). Each page is queued for ingest, and the checkpoint is saved
  only once the broker holds the page: a crash in between re-reads that
  page instead of skipping it (at least once).
- Events carry the user, source IP, outcome and country in their usual
  fields. Each connector sends what its [content pack](packs.md)'s pipeline
  expects: the raw event in `msg`, under the pack's service (`okta` and
  `gworkspace` for the *identity* pack, `cloudtrail` for *aws*, `entra_id`
  for *entra*, `github` for *github*). Install the pack and it maps events to
  OCSF and runs its rules; `tests/test_connector_packs.py` runs each pack's
  own checks on connector output. Until a pack rewrites `msg`, a readable
  one-line summary is in `attrs.summary`.
- Pulled events count towards ingest volume like any other.

Entra ID and Google Workspace read several streams, each with its own
place: a stream reads from the newest event it stored, follows the
source's page links, and moves on only once all pages are read. Events at
exactly that time come back with the next query; their ids are kept, so
they aren't stored twice. Sign-ins and logins carry `outcome` (success or
failure), the user, source IP and country; Entra directory audits and
Google admin events carry the action.

CloudTrail keeps its place per account and region: file names sort by
time within one region's folder, not across regions, so a region whose
files arrive late is still read. Events carry the API call
(`attrs.event_name`), who made it, the source IP when it's an address,
`outcome` (failure when CloudTrail recorded an error code) and the region.

**S3 via SQS** reads objects as soon as they are written, instead of
listing the bucket: the queue is the cursor, so there is no checkpoint. A
run receives up to ten messages at a time (more while the queue is full,
up to 20 pages), reads the objects they name and queues their events; the
messages are deleted only once the broker holds the events, and until then
stay hidden for 5 minutes, after which SQS hands them out again (a crash
re-reads an object, never loses one). Give the queue a dead-letter queue
(redrive policy) so an object that keeps failing stops coming back. With
`format: auto` the key decides: `.../CloudTrail/...` (digest files are
skipped), `.../vpcflowlogs/...` (the header line is skipped),
`.../elasticloadbalancing/...`, `*.jsonl`; anything else is read one event
per line. Events go to the pack's service (`cloudtrail`, `vpcflow`) unless
**Service** says otherwise, with `attrs.s3_bucket` and `attrs.s3_key`. An
object over 256 MB, or that isn't valid gzip, is skipped and reported as an
error event under service `logforge-connectors`, so the queue keeps moving.

**GuardDuty and Security Hub findings** come through the same connector. An
EventBridge rule that matches `source: aws.guardduty` or `aws.securityhub`
can send the findings to the queue, directly or through SNS. Each finding is
then an event (service `aws_findings`) rather than an object to read; a
Security Hub event that carries several findings becomes one event per
finding. The `aws-security` pack maps them.
Notifications for other events (deletes, `s3:TestEvent`) are deleted.
Both the queue URL and any custom endpoint pass the SSRF guard.

**Pub/Sub** works the same way: the subscription is the cursor. A run pulls
up to 500 messages at a time and acknowledges them only once the broker
holds their events; unacknowledged messages come back after the
subscription's ack deadline. A message that is a Cloud Logging entry (a
log sink's output) becomes one event: its time, severity and resource,
and for Cloud Audit Logs (service `gcp_audit`) the method, principal
(`user_id`), caller IP (`src_ip`) and outcome; other log entries go to
`gcp_logging`. Other messages are read like [Kafka records](kafka-receiver.md):
log-shaped JSON keeps its fields, anything else is text, under **Service**
or the subscription's name, with the message attributes. To send audit logs:
`gcloud logging sinks create logforge pubsub.googleapis.com/projects/P/topics/T --log-filter='logName:"cloudaudit.googleapis.com"'`,
then grant the sink's writer identity `roles/pubsub.publisher` on the topic.

## Failures and health

A failed run leaves the checkpoint where it was and backs off: 1, 2, 4 …
up to 60 minutes, or as long as the source asked (`429` with
`Retry-After` or a rate-limit reset header). Each connector shows its health:
the last run, last success, the last error and how many runs in a row
failed, events in the last run and in total, and the next run.
**Run now** runs it immediately.

## Security

- Tokens are sealed with `LOGFORGE_SECRETS_KEY` (as for integrations) and
  never returned: the API and the page show only which are set.
- Managing connectors needs the settings permissions (tenant admins).
- Connectors may not reach private, loopback or link-local addresses (the
  URL is the tenant's choice; this would otherwise reach ClickHouse or a
  cloud metadata service), including `next` links a source returns, and
  don't follow redirects. `LOGFORGE_ALLOW_PRIVATE_INTEGRATIONS=true` allows
  internal services, for connectors and integrations alike.

## Adding a connector

A connector is a class in `apps/api/connectors/sources.py` with its fields
and a `fetch(ctx, checkpoint)` returning a page of events, the checkpoint
after them and whether more are waiting; `tests/test_pull_connectors.py`
shows how to test one against a fake of its API.
