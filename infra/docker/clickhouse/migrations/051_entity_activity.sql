-- Entity activity per hour (enterprise plan 3.3, apps/api/entity_activity.py):
-- what behaviour baselines need (events per hour, service and country, and
-- the other entities seen with each), aggregated once per hour by a
-- background job, so baselines read summaries instead of 30 days of logs.
CREATE TABLE IF NOT EXISTS entity_activity_hourly_mt
(
    customer_id String,
    hour DateTime('UTC'),
    entity_type LowCardinality(String),
    value String,
    service LowCardinality(String),
    country LowCardinality(String),
    events SimpleAggregateFunction(sum, UInt64),
    others AggregateFunction(uniq, String)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(hour)
ORDER BY (customer_id, entity_type, value, hour, service, country)
TTL toDate(hour) + INTERVAL 60 DAY;

-- The hours aggregated (all tenants at once).
CREATE TABLE IF NOT EXISTS entity_activity_runs_mt
(
    hour DateTime('UTC'),
    events UInt64,
    computed_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(computed_at)
ORDER BY hour
TTL toDate(hour) + INTERVAL 60 DAY;
