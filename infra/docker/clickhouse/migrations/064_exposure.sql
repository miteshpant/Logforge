-- Cloud and exposure context (enterprise plan Phase 9, docs/exposure.md): the asset inventory,
-- vulnerability and misconfiguration findings (OCSF 2002/2003), and AWS IAM snapshots for
-- attack paths. The latest import of each asset or finding wins.
CREATE TABLE IF NOT EXISTS assets_mt
(
    customer_id String,
    id String,
    kind LowCardinality(String),
    name String,
    provider LowCardinality(String),
    account String,
    region String,
    resource_type String,
    hostnames Array(String),
    ips Array(String),
    public_ips Array(String),
    tags String,
    internet_exposed UInt8,
    criticality LowCardinality(String),
    owner String,
    source LowCardinality(String),
    updated_at DateTime64(3, 'UTC') DEFAULT now64(),
    INDEX idx_hostnames hostnames TYPE bloom_filter GRANULARITY 4,
    INDEX idx_ips ips TYPE bloom_filter GRANULARITY 4
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (customer_id, id);

CREATE TABLE IF NOT EXISTS exposure_findings_mt
(
    customer_id String,
    id String,
    source LowCardinality(String),
    kind LowCardinality(String),
    severity LowCardinality(String),
    title String,
    resource_ids Array(String),
    hostnames Array(String),
    ips Array(String),
    cves Array(String),
    cvss Float32,
    status LowCardinality(String),
    exploit_available UInt8,
    remediation String,
    check_id String,
    account String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64(),
    INDEX idx_resources resource_ids TYPE bloom_filter GRANULARITY 4,
    INDEX idx_hostnames hostnames TYPE bloom_filter GRANULARITY 4
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (customer_id, id);

CREATE TABLE IF NOT EXISTS iam_snapshots_mt
(
    customer_id String,
    account String,
    details String,
    updated_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (customer_id, account);
