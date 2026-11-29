-- Purge on request (GDPR article 17; enterprise plan Phase 6, docs/enterprise.md#purge-on-request).
-- One row per state change; the latest per (tenant, id) wins. sealed_terms holds the
-- subject's identifiers (sealed with LOGFORGE_SECRETS_KEY) only while the purge is
-- open; term_hashes (SHA-256) is what stays afterwards.

CREATE TABLE IF NOT EXISTS privacy_purges_mt
(
    customer_id String,
    id String,
    status LowCardinality(String),
    requested_by String,
    reason String,
    term_hashes Array(String),
    sealed_terms String,
    approved_by String,
    details String,
    error String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = MergeTree
ORDER BY (customer_id, id, updated_at);
