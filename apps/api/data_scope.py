"""
Data scopes (Phase 14): which services' logs a request may read.

A user whose custom roles carry a data scope reads only those services'
logs. The middleware puts the scope in a context variable for the request;
every ClickHouse query the request makes (search, LogforgeQL, dashboards,
the field catalogue, entities, the AI tools...) then carries
`additional_table_filters` for logs_raw_mt, so ClickHouse itself adds the
filter to every read of the table, in subqueries and joins too. Work outside
a request (ingest workers, schedulers) has no scope.

Services are exact names, or prefixes ending in `*` (`payments-*`).
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Dict, Iterable, Iterator, Optional, Tuple

TABLE = "logs_raw_mt"
_SCOPE: contextvars.ContextVar[Optional["DataScope"]] = contextvars.ContextVar("logforge_data_scope", default=None)


@dataclass(frozen=True)
class DataScope:
    services: Tuple[str, ...]


def _quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def filter_sql(services: Iterable[str], column: str = "service") -> str:
    exact = [s for s in services if not s.endswith("*")]
    prefixes = [s[:-1] for s in services if s.endswith("*")]
    parts = []
    if exact:
        parts.append(f"{column} IN ({', '.join(_quote(s) for s in exact)})")
    for p in prefixes:
        pattern = p.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        parts.append(f"{column} LIKE {_quote(pattern)}")
    return " OR ".join(parts) or "0"


# Every table holding a service's data, and where the service is. Plain views
# (recent_errors, service_health_summary) read these tables, so they're covered. Alert
# instances name no service (a rule can summarise several), so a scoped user
# sees none; security events record it in the matched log.
SCOPED_TABLES: Dict[str, Optional[str]] = {
    TABLE: "service",
    "logs_normalized_mt": "service",
    "logs_hourly_stats": "service",
    "traces_mt": "service_name",
    "metrics_mt": "service_name",
    "service_topology_mt": "service_name",
    "security_events_mt": "JSONExtractString(raw_log_data, 'normalized_log', 'service')",
    # Older tables some services still read (observability_engine reads traces).
    "logs_raw": "service",
    "logs_normalized": "service",
    "logs_view": "service",
    "traces": "service_name",
    "metrics": "service_name",
    "alert_instances_mt": None,
    # Per-service summaries: the field catalogue (047) and metric anomalies (013).
    "field_index_mt": "service",
    "multi_metric_anomalies_mt": "service",
    "seasonal_baselines_mt": "service",
    "anomaly_detection_configs_mt": "service",
    # Log patterns kept per service (050).
    "log_patterns_hourly_mt": "service",
    # Entity activity per hour, for behaviour baselines (051).
    "entity_activity_hourly_mt": "service",
}

# Tables with a service column that aren't read as such (tests/test_data_scope_tables.py).
UNSCOPED_TABLES: Dict[str, str] = {
    "logs_raw_mt_new": "renamed to logs_raw_mt by migration 011",
    "logs_normalized_mt_new": "renamed to logs_normalized_mt by migration 011",
}


def table_filters(scope: DataScope) -> Dict[str, str]:
    return {table: (filter_sql(scope.services, column) if column else "0")
            for table, column in SCOPED_TABLES.items()}


def settings_for(scope: Optional[DataScope]) -> Dict[str, str]:
    if scope is None:
        return {}
    pairs = ", ".join(f"{_quote(table)}: {_quote(sql)}" for table, sql in table_filters(scope).items())
    return {"additional_table_filters": "{" + pairs + "}"}


def current() -> Optional[DataScope]:
    return _SCOPE.get()


def set_scope(scope: Optional[DataScope]) -> contextvars.Token:
    return _SCOPE.set(scope)


@contextmanager
def scoped(scope: Optional[DataScope]) -> Iterator[None]:
    token = _SCOPE.set(scope)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def install(client_class=None) -> None:
    """Make every query of a ClickHouse client carry the current scope's filter (idempotent)."""
    if client_class is None:
        from clickhouse_connect.driver.httpclient import HttpClient as client_class
    original = client_class._validate_settings
    if getattr(original, "_logforge_scoped", False):
        return

    def _validate_settings(self, settings):
        extra = settings_for(_SCOPE.get())
        if extra:
            settings = {**(settings or {}), **extra}
        return original(self, settings)

    _validate_settings._logforge_scoped = True
    client_class._validate_settings = _validate_settings
