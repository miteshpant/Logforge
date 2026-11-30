-- Stored daily risk (enterprise plan 3.3, apps/api/entity_risk_history.py):
-- each entity's risk score per day, written hourly by a background job
-- (the day's last run wins), so entity pages show how risk moved. A row
-- with entity_type '*' marks a day the job ran for the tenant: on such a
-- day, an entity without a row had no alert risk.
CREATE TABLE IF NOT EXISTS entity_risk_daily_mt
(
    customer_id String,
    day Date,
    entity_type LowCardinality(String),
    value String,
    score UInt8,
    raw Float32,
    alerts UInt32,
    tactics Array(LowCardinality(String)),
    top_factor String DEFAULT '',
    source LowCardinality(String),
    computed_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(computed_at)
ORDER BY (customer_id, entity_type, value, day)
TTL day + INTERVAL 400 DAY;
