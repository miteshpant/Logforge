-- MSSP shared content (enterprise plan Phase 7, docs/msp.md#shared-content):
-- provider packs by version, their staged rollouts, and tenants' version pins.
CREATE TABLE IF NOT EXISTS msp_content_mt
(
    provider_id String,
    pack_id String,
    version String,
    files String,
    sha256 String,
    published_by String,
    published_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = MergeTree
ORDER BY (provider_id, pack_id, version);

CREATE TABLE IF NOT EXISTS msp_rollouts_mt
(
    provider_id String,
    id String,
    state String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = MergeTree
ORDER BY (provider_id, id, updated_at);

CREATE TABLE IF NOT EXISTS msp_pins_mt
(
    tenant_id String,
    pack_id String,
    version String,
    updated_by String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (tenant_id, pack_id);
