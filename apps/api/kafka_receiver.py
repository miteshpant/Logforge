"""
Kafka receiver (enterprise plan 2.1): `python -m kafka_receiver`.

Consumes the customer's own Kafka topics (Kafka, Redpanda, Confluent Cloud,
MSK, Event Hubs' Kafka endpoint) and posts the records to the API's
POST /v1/ingest/logs/batch with an ingest key, like the syslog receiver.
Offsets are committed only after the API accepted the batch, so a crash or
an API outage re-delivers records (at least once) instead of losing them;
while the API refuses, consumption pauses. docs/kafka-receiver.md.

    LOGFORGE_API_URL=http://api:8080
    LOGFORGE_INGEST_KEY=lf_...                    an API key with logs:write
    LOGFORGE_KAFKA_BROKERS=broker1:9092,...
    LOGFORGE_KAFKA_TOPICS=app-logs,audit          or LOGFORGE_KAFKA_TOPIC_PATTERN=^logs\\.
    LOGFORGE_KAFKA_GROUP=logforge-receiver        consumer group
    LOGFORGE_KAFKA_FORMAT=auto                    auto | json | raw
    LOGFORGE_KAFKA_SERVICE=                       default: the topic name
    LOGFORGE_KAFKA_START=latest                   latest | earliest (a new group)
    LOGFORGE_KAFKA_SECURITY=PLAINTEXT             PLAINTEXT | SSL | SASL_PLAINTEXT | SASL_SSL
    LOGFORGE_KAFKA_SASL_MECHANISM=PLAIN           PLAIN | SCRAM-SHA-256 | SCRAM-SHA-512
    LOGFORGE_KAFKA_USERNAME / _PASSWORD           for SASL
    LOGFORGE_KAFKA_CA_FILE                        extra CA for SSL
    LOGFORGE_KAFKA_PIPELINE=                      optional ingest pipeline
    LOGFORGE_KAFKA_HEALTH=8515                    GET /stats

A JSON record that looks like a log (it has msg or message) keeps its
fields: ts/timestamp/@timestamp, level/severity, service, host, trace_id,
user_id, src_ip, and the rest as attrs. Anything else is stored as text in
msg. Every event gets attrs.kafka_topic, kafka_partition and kafka_offset.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import ssl
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from ingest_client import IngestClient, require_key

logger = logging.getLogger("kafka_receiver")

MAX_RECORDS = 500
MAX_MESSAGE = 64 * 1024
TOP = {"ts": "ts", "timestamp": "ts", "@timestamp": "ts", "time": "ts",
       "level": "level", "severity": "level", "lvl": "level",
       "service": "service", "host": "host", "hostname": "host", "trace_id": "trace_id", "span_id": "span_id",
       "user_id": "user_id", "src_ip": "src_ip", "msg": "msg", "message": "msg"}
LEVELS = {"warning": "warn", "err": "error", "critical": "fatal", "crit": "fatal", "information": "info",
          "informational": "info", "notice": "info", "trace": "debug"}


def log_from_dict(doc: Dict[str, Any]) -> Dict[str, Any]:
    """A log-shaped JSON object as a LogEntry-shaped event: the known fields
    at the top, the rest (and any `attrs` object) in attrs."""
    event: Dict[str, Any] = {}
    attrs: Dict[str, Any] = {}
    for k, v in doc.items():
        name = TOP.get(k)
        if name and name not in event and v not in (None, ""):
            event[name] = v if name in ("ts",) or isinstance(v, str) else str(v)
        elif k == "attrs" and isinstance(v, dict):
            attrs.update(v)
        else:
            attrs[k] = v
    if not isinstance(event.get("msg"), str):
        event["msg"] = json.dumps(event.get("msg"), default=str)
    level = str(event.get("level") or "info").lower()
    event["level"] = LEVELS.get(level, level if level in ("debug", "info", "warn", "error", "fatal") else "info")
    event["attrs"] = attrs
    return event


def to_event(topic: str, partition: int, offset: int, value: Optional[bytes], timestamp_ms: Optional[int],
             fmt: str = "auto", service: str = "", key: Optional[bytes] = None) -> Dict[str, Any]:
    text = (value or b"")[:MAX_MESSAGE].decode("utf-8", errors="replace")
    doc: Any = None
    if fmt in ("auto", "json"):
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
    if isinstance(doc, dict) and ("msg" in doc or "message" in doc):
        event = log_from_dict(doc)
    else:
        event = {"msg": text or "(empty)", "level": "info", "attrs": {}}
    attrs = event["attrs"]
    event.setdefault("service", service or topic)
    event.setdefault("host", "kafka")
    if "ts" not in event and timestamp_ms:
        event["ts"] = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).isoformat()
    attrs.update({"kafka_topic": topic, "kafka_partition": partition, "kafka_offset": offset})
    if key:
        attrs["kafka_key"] = key[:256].decode("utf-8", errors="replace")
    return event


def to_events(topic: str, partition: int, offset: int, value: Optional[bytes], timestamp_ms: Optional[int],
              fmt: str = "auto", service: str = "", key: Optional[bytes] = None) -> List[Dict[str, Any]]:
    """One message as events. Azure Monitor exports (Activity Log, diagnostic logs) through Event Hubs carry a
    batch, {"records": [...]}: one event per record, the record's JSON as msg, its `time` as ts."""
    if fmt in ("auto", "json") and value and value.lstrip()[:12].startswith(b'{"records"'):
        try:
            doc = json.loads(value[:MAX_MESSAGE].decode("utf-8", errors="replace"))
        except ValueError:
            doc = None
        records = doc.get("records") if isinstance(doc, dict) and len(doc) == 1 else None
        if isinstance(records, list) and records and all(isinstance(r, dict) for r in records):
            out = []
            for i, record in enumerate(records):
                event = {"msg": json.dumps(record, separators=(",", ":")), "level": "info",
                         "service": service or topic, "host": "kafka",
                         "attrs": {"kafka_topic": topic, "kafka_partition": partition, "kafka_offset": offset,
                                   "kafka_record": i}}
                if record.get("time"):
                    event["ts"] = str(record["time"])
                elif timestamp_ms:
                    event["ts"] = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).isoformat()
                out.append(event)
            return out
    return [to_event(topic, partition, offset, value, timestamp_ms, fmt, service, key)]


