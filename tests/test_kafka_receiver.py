"""Kafka receiver (enterprise plan 2.1): record mapping, and against a real
broker (the compose stack's Redpanda, LOGFORGE_TEST_KAFKA, default
localhost:19092) that offsets are committed only once the API accepted the
batch, so records the API never took are delivered again."""

import asyncio
import json
import os
import sys
import uuid

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

import kafka_receiver as kr  # noqa: E402
from ingest_client import IngestClient  # noqa: E402

BROKERS = os.getenv("LOGFORGE_TEST_KAFKA", "localhost:19092")


def test_json_logs_keep_their_fields_and_anything_else_is_text():
    value = json.dumps({"timestamp": "2026-11-28T11:00:00Z", "severity": "WARNING", "message": "disk 91% full",
                        "host": "db-1", "user_id": 42, "disk": "/var", "attrs": {"team": "data"}}).encode()
    e = kr.to_event("app-logs", 3, 1207, value, 1764327600000, key=b"db-1")
    assert (e["ts"], e["level"], e["msg"], e["host"], e["service"]) == (
        "2026-11-28T11:00:00Z", "warn", "disk 91% full", "db-1", "app-logs")
    assert e["user_id"] == "42"
    assert e["attrs"] == {"disk": "/var", "team": "data", "kafka_topic": "app-logs", "kafka_partition": 3,
                          "kafka_offset": 1207, "kafka_key": "db-1"}
    raw = kr.to_event("fw", 0, 5, b'{"action": "deny"}', 1764327600000, service="paloalto")
    assert raw["msg"] == '{"action": "deny"}' and raw["service"] == "paloalto"  # not log-shaped: kept as text
    assert raw["ts"] == "2025-11-28T11:00:00+00:00"  # the record timestamp, when the value has none
    text = kr.to_event("t", 0, 0, b"plain line", None, fmt="raw")
    assert text["msg"] == "plain line" and text["level"] == "info" and "ts" not in text
    forced = kr.to_event("t", 0, 0, b'{"msg": "x"}', None, fmt="raw")
    assert forced["msg"] == '{"msg": "x"}'
    assert kr.to_event("t", 0, 0, None, None)["msg"] == "(empty)"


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


def client(api):
    return IngestClient("http://api", "lf_test", http=httpx.AsyncClient(transport=httpx.MockTransport(api.handler)))


async def produce(topic, values):
    from aiokafka import AIOKafkaProducer

    producer = AIOKafkaProducer(bootstrap_servers=BROKERS)
    await producer.start()
    try:
        for v in values:
            await producer.send_and_wait(topic, v)
    finally:
        await producer.stop()


def consumer(topic, group):
    from aiokafka import AIOKafkaConsumer

    return AIOKafkaConsumer(topic, bootstrap_servers=BROKERS, group_id=group, enable_auto_commit=False,
                            auto_offset_reset="earliest")


async def drain(receiver, want, seconds=20):
    got = 0
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while got < want and loop.time() < end:
        got += await receiver.step(timeout_ms=500)
    return got


@pytest.fixture(scope="module")
def broker():
    async def ping():
        from aiokafka import AIOKafkaProducer

        p = AIOKafkaProducer(bootstrap_servers=BROKERS, request_timeout_ms=3000)
        await asyncio.wait_for(p.start(), 5)
        await p.stop()

    try:
        asyncio.run(ping())
    except Exception:
        pytest.skip("no Kafka broker reachable")


def test_commits_only_after_the_api_accepts(broker, monkeypatch):
    monkeypatch.setattr(kr.asyncio, "sleep", _fast_sleep)
    topic, group = f"lf-test-{uuid.uuid4().hex[:8]}", f"g-{uuid.uuid4().hex[:8]}"

    async def go():
        await produce(topic, [json.dumps({"msg": f"event {i}", "level": "info"}).encode() for i in range(30)])
        api = FakeApi(refuse=2)  # the API is down for the first two posts
        c = consumer(topic, group)
        await c.start()
        try:
            receiver = kr.KafkaReceiver(c, client(api))
            assert await drain(receiver, 30) == 30
            assert receiver.stats["failed_posts"] == 2
        finally:
            await c.stop()
        msgs = [e["msg"] for b in api.batches for e in b]
        assert sorted(msgs, key=lambda m: int(m.split()[1])) == [f"event {i}" for i in range(30)]
        # A new consumer in the group starts after what was committed: nothing again.
        c2 = consumer(topic, group)
        await c2.start()
        try:
            again = FakeApi()
            assert await drain(kr.KafkaReceiver(c2, client(again)), 1, seconds=4) == 0
        finally:
            await c2.stop()

    asyncio.run(go())


def test_records_the_api_never_took_are_delivered_again(broker, monkeypatch):
    topic, group = f"lf-test-{uuid.uuid4().hex[:8]}", f"g-{uuid.uuid4().hex[:8]}"

    async def go():
        await produce(topic, [f"line {i}".encode() for i in range(5)])
        c = consumer(topic, group)
        await c.start()
        down = FakeApi(refuse=10 ** 6)
        receiver = kr.KafkaReceiver(c, client(down))
        task = asyncio.create_task(receiver.step(timeout_ms=3000))
        for _ in range(100):  # until it has polled and is retrying the post
            await asyncio.sleep(0.05)
            if receiver.stats["received"]:
                break
        task.cancel()  # the receiver "crashes" while the API is down
        await asyncio.gather(task, return_exceptions=True)
        await c.stop()
        assert receiver.stats["received"] == 5 and down.batches == []
        up = FakeApi()
        c2 = consumer(topic, group)
        await c2.start()
        try:
            assert await drain(kr.KafkaReceiver(c2, client(up)), 5) == 5
        finally:
            await c2.stop()
        assert sorted(e["msg"] for b in up.batches for e in b) == [f"line {i}" for i in range(5)]

    asyncio.run(go())


_real_sleep = asyncio.sleep


async def _fast_sleep(seconds, *a, **k):
    await _real_sleep(0.01)


def test_azure_monitor_batches_become_one_event_per_record():
    """Azure Monitor exports to an Event Hub carry {"records": [...]}; each record is an event (msg its JSON,
    ts its time). Anything else is one event per message, as before."""
    from kafka_receiver import to_events

    batch = json.dumps({"records": [{"time": "2026-11-19T09:00:00Z", "operationName": "A"},
                                    {"time": "2026-11-19T09:00:01Z", "operationName": "B"}]}).encode()
    events = to_events("insights-activity-logs", 2, 41, batch, 1763542800000, service="azure_activity")
    assert [json.loads(e["msg"])["operationName"] for e in events] == ["A", "B"]
    assert [e["ts"] for e in events] == ["2026-11-19T09:00:00Z", "2026-11-19T09:00:01Z"]
    assert {e["service"] for e in events} == {"azure_activity"}
    assert [e["attrs"]["kafka_record"] for e in events] == [0, 1] and events[0]["attrs"]["kafka_offset"] == 41
    # A message with other keys, an empty batch, raw format or plain text: one event, unchanged.
    for value, fmt in [(json.dumps({"records": [], "x": 1}).encode(), "auto"), (json.dumps({"records": []}).encode(), "auto"),
                       (batch, "raw"), (b"plain text", "auto")]:
        assert len(to_events("t", 0, 0, value, None, fmt)) == 1
