"""A tenant's events go to one partition in every process (enterprise plan 1.1).

The publisher used Python's hash(), salted per process, so each API replica
and worker sent the same tenant somewhere else, and a restart moved it.
Kafka's key partitioner (murmur2) is the same everywhere.
"""

import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

TENANT = "d1aad1f4-7def-4dbd-8d89-56b19d01ec98"

PICK = (
    "from aiokafka.partitioner import DefaultPartitioner as P;"
    f"print(P()(b'{TENANT}', list(range(10)), list(range(10))))"
)


def test_the_publisher_leaves_the_partition_to_the_key():
    from events.publisher_manager import KafkaEventPublisher

    assert KafkaEventPublisher._get_partition_for_event(object.__new__(KafkaEventPublisher), None, "log-events") is None


def test_the_key_picks_the_same_partition_in_every_process():
    seen = set()
    for seed in ("1", "2", "3"):
        out = subprocess.run([sys.executable, "-c", PICK], env={**os.environ, "PYTHONHASHSEED": seed},
                             capture_output=True, text=True, check=True)
        seen.add(out.stdout.strip())
    assert len(seen) == 1



def test_every_stage_is_keyed_by_tenant():
    """Correlation state for a tenant lives in one worker's memory, so all its
    batches go to one partition. (Spreading storage batches over partitions
    was measured slower on one host: the worker holding the tenant's
    detection partition also got storage partitions; docs/benchmarks.)"""
    from events.base import BaseEvent

    e = object.__new__(BaseEvent)
    e.customer_id = TENANT
    for kind in ("logs.batch.ingested", "logs.normalized", "alert.triggered"):
        e.event_type = kind
        assert e.get_partition_key() == TENANT
