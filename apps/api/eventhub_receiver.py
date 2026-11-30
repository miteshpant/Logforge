"""
Azure Event Hubs receiver over AMQP (enterprise plan 2.1): `python -m eventhub_receiver`.

The Kafka receiver reads Event Hubs through their Kafka endpoint, which the Basic tier doesn't have and
some namespaces turn off. This reads them natively, with Azure's own SDK (azure-eventhub, AMQP over
TLS on 5671, or WebSockets on 443), and posts the events to POST /v1/ingest/logs/batch with an ingest
key, like the other receivers. A partition's checkpoint moves only after the API accepted that
partition's batch, so a crash or an API outage re-delivers events (at least once) rather than losing
them; while the API refuses, that partition waits. docs/kafka-receiver.md#event-hubs-over-amqp.

    LOGFORGE_API_URL=http://api:8080
    LOGFORGE_INGEST_KEY=lf_...                       an API key with logs:write
    LOGFORGE_EVENTHUB_CONNECTION=Endpoint=sb://...   a connection string with Listen (or use the two below)
    LOGFORGE_EVENTHUB_NAMESPACE=acme.servicebus.windows.net   with a managed identity / Entra app
    LOGFORGE_EVENTHUB_NAME=insights-activity-logs
    LOGFORGE_EVENTHUB_CONSUMER_GROUP=$Default        give Logforge its own group
    LOGFORGE_EVENTHUB_START=latest                   latest | earliest (with no checkpoint yet)
    LOGFORGE_EVENTHUB_CHECKPOINTS=/var/lib/logforge-eventhub/checkpoints.json
    LOGFORGE_EVENTHUB_TRANSPORT=amqp                 amqp | websocket (443, through proxies)
    LOGFORGE_EVENTHUB_FORMAT=auto                    auto | json | raw
    LOGFORGE_EVENTHUB_SERVICE=                       default: the event hub's name
    LOGFORGE_EVENTHUB_PIPELINE=                      optional ingest pipeline
    LOGFORGE_EVENTHUB_HEALTH=8516                    GET /stats

Events are mapped as the Kafka receiver maps records (kafka_receiver.to_events): a log-shaped JSON keeps
its fields, Azure Monitor's {"records": [...]} batches become one event per record, anything else is
text. Every event gets attrs.eventhub_name, eventhub_partition and eventhub_sequence.

Checkpoints are kept in a JSON file, so run one replica per consumer group (a StatefulSet with a
volume), as with the WEF collector. Several replicas sharing partitions need a shared checkpoint store
(Azure's blob one); that isn't wired in.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List

from ingest_client import IngestClient, require_key
from kafka_receiver import to_events

logger = logging.getLogger("eventhub_receiver")

MAX_BATCH = 500

try:  # the SDK's interface when it is installed (the receiver needs it; mapping and tests don't)
    from azure.eventhub.aio import CheckpointStore as _CheckpointStore
except ImportError:  # pragma: no cover
    _CheckpointStore = object


class FileCheckpointStore(_CheckpointStore):
    """azure.eventhub.aio.CheckpointStore in a JSON file, for one receiver replica: it owns every
    partition and keeps each one's last accepted offset and sequence number."""

    def __init__(self, path: str):
        self.path = Path(path)
        self._data: Dict[str, Dict[str, Any]] = {"ownership": {}, "checkpoints": {}}
        if self.path.exists():
            try:
                self._data = json.loads(self.path.read_text())
            except ValueError:
                logger.warning("checkpoint file %s unreadable: starting from the configured position", self.path)

    @staticmethod
    def _key(item: Dict[str, Any]) -> str:
        return "/".join(str(item[k]) for k in ("fully_qualified_namespace", "eventhub_name", "consumer_group",
                                                "partition_id"))

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data))
        os.replace(tmp, self.path)  # a crash mid-write leaves the previous checkpoints

    async def list_ownership(self, fully_qualified_namespace, eventhub_name, consumer_group, **kwargs):
        return [o for o in self._data["ownership"].values()
                if (o["fully_qualified_namespace"], o["eventhub_name"], o["consumer_group"])
                == (fully_qualified_namespace, eventhub_name, consumer_group)]

    async def claim_ownership(self, ownership_list: Iterable[Dict[str, Any]], **kwargs):
        claimed = []
        for o in ownership_list:
            o = dict(o, etag=str(time.time_ns()), last_modified_time=time.time())
            self._data["ownership"][self._key(o)] = o
            claimed.append(o)
        self._save()
        return claimed

    async def update_checkpoint(self, checkpoint: Dict[str, Any], **kwargs) -> None:
        self._data["checkpoints"][self._key(checkpoint)] = dict(checkpoint)
        self._save()

    async def list_checkpoints(self, fully_qualified_namespace, eventhub_name, consumer_group, **kwargs):
        return [c for c in self._data["checkpoints"].values()
                if (c["fully_qualified_namespace"], c["eventhub_name"], c["consumer_group"])
                == (fully_qualified_namespace, eventhub_name, consumer_group)]


def _body(event) -> bytes:
    try:
        return event.body_as_str(encoding="utf-8").encode("utf-8")
    except (TypeError, ValueError):  # a value or sequence body: its JSON
        try:
            return json.dumps(event.body_as_json()).encode()
        except (TypeError, ValueError):
            return b""


