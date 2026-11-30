-- Collector fleet (enterprise plan 2.1, apps/api/fleet): enrollment tokens,
-- enrolled collectors (each with its own key, stored as a hash), their
-- heartbeats (health, version, applied config), and the configuration each
-- group of collectors is given.
CREATE TABLE IF NOT EXISTS fleet_enrollment_tokens_mt
(
    customer_id String,
    id String,
    name String,
    token_hash String,
    group_name String DEFAULT 'default',
    expires_at DateTime64(3, 'UTC'),
    revoked UInt8 DEFAULT 0,
    created_by String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (customer_id, id);

CREATE TABLE IF NOT EXISTS fleet_collectors_mt
(
    customer_id String,
    id String,
    hostname String,
    os String DEFAULT '',
    arch String DEFAULT '',
    agent LowCardinality(String) DEFAULT 'vector',
    group_name String DEFAULT 'default',
    labels String DEFAULT '{}',
    key_hash String,
    enrolled_with String DEFAULT '',
    revoked UInt8 DEFAULT 0,
    enrolled_at DateTime64(3, 'UTC') DEFAULT now64(),
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (customer_id, id);

CREATE TABLE IF NOT EXISTS fleet_heartbeats_mt
(
    customer_id String,
    id String,
    agent_version String DEFAULT '',
    supervisor_version String DEFAULT '',
    config_hash String DEFAULT '',
    status LowCardinality(String) DEFAULT 'running',
    error String DEFAULT '',
    restarts UInt32 DEFAULT 0,
    events_sent UInt64 DEFAULT 0,
    remote_ip String DEFAULT '',
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (customer_id, id)
TTL toDateTime(updated_at) + INTERVAL 90 DAY;

CREATE TABLE IF NOT EXISTS fleet_configs_mt
(
    customer_id String,
    group_name String,
    agent LowCardinality(String) DEFAULT 'vector',
    config String,
    config_hash String,
    revision UInt32 DEFAULT 1,
    deleted UInt8 DEFAULT 0,
    updated_by String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (customer_id, group_name);
