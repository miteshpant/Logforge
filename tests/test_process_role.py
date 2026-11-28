"""LOGFORGE_ROLE splits the API from ingest processing (enterprise plan 1.1)."""

import asyncio

import pytest

import process_role


@pytest.mark.parametrize("role,expected", [
    ("all", {"usage_subscriber", "alert_subscriber", "log_subscriber", "tenant_subscriber", "ui_subscriber",
             "system_subscriber"}),
    ("api", {"tenant_subscriber", "ui_subscriber", "system_subscriber"}),
    ("worker", {"usage_subscriber", "alert_subscriber", "log_subscriber"}),
])
def test_each_role_starts_its_consumers(monkeypatch, role, expected):
    from events import subscribers

    monkeypatch.setenv("LOGFORGE_ROLE", role)
    monkeypatch.setattr(subscribers, "kafka_available", True)
    started = []

    class Fake(subscribers.EventSubscriber):
        def __init__(self, config):
            self.config = config

        async def start(self):
            started.append(self.config.name)

        async def stop(self):
            pass

        async def handle_event(self, event):
            return True

        async def handle_batch(self, events):
            return {}

        def get_subscribed_events(self):
            return []

        def register_handler(self, handler):
            pass

    monkeypatch.setattr(subscribers, "KafkaEventSubscriber", Fake)
    manager = subscribers.EventSubscriberManager()

    async def no_handlers():  # the handlers connect to ClickHouse; not what's tested
        pass

    manager._register_default_handlers = no_handlers
    asyncio.run(manager.start())
    assert set(manager.subscribers) == expected
    assert set(started) <= expected


def test_schedulers_run_outside_workers(monkeypatch):
    for role, runs in (("all", True), ("api", True), ("worker", False)):
        monkeypatch.setenv("LOGFORGE_ROLE", role)
        assert process_role.runs_schedulers() is runs


def test_the_default_is_all_and_typos_are_refused(monkeypatch):
    monkeypatch.delenv("LOGFORGE_ROLE", raising=False)
    assert process_role.role() == "all"
    monkeypatch.setenv("LOGFORGE_ROLE", "Worker ")
    assert process_role.role() == "worker"
    monkeypatch.setenv("LOGFORGE_ROLE", "workers")
    with pytest.raises(ValueError, match="LOGFORGE_ROLE"):
        process_role.role()


def test_consumer_group_timeouts_are_generous_and_configurable(monkeypatch):
    from events.subscribers import SubscriberConfig, group_timeouts

    t = group_timeouts()
    assert t["session_timeout_ms"] >= 30000 and t["heartbeat_interval_ms"] * 3 <= t["session_timeout_ms"]
    monkeypatch.setenv("LOGFORGE_KAFKA_SESSION_TIMEOUT_MS", "20000")
    assert group_timeouts()["session_timeout_ms"] == 20000
    # SubscriberConfig is still a dataclass (keyword construction works)
    assert SubscriberConfig(name="x", consumer_group="g").max_batch_size == 100
