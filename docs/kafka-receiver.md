# Kafka receiver

If your logs already flow through Kafka (or Redpanda, Confluent Cloud,
Amazon MSK, or Azure Event Hubs' Kafka endpoint), the Kafka receiver
consumes those topics and ingests the records, with nothing else to
deploy. It runs beside the API (`python -m kafka_receiver`) and posts to
`POST /v1/ingest/logs/batch` with an ingest key. Records then go through
exactly the same steps as any other ingest: the tenant comes from the key,
then pipelines, detection, storage and the ingest meter.

## Delivery

Offsets are committed only **after the API accepted a batch**. While the
API refuses (an outage, the tenant's ingest limit), the receiver keeps
retrying the same batch, backing off up to 30 seconds, and reads nothing
further, so Kafka holds the backlog. If the receiver stops before a
commit, the records are delivered again. Delivery is at least once:
nothing is lost, and a record can be stored twice.

Replicas share a consumer group, so Kafka splits the partitions between
them. More replicas than partitions just stand by.

## Records

- **A JSON object that looks like a log** (it has `msg` or `message`) keeps
  its fields:
  - `ts` / `timestamp` / `@timestamp` / `time`
  - `level` / `severity` (normalised: `WARNING` → `warn`)
  - `service`, `host` / `hostname`, `trace_id`, `span_id`, `user_id`, `src_ip`
  - an `attrs` object.
  
  Every other key goes into `attrs`.
- **Anything else** (other JSON, plain text, CEF, syslog lines) is stored
  as text in `msg`. Use a [pipeline](pipelines.md) (`LOGFORGE_KAFKA_PIPELINE`,
  or routing by service) to parse it. `LOGFORGE_KAFKA_FORMAT=raw` keeps even
  log-shaped JSON as text, for a pipeline that expects it.
- `service` defaults to the topic name, so a [content pack](packs.md)'s
  routing works when topics are named after sources. Set
  `LOGFORGE_KAFKA_SERVICE` to use one service for all topics.
- When the record has no time of its own, the Kafka record timestamp is
  used.
- Every event carries `attrs.kafka_topic`, `kafka_partition`,
  `kafka_offset` and, when present, `kafka_key`.
- Values over 64 KiB are cut there.

## Running it

| Variable | Default | |
|---|---|---|
| `LOGFORGE_INGEST_KEY` | | an API key with `logs:write` (`lf_...`), required |
| `LOGFORGE_API_URL` | `http://api:8080` | |
| `LOGFORGE_KAFKA_BROKERS` | | `host:port,host:port`, required |
| `LOGFORGE_KAFKA_TOPICS` | | comma-separated topics |
| `LOGFORGE_KAFKA_TOPIC_PATTERN` | | or a regular expression (`^logs\.`) |
| `LOGFORGE_KAFKA_GROUP` | `logforge-receiver` | the consumer group |
| `LOGFORGE_KAFKA_START` | `latest` | where a new group starts: `latest` or `earliest` |
| `LOGFORGE_KAFKA_FORMAT` | `auto` | `auto`, `json` or `raw` |
| `LOGFORGE_KAFKA_SERVICE` | the topic | |
| `LOGFORGE_KAFKA_SECURITY` | `PLAINTEXT` | `SSL`, `SASL_PLAINTEXT`, `SASL_SSL` |
| `LOGFORGE_KAFKA_SASL_MECHANISM` | `PLAIN` | `SCRAM-SHA-256`, `SCRAM-SHA-512` |
| `LOGFORGE_KAFKA_USERNAME`, `_PASSWORD` | | for SASL |
| `LOGFORGE_KAFKA_CA_FILE` | | an extra CA for SSL |
| `LOGFORGE_KAFKA_PIPELINE` | | an ingest pipeline for every record |
| `LOGFORGE_KAFKA_HEALTH` | `8515` | `GET /stats`: received, sent, failed posts |

**Docker compose** (defaults to the stack's own Redpanda):

```bash
LOGFORGE_INGEST_KEY=lf_... LOGFORGE_KAFKA_TOPICS=app-logs docker compose -f infra/docker/compose.yml --profile kafka up -d kafka-receiver
```

**Helm:**

```yaml
kafkaReceiver:
  enabled: true
  brokers: b-1.msk.example:9096,b-2.msk.example:9096
  topics: app-logs,audit
  security: SASL_SSL
  saslMechanism: SCRAM-SHA-512
  saslSecret: logforge-kafka-sasl     # keys: username, password
  ingestKeySecret: logforge-kafka     # key: ingest-key
```

**Azure Event Hubs** speaks Kafka on port 9093. Use these settings:

- `LOGFORGE_KAFKA_BROKERS=<namespace>.servicebus.windows.net:9093`
- `SECURITY=SASL_SSL`, `SASL_MECHANISM=PLAIN`
- username `$ConnectionString`, and the namespace's connection string as the password.

Azure Monitor (the Activity Log and resources' diagnostic settings) exports
to an Event Hub in batches: each message is `{"records": [...]}`. The
receiver makes one event per record, with the record's JSON as the message
and its `time` as the timestamp. For the Activity Log, set
`LOGFORGE_KAFKA_SERVICE=azure_activity` so the `azure` pack maps it. Any
other message is one event, as before.

## Event Hubs over AMQP

The Basic tier of Event Hubs has no Kafka endpoint, and some namespaces turn it off. For those,
`python -m eventhub_receiver` (`apps/api/eventhub_receiver.py`, in the API image) reads an event hub
natively with Azure's own SDK, over AMQP on port 5671 or WebSockets on port 443:

```bash
LOGFORGE_API_URL=http://api:8080 LOGFORGE_INGEST_KEY=lf_... \
LOGFORGE_EVENTHUB_CONNECTION='Endpoint=sb://acme.servicebus.windows.net/;SharedAccessKeyName=logforge;SharedAccessKey=...' \
LOGFORGE_EVENTHUB_NAME=insights-activity-logs LOGFORGE_EVENTHUB_CONSUMER_GROUP=logforge \
python -m eventhub_receiver
```

- **Authentication:** a connection string with Listen rights. Alternatively,
  `LOGFORGE_EVENTHUB_NAMESPACE` with a managed identity, workload identity or Entra app, through
  `azure-identity`.
- **Mapping:** events are mapped as Kafka records are, so Azure Monitor's `{"records": [...]}`
  batches become one event per record. They carry `attrs.eventhub_name`, `eventhub_partition` and
  `eventhub_sequence`.
- **Delivery:** a partition's checkpoint moves only after the API accepted that partition's batch,
  so delivery is at least once. While the API refuses, that partition waits.
- **Checkpoints:** kept in a JSON file (`LOGFORGE_EVENTHUB_CHECKPOINTS`), so run one replica per
  consumer group with a volume, like the WEF collector. Sharing partitions across replicas would
  need Azure's blob checkpoint store, which isn't wired in.
- **Tested:** the mapping, the checkpoint-after-accept rule and the checkpoint file
  (`tests/test_eventhub_receiver.py`), against the batches the SDK hands the receiver. The AMQP
  transport is Azure's SDK, not exercised in CI: there is no namespace or emulator there.

## Tested

`tests/test_kafka_receiver.py` runs against a real broker (the stack's
Redpanda):

- A batch the API refused twice is delivered and committed once.
- A new consumer in the group reads nothing again.
- Records polled while the API was down, then abandoned in a crash, are
  delivered again to the next consumer.
