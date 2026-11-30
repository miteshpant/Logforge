-- Which attrs keys queries read, per tenant and day (enterprise plan 1.2, apps/api/field_usage.py), to
-- choose the keys to promote to their own columns from what tenants query. One row per query and key
-- read; rows of a day collapse to one per (tenant, day, key). Kept 400 days.
CREATE TABLE IF NOT EXISTS query_field_usage_mt
(
    customer_id String,
    day Date,
    key String,
    queries UInt64,
    seconds Float64
)
ENGINE = SummingMergeTree((queries, seconds))
PARTITION BY toYYYYMM(day)
ORDER BY (customer_id, day, key)
TTL day + INTERVAL 400 DAY;
