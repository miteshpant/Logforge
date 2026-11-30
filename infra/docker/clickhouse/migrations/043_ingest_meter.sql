-- Ingest volume per tenant and day (LICENSING.md): the decompressed size of
-- the data accepted by the ingest endpoints. The free production tier is
-- measured from it (a 30-day average up to 50 GB/day). Rows are partial sums
-- from each API process; SummingMergeTree adds them up. Kept 400 days.
CREATE TABLE IF NOT EXISTS ingest_meter_mt
(
    day Date,
    tenant_id String,
    bytes UInt64,
    requests UInt64
)
ENGINE = SummingMergeTree((bytes, requests))
ORDER BY (day, tenant_id)
TTL day + INTERVAL 400 DAY;
