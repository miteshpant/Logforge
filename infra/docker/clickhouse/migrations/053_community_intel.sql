-- Opt-in community intel (enterprise plan 3.4, docs/threat-intel.md#community-intel).
-- Members share the indicators they added themselves; an indicator is
-- published to members once enough different tenants shared it. The
-- contributor is a keyed hash of the tenant, never the tenant id.

CREATE TABLE IF NOT EXISTS community_intel_members_mt
(
    tenant_id String,
    opted_in UInt8,
    changed_by String,
    updated_at DateTime64(3)
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY tenant_id;

CREATE TABLE IF NOT EXISTS community_intel_contrib_mt
(
    indicator_type LowCardinality(String),
    value String,
    contributor FixedString(64),
    threat_type LowCardinality(String),
    contributed_at DateTime64(3),
    withdrawn UInt8 DEFAULT 0
)
ENGINE = ReplacingMergeTree(contributed_at)
ORDER BY (indicator_type, value, contributor)
TTL toDateTime(contributed_at) + INTERVAL 180 DAY;
