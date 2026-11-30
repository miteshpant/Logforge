-- Log patterns kept per service (enterprise plan 3.3, apps/api/pattern_index.py):
-- a background job clusters each completed hour of a tenant's logs into
-- templates per service and level, so `| patterns` over days or months reads
-- these rows instead of re-reading every line.
CREATE TABLE IF NOT EXISTS log_patterns_hourly_mt
(
    customer_id String,
    hour DateTime('UTC'),
    service LowCardinality(String),
    level LowCardinality(String),
    template String,
    count UInt64,
    first_seen DateTime64(3, 'UTC'),
    last_seen DateTime64(3, 'UTC'),
    example String DEFAULT '',
    computed_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(computed_at)
PARTITION BY toYYYYMM(hour)
ORDER BY (customer_id, hour, service, level, template)
TTL toDate(hour) + INTERVAL 400 DAY;

-- The hours the job indexed: how many lines the hour had and how many it
-- clustered (an hour above the job's cap is sampled; counts are scaled up).
CREATE TABLE IF NOT EXISTS log_pattern_runs_mt
(
    customer_id String,
    hour DateTime('UTC'),
    lines UInt64,
    clustered UInt64,
    templates UInt32,
    computed_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(computed_at)
ORDER BY (customer_id, hour)
TTL toDate(hour) + INTERVAL 400 DAY;
