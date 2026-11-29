-- Session policies and just-in-time elevated access (enterprise plan Phase 6,
-- docs/enterprise.md#session-policies, #just-in-time-admin-access).

-- One policy per tenant (JSON, apps/api/access/policy.py); the latest wins.
CREATE TABLE IF NOT EXISTS access_policies_mt
(
    customer_id String,
    policy String,
    updated_by String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY customer_id;

-- Elevation requests. One row per state change, never updated in place: the
-- history of who asked, who approved and when it ended is the audit trail.
CREATE TABLE IF NOT EXISTS access_elevations_mt
(
    customer_id String,
    id String,
    user_id String,
    user_email String,
    role LowCardinality(String),
    reason String,
    minutes UInt32,
    status LowCardinality(String),  -- pending | active | denied | revoked | expired
    requested_at DateTime64(3, 'UTC'),
    decided_by String DEFAULT '',
    decided_at Nullable(DateTime64(3, 'UTC')),
    expires_at Nullable(DateTime64(3, 'UTC')),
    note String DEFAULT '',
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = MergeTree
ORDER BY (customer_id, id, updated_at);

-- A refreshed session keeps its original sign-in time and method, so a policy's
-- maximum session length can't be outrun by refreshing.
ALTER TABLE user_sessions_mt ADD COLUMN IF NOT EXISTS auth_time Nullable(DateTime64(3));
ALTER TABLE user_sessions_mt ADD COLUMN IF NOT EXISTS amr String DEFAULT '';
