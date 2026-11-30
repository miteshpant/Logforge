-- Pull connectors (enterprise plan 2.1, apps/api/connectors): sources Logforge
-- polls (SaaS and cloud APIs that can't push). Configuration with sealed
-- secrets, like response integrations; and each connector's checkpoint and
-- health, written after every run.
CREATE TABLE IF NOT EXISTS pull_connectors_mt
(
    customer_id String,
    id String,
    name String,
    kind LowCardinality(String),
    config String,
    secrets String,
    interval_seconds UInt32 DEFAULT 300,
    enabled UInt8 DEFAULT 1,
    deleted UInt8 DEFAULT 0,
    updated_by String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (customer_id, id);

CREATE TABLE IF NOT EXISTS pull_connector_state_mt
(
    customer_id String,
    id String,
    checkpoint String,
    next_run_at DateTime64(3, 'UTC'),
    last_run_at Nullable(DateTime64(3, 'UTC')),
    last_success_at Nullable(DateTime64(3, 'UTC')),
    last_error String DEFAULT '',
    consecutive_failures UInt32 DEFAULT 0,
    events_last_run UInt64 DEFAULT 0,
    events_total UInt64 DEFAULT 0,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (customer_id, id)
TTL toDateTime(updated_at) + INTERVAL 400 DAY;