class KafkaReceiver:
    def __init__(self, consumer, client: IngestClient, fmt: str = "auto", service: str = ""):
        self.consumer, self.client, self.fmt, self.service = consumer, client, fmt, service
        self.stats = {"received": 0, "sent": 0, "failed_posts": 0, "batches": 0}

    async def step(self, timeout_ms: int = 1000) -> int:
        """One poll: post what arrived, retrying until the API takes it, then commit."""
        polled = await self.consumer.getmany(timeout_ms=timeout_ms, max_records=MAX_RECORDS)
        batch = [e for records in polled.values() for r in records
                 for e in to_events(r.topic, r.partition, r.offset, r.value, r.timestamp, self.fmt, self.service, r.key)]
        if not batch:
            return 0
        self.stats["received"] += len(batch)
        delay = 1.0
        while not await self.client.post(batch):  # don't read further while the API refuses
            self.stats["failed_posts"] += 1
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
        offsets = {tp: records[-1].offset + 1 for tp, records in polled.items() if records}
        await self.consumer.commit(offsets)
        self.stats["sent"] += len(batch)
        self.stats["batches"] += 1
        return len(batch)

    async def run(self) -> None:
        while True:
            await self.step()


def consumer_from_env():
    from aiokafka import AIOKafkaConsumer
    from aiokafka.helpers import create_ssl_context

    security = os.getenv("LOGFORGE_KAFKA_SECURITY", "PLAINTEXT").upper()
    kw: Dict[str, Any] = dict(
        bootstrap_servers=os.environ["LOGFORGE_KAFKA_BROKERS"],
        group_id=os.getenv("LOGFORGE_KAFKA_GROUP", "logforge-receiver"),
        enable_auto_commit=False, auto_offset_reset=os.getenv("LOGFORGE_KAFKA_START", "latest"),
        security_protocol=security, client_id="logforge-kafka-receiver")
    if "SSL" in security:
        ctx: ssl.SSLContext = create_ssl_context(cafile=os.getenv("LOGFORGE_KAFKA_CA_FILE") or None)
        kw["ssl_context"] = ctx
    if security.startswith("SASL"):
        kw.update(sasl_mechanism=os.getenv("LOGFORGE_KAFKA_SASL_MECHANISM", "PLAIN"),
                  sasl_plain_username=os.environ["LOGFORGE_KAFKA_USERNAME"],
                  sasl_plain_password=os.environ["LOGFORGE_KAFKA_PASSWORD"])
    topics = [t.strip() for t in os.getenv("LOGFORGE_KAFKA_TOPICS", "").split(",") if t.strip()]
    pattern = os.getenv("LOGFORGE_KAFKA_TOPIC_PATTERN", "")
    if not topics and not pattern:
        raise SystemExit("set LOGFORGE_KAFKA_TOPICS or LOGFORGE_KAFKA_TOPIC_PATTERN")
    consumer = AIOKafkaConsumer(*topics, **kw)
    if pattern:
        consumer.subscribe(pattern=re.compile(pattern).pattern)
    return consumer


async def serve_stats(receiver: KafkaReceiver, port: int):
    async def stats(reader, writer):
        await reader.readline()
        body = json.dumps(receiver.stats).encode()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                     + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
        await writer.drain()
        writer.close()

    return await asyncio.start_server(stats, "0.0.0.0", port)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    key = require_key(os.getenv("LOGFORGE_INGEST_KEY", ""))
    fmt = os.getenv("LOGFORGE_KAFKA_FORMAT", "auto")
    if fmt not in ("auto", "json", "raw"):
        raise SystemExit("LOGFORGE_KAFKA_FORMAT must be auto, json or raw")
    consumer = consumer_from_env()
    client = IngestClient(os.getenv("LOGFORGE_API_URL", "http://api:8080"), key,
                          os.getenv("LOGFORGE_KAFKA_PIPELINE", ""), name="kafka")
    receiver = KafkaReceiver(consumer, client, fmt, os.getenv("LOGFORGE_KAFKA_SERVICE", ""))
    await consumer.start()
    await serve_stats(receiver, int(os.getenv("LOGFORGE_KAFKA_HEALTH", "8515")))
    logger.info("kafka receiver: %s -> %s", os.environ["LOGFORGE_KAFKA_BROKERS"], client.api_url)
    try:
        await receiver.run()
    finally:
        await consumer.stop()


if __name__ == "__main__":
    asyncio.run(main())
