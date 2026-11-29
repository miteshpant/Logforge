-- Customer-managed keys (enterprise plan Phase 6, docs/enterprise.md#customer-managed-keys):
-- per tenant, its KMS (provider and settings), the KMS credentials sealed under the
-- platform key, and the tenant's data key wrapped by its KMS key. The latest row wins.
CREATE TABLE IF NOT EXISTS tenant_keys_mt
(
    customer_id String,
    provider LowCardinality(String),
    config String,
    sealed_secrets String,
    wrapped_dek String,
    status LowCardinality(String),
    updated_by String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY customer_id;
