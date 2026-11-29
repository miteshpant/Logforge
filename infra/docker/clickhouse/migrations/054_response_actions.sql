-- Response actions (enterprise plan Phase 4, apps/api/integrations/response.py, docs/response.md).
-- Every containment request (from a playbook or the API) and its outcome; the
-- latest row per id is the action's state. Settings: the per-tenant kill
-- switch, protected targets and rate limits. Rows are never replaced: each
-- state change is its own row, so the table is the action's history.

CREATE TABLE IF NOT EXISTS response_actions_mt
(
    tenant_id String,
    id String,
    provider LowCardinality(String),
    integration String,
    operation LowCardinality(String),
    target_type LowCardinality(String),
    target String,
    reason String,
    params String,
    status LowCardinality(String),
    reversible UInt8,
    undo_of String,
    undo_state String,
    requested_by String,
    approved_by String,
    run_id String,
    output String,
    error String,
    dry_run UInt8,
    created_at DateTime64(3),
    updated_at DateTime64(3)
)
ENGINE = MergeTree  -- every state change kept: the audit trail
ORDER BY (tenant_id, id, updated_at)
TTL toDateTime(created_at) + INTERVAL 7 YEAR;

CREATE TABLE IF NOT EXISTS response_settings_mt
(
    tenant_id String,
    enabled UInt8,
    protected String,
    rate_limits String,
    updated_by String,
    updated_at DateTime64(3)
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY tenant_id;
