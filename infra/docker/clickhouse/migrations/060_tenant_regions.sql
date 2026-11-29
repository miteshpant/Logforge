-- Data residency (enterprise plan Phase 6, docs/enterprise.md#data-residency):
-- the region each tenant is pinned to. The latest row wins.
CREATE TABLE IF NOT EXISTS tenant_regions_mt
(
    customer_id String,
    region LowCardinality(String),
    updated_by String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY customer_id;
