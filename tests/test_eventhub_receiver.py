"""
Event Hubs over AMQP (apps/api/eventhub_receiver.py): event mapping (Azure Monitor record batches
split, the event hub's name, partition and sequence on every event), a partition's checkpoint moving
only after the API accepted its batch, and the file checkpoint store surviving a restart. The SDK's
consumer is replaced by the batches it would hand the receiver: there is no Event Hubs namespace or
emulator in CI, so the AMQP transport itself is Azure's SDK, untested here.
"""

import asyncio
import json
import os
import sys
from datetime import datetime, timezone

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import eventhub_receiver as er  # noqa: E402
from ingest_client import IngestClient  # noqa: E402


class Event:
    def __init__(self, body, seq, key=None):
        self._body, self.sequence_number, self.partition_key = body, seq, key
        self.offset = str(seq * 100)
        self.enqueued_time = datetime(2026, 11, 29, 12, 0, seq % 60, tzinfo=timezone.utc)

    def body_as_str(self, encoding="utf-8"):
        return self._body if isinstance(self._body, str) else self._body.decode(encoding)


class Partition:
    def __init__(self, pid):
        self.partition_id, self.checkpoints = pid, []

    async def update_checkpoint(self, event):
        self.checkpoints.append(event.sequence_number)


class FakeApi:
    def __init__(self, refuse=0):
        self.batches, self.refuse = [], refuse

    def handler(self, request):
        assert request.headers["Authorization"] == "Bearer lf_test"
        if self.refuse:
            self.refuse -= 1
            return httpx.Response(503, json={"detail": "busy"})
        self.batches.append(json.loads(request.content)["logs"])
        return httpx.Response(202, json={"accepted": True})


def ingest(api):
    return IngestClient("http://api", "lf_test", http=httpx.AsyncClient(transport=httpx.MockTransport(api.handler)))


def test_events_are_mapped_and_azure_monitor_batches_split():
    activity = json.dumps({"records": [
        {"time": "2026-11-29T11:59:00Z", "operationName": "MICROSOFT.AUTHORIZATION/ROLEASSIGNMENTS/WRITE"},
        {"time": "2026-11-29T11:59:01Z", "operationName": "MICROSOFT.COMPUTE/VIRTUALMACHINES/DELETE"}]})
    out = er.events_from("insights-activity-logs", "3", [
        Event(activity, 41),
        Event('{"message": "login failed", "level": "WARNING", "user_id": "dana"}', 42, key="tenant-a"),
        Event("plain text line", 43)])
    assert len(out) == 4
    assert [e["ts"] for e in out[:2]] == ["2026-11-29T11:59:00Z", "2026-11-29T11:59:01Z"]
    assert out[0]["attrs"] == {"eventhub_name": "insights-activity-logs", "eventhub_partition": 3,
                               "eventhub_sequence": 41, "eventhub_record": 0}
    assert out[0]["service"] == "insights-activity-logs" and out[0]["host"] == "eventhub"
    assert (out[2]["msg"], out[2]["level"], out[2]["user_id"]) == ("login failed", "warn", "dana")
    assert out[2]["attrs"]["eventhub_partition_key"] == "tenant-a" and "kafka_key" not in out[2]["attrs"]
    assert out[3]["msg"] == "plain text line" and out[3]["ts"].startswith("2026-11-29T12:00:43")
    assert not any(k.startswith("kafka_") for e in out for k in e["attrs"])


def test_the_checkpoint_moves_only_after_the_api_took_the_batch():
    api = FakeApi(refuse=2)
    receiver = er.EventHubReceiver(None, ingest(api), "app-logs", max_retry_delay=0.01)
    p0, p1 = Partition("0"), Partition("1")

    async def go():
        sleeps = []
        real_sleep = asyncio.sleep

        async def fast(delay):
            sleeps.append(delay)
            await real_sleep(0)
        er.asyncio.sleep = fast
        try:
            await receiver.on_batch(p0, [Event('{"msg": "a"}', 7), Event('{"msg": "b"}', 8)])
            await receiver.on_batch(p1, [Event('{"msg": "c"}', 3)])
            await receiver.on_batch(p1, [])
        finally:
            er.asyncio.sleep = real_sleep
        return sleeps

    sleeps = asyncio.run(go())
    assert len(sleeps) == 2  # two refusals, retried with back-off, nothing skipped
    assert p0.checkpoints == [8] and p1.checkpoints == [3]
    assert [[e["msg"] for e in b] for b in api.batches] == [["a", "b"], ["c"]]
    assert receiver.stats["failed_posts"] == 2 and receiver.stats["sent"] == 3
    assert receiver.stats["partitions"] == {"0": 8, "1": 3}


def test_the_file_checkpoint_store_survives_a_restart(tmp_path):
    path = tmp_path / "cp" / "checkpoints.json"
    where = {"fully_qualified_namespace": "acme.servicebus.windows.net", "eventhub_name": "logs",
             "consumer_group": "logforge"}

    async def go():
        store = er.FileCheckpointStore(str(path))
        claimed = await store.claim_ownership([dict(where, partition_id="0", owner_id="r1")])
        assert claimed[0]["etag"] and await store.list_ownership(**where) == claimed
        await store.update_checkpoint(dict(where, partition_id="0", offset="700", sequence_number=7))
        await store.update_checkpoint(dict(where, partition_id="0", offset="800", sequence_number=8))
        await store.update_checkpoint(dict(where, partition_id="1", offset="100", sequence_number=1))
        again = er.FileCheckpointStore(str(path))  # a restarted receiver
        cps = {c["partition_id"]: c["sequence_number"] for c in await again.list_checkpoints(**where)}
        assert cps == {"0": 8, "1": 1}
        assert await again.list_checkpoints("other.servicebus.windows.net", "logs", "logforge") == []

    asyncio.run(go())
    path.write_text("not json")
    assert er.FileCheckpointStore(str(path))._data == {"ownership": {}, "checkpoints": {}}  # starts over, says so


def test_the_store_is_the_sdks_checkpoint_store():
    from azure.eventhub.aio import CheckpointStore

    assert issubclass(er.FileCheckpointStore, CheckpointStore)
