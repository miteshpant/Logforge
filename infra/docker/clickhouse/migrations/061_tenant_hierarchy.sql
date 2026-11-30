-- MSSP tenant hierarchy (enterprise plan Phase 7, docs/msp.md): provider -> customer ->
-- business unit. delegated_roles is the child's consent: the tenant roles its parent's
-- staff may use in it. The latest row per tenant wins.
CREATE TABLE IF NOT EXISTS tenant_hierarchy_mt
(
    customer_id String,
    level LowCardinality(String),
    parent_id String,
    delegated_roles Array(LowCardinality(String)),
    name String,
    deleted UInt8 DEFAULT 0,
    updated_by String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY customer_id;
