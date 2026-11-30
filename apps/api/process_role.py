"""
What this process does (enterprise plan, phase 1.1): LOGFORGE_ROLE.

* all     (default) everything in one process, as a single-node install has
          always run.
* api     the HTTP API and ingest gateway: authenticates, meters and queues
          ingest to Redpanda, answers queries, runs the schedulers, and keeps
          the light consumers (live UI streams, tenant and system events).
* worker  the processing tier: consumes the ingest, alert and usage topics
          (normalize, pipelines, detection, writes to ClickHouse). Scale it
          with replicas; Kafka spreads the topics' partitions across them
          (log-events has 10). It still serves /health for probes.

Splitting them stops ingest processing from competing with the API for CPU:
under sustained load the single process was CPU-bound while ClickHouse idled.
"""

from __future__ import annotations

import os

ROLES = ("all", "api", "worker")
_WORKER_SUBSCRIBERS = {"log_subscriber", "alert_subscriber", "usage_subscriber"}
_API_SUBSCRIBERS = {"tenant_subscriber", "ui_subscriber", "system_subscriber"}


def role() -> str:
    value = os.getenv("LOGFORGE_ROLE", "all").strip().lower()
    if value not in ROLES:
        raise ValueError(f"LOGFORGE_ROLE must be one of {', '.join(ROLES)}, not {value!r}")
    return value


def runs_subscriber(name: str) -> bool:
    r = role()
    if r == "all":
        return True
    return name in (_WORKER_SUBSCRIBERS if r == "worker" else _API_SUBSCRIBERS)


def runs_schedulers() -> bool:
    """Saved searches, reports, playbooks, ticket sync, feeds, retention, quota
    resets, license checks: the API's job (they take per-tick leases anyway)."""
    return role() != "worker"
