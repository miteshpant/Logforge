"""An ingest worker whose consumer stops progressing fails its liveness probe
(/health/consumers), so Kubernetes restarts it (enterprise plan 1.3)."""

import asyncio
import os
import sys
from collections import namedtuple

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

from events.subscribers import KafkaEventSubscriber, SubscriberConfig  # noqa: E402

TP = namedtuple("TP", "topic partition")


class FakeConsumer:
    def __init__(self, positions, highwaters):
        self.positions, self.highwaters = positions, highwaters

    def assignment(self):
        return set(self.positions)

    async def position(self, tp):
        return self.positions[tp]

    def highwater(self, tp):
        return self.highwaters[tp]


def subscriber(consumer):
    s = KafkaEventSubscriber(SubscriberConfig(name="log_subscriber", consumer_group="g"))
    s.consumer, s.is_started = consumer, True
    return s


def check(s, now):
    return asyncio.run(s.stalled(after_s=300, now=now))


def test_a_partition_with_waiting_messages_and_no_progress_is_stalled():
    tp = TP("log-events", 0)
    c = FakeConsumer({tp: 5214}, {tp: 5229})
    s = subscriber(c)
    assert check(s, 0) == [] and check(s, 299) == []
    assert check(s, 301) == ["log-events[0] at 5214 of 5229 for 301 s"]
    c.positions[tp] = 5220  # it moved: the clock restarts
    assert check(s, 400) == [] and check(s, 650) == []


def test_an_idle_partition_is_not_stalled():
    tp = TP("log-events", 1)
    s = subscriber(FakeConsumer({tp: 100}, {tp: 100}))
    assert check(s, 0) == [] and check(s, 10_000) == []


def test_a_finished_consume_loop_is_reported():
    s = subscriber(FakeConsumer({}, {}))

    async def done():
        return None

    async def run():
        s._consumer_task = asyncio.ensure_future(done())
        await s._consumer_task
        return await s.stalled(after_s=300, now=0)

    assert asyncio.run(run()) == ["log_subscriber: consume loop ended"]


def test_the_endpoint_answers_503_with_what_is_stuck(monkeypatch):
    import dependencies
    from routers import health

    tp = TP("log-events", 0)
    s = subscriber(FakeConsumer({tp: 1}, {tp: 9}))

    async def stuck(after_s=None, now=None):
        return ["log-events[0] at 1 of 9 for 400 s"]

    s.stalled = stuck
    monkeypatch.setattr(dependencies, "event_subscriber_manager", type("M", (), {"subscribers": {"log": s}})())
    with pytest.raises(HTTPException) as e:
        asyncio.run(health.consumers_check())
    assert e.value.status_code == 503 and e.value.detail["stalled"]
    monkeypatch.setattr(dependencies, "event_subscriber_manager", None)
    assert asyncio.run(health.consumers_check())["status"] == "progressing"


def test_kubelet_can_reach_it_without_credentials():
    from fastapi import FastAPI

    from authn_authz_middleware import UnifiedAuthMiddleware

    assert UnifiedAuthMiddleware(app=FastAPI())._is_public_endpoint("/health/consumers")