def events_from(eventhub: str, partition: str, events: List[Any], fmt: str = "auto",
                service: str = "") -> List[Dict[str, Any]]:
    """Event Hubs events as Logforge events (kafka_receiver.to_events), tagged with where they came from."""
    out = []
    for ev in events:
        enqueued = getattr(ev, "enqueued_time", None)
        ts_ms = int(enqueued.timestamp() * 1000) if enqueued else None
        key = getattr(ev, "partition_key", None)
        for e in to_events(eventhub, int(partition), int(ev.sequence_number), _body(ev), ts_ms, fmt,
                           service, key.encode() if isinstance(key, str) else key):
            attrs = e.setdefault("attrs", {})
            attrs["eventhub_name"] = attrs.pop("kafka_topic", eventhub)
            attrs["eventhub_partition"] = attrs.pop("kafka_partition", int(partition))
            attrs["eventhub_sequence"] = attrs.pop("kafka_offset", int(ev.sequence_number))
            if "kafka_record" in attrs:
                attrs["eventhub_record"] = attrs.pop("kafka_record")
            if "kafka_key" in attrs:
                attrs["eventhub_partition_key"] = attrs.pop("kafka_key")
            if e.get("host") == "kafka":
                e["host"] = "eventhub"
            out.append(e)
    return out


class EventHubReceiver:
    def __init__(self, consumer, ingest: IngestClient, eventhub: str, fmt: str = "auto", service: str = "",
                 start: str = "latest", max_retry_delay: float = 30.0):
        self.consumer, self.ingest, self.eventhub = consumer, ingest, eventhub
        self.fmt, self.service, self.start, self.max_retry_delay = fmt, service, start, max_retry_delay
        self.stats = {"received": 0, "sent": 0, "failed_posts": 0, "batches": 0, "partitions": {}}

    async def on_batch(self, partition_context, events: List[Any]) -> None:
        """One partition's batch: post it, retrying while the API refuses, then move the checkpoint."""
        if not events:
            return
        batch = events_from(self.eventhub, partition_context.partition_id, events, self.fmt, self.service)
        self.stats["received"] += len(batch)
        delay = 1.0
        while not await self.ingest.post(batch):
            self.stats["failed_posts"] += 1
            await asyncio.sleep(delay)
            delay = min(delay * 2, self.max_retry_delay)
        await partition_context.update_checkpoint(events[-1])
        self.stats["sent"] += len(batch)
        self.stats["batches"] += 1
        self.stats["partitions"][str(partition_context.partition_id)] = int(events[-1].sequence_number)

    async def run(self) -> None:
        async with self.consumer:
            await self.consumer.receive_batch(
                on_event_batch=self.on_batch, max_batch_size=MAX_BATCH, max_wait_time=5,
                starting_position="-1" if self.start == "earliest" else "@latest")


def consumer_from_env():
    from azure.eventhub import TransportType
    from azure.eventhub.aio import EventHubConsumerClient

    name = os.environ["LOGFORGE_EVENTHUB_NAME"]
    group = os.getenv("LOGFORGE_EVENTHUB_CONSUMER_GROUP", "$Default")
    store = FileCheckpointStore(os.getenv("LOGFORGE_EVENTHUB_CHECKPOINTS",
                                          "/var/lib/logforge-eventhub/checkpoints.json"))
    transport = (TransportType.AmqpOverWebsocket if os.getenv("LOGFORGE_EVENTHUB_TRANSPORT", "amqp") == "websocket"
                 else TransportType.Amqp)
    conn = os.getenv("LOGFORGE_EVENTHUB_CONNECTION", "")
    if conn:
        return EventHubConsumerClient.from_connection_string(
            conn, consumer_group=group, eventhub_name=name, checkpoint_store=store, transport_type=transport), name
    from azure.identity.aio import DefaultAzureCredential  # managed identity, workload identity, an Entra app

    return EventHubConsumerClient(os.environ["LOGFORGE_EVENTHUB_NAMESPACE"], name, group, DefaultAzureCredential(),
                                  checkpoint_store=store, transport_type=transport), name


async def serve_stats(receiver: EventHubReceiver, port: int):
    async def handle(reader, writer):
        await reader.readline()
        body = json.dumps(receiver.stats).encode()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                     + str(len(body)).encode() + b"\r\n\r\n" + body)
        await writer.drain()
        writer.close()
    return await asyncio.start_server(handle, "0.0.0.0", port)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ingest = IngestClient(os.getenv("LOGFORGE_API_URL", "http://localhost:8080"),
                          require_key(os.getenv("LOGFORGE_INGEST_KEY", "")),
                          pipeline=os.getenv("LOGFORGE_EVENTHUB_PIPELINE", ""))
    consumer, name = consumer_from_env()
    receiver = EventHubReceiver(consumer, ingest, name, os.getenv("LOGFORGE_EVENTHUB_FORMAT", "auto"),
                                os.getenv("LOGFORGE_EVENTHUB_SERVICE", ""), os.getenv("LOGFORGE_EVENTHUB_START", "latest"))
    await serve_stats(receiver, int(os.getenv("LOGFORGE_EVENTHUB_HEALTH", "8516")))
    logger.info("reading event hub %s", name)
    await receiver.run()


if __name__ == "__main__":
    asyncio.run(main())
