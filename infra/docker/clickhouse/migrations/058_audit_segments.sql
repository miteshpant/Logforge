-- Immutable audit log (enterprise plan Phase 6, docs/enterprise.md#immutable-audit-log):
-- the index of sealed, hash-chained audit segments kept in an Object Lock bucket.
CREATE TABLE IF NOT EXISTS audit_segments_mt
(
    customer_id String,
    seq UInt64,
    object_key String,
    version_id String,
    first_ts DateTime64(3),
    last_ts DateTime64(3),
    last_id String,
    rows UInt64,
    sha256 String,
    prev_sha256 String,
    retain_until DateTime64(3, 'UTC'),
    created_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(created_at)
ORDER BY (customer_id, seq);
