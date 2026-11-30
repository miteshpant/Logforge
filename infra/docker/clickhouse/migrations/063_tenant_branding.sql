-- White-labelling (enterprise plan Phase 7, docs/msp.md#white-labelling): a tenant's
-- branding (JSON, msp/branding.py), inherited by the tenants below it. Latest row wins;
-- an empty value removes it.
CREATE TABLE IF NOT EXISTS tenant_branding_mt
(
    tenant_id String,
    branding String,
    updated_by String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY tenant_id;
