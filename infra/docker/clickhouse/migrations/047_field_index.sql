-- Persistent field catalogue (enterprise plan 2.3, apps/api/field_index.py):
-- every field each tenant's logs have, per day, service and type, kept for
-- 400 days, so the catalogue is no longer limited to a sample of recent
-- events and a field whose type changes shows when it did.
--
-- Filled by a materialized view on every insert into logs_raw_mt: the
-- top-level columns that have a value, and attrs paths three levels deep
-- (attrs.a, attrs.a.b, attrs.a.b.c; deeper objects are recorded as
-- "object"). Types come from each raw JSON value's first character, so
-- values are not parsed twice; a string that parses as an address is
-- typed "ip". The row
-- with field '*' counts events. scripts/backfill_field_index.py indexes
-- events stored before this migration.
CREATE TABLE IF NOT EXISTS field_index_mt
(
    customer_id String,
    day Date,
    field String,
    type LowCardinality(String),
    service LowCardinality(String),
    events SimpleAggregateFunction(sum, UInt64),
    first_seen SimpleAggregateFunction(min, DateTime64(3, 'UTC')),
    last_seen SimpleAggregateFunction(max, DateTime64(3, 'UTC'))
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (customer_id, field, type, service, day)
TTL day + INTERVAL 400 DAY;

CREATE MATERIALIZED VIEW IF NOT EXISTS field_index_mv TO field_index_mt AS
SELECT
    customer_id,
    toDate(ts) AS day,
    path.1 AS field,
    path.2 AS type,
    service,
    toUInt64(count()) AS events,
    min(toDateTime64(ts, 3, 'UTC')) AS first_seen,
    max(toDateTime64(ts, 3, 'UTC')) AS last_seen
FROM
(
    SELECT
        customer_id, ts, service,
        arrayJoin(arrayConcat(
            [('*', 'event')],
            arrayFilter(c -> c.2 != '', [
                ('service', if(service != '', 'string', '')), ('host', if(host != '', 'string', '')),
                ('level', if(level != '', 'string', '')), ('status', if(status != 0, 'number', '')),
                ('src_ip', if(src_ip != '', 'ip', '')), ('user_id', if(user_id != '', 'string', '')),
                ('trace_id', if(trace_id != '', 'string', ''))]),
            arrayFilter(p -> p.2 != 'null' AND p.1 NOT IN ('attrs.source_format', 'attrs.processing_version'),
                arrayFlatten(arrayMap(l1 ->
                    if(startsWith(l1.2, '{'),
                        arrayFlatten(arrayMap(l2 ->
                            if(startsWith(l2.2, '{'),
                                arrayMap(l3 -> (concat('attrs.', l1.1, '.', l2.1, '.', l3.1), multiIf(startsWith(l3.2, '"'), if(length(l3.2) <= 41 AND (isIPv4String(substring(l3.2, 2, length(l3.2) - 2)) OR isIPv6String(substring(l3.2, 2, length(l3.2) - 2))), 'ip', 'string'), startsWith(l3.2, '{'), 'object', startsWith(l3.2, '['), 'array', l3.2 IN ('true', 'false'), 'boolean', l3.2 = 'null', 'null', 'number')),
                                         JSONExtractKeysAndValuesRaw(l2.2)),
                                [(concat('attrs.', l1.1, '.', l2.1), multiIf(startsWith(l2.2, '"'), if(length(l2.2) <= 41 AND (isIPv4String(substring(l2.2, 2, length(l2.2) - 2)) OR isIPv6String(substring(l2.2, 2, length(l2.2) - 2))), 'ip', 'string'), startsWith(l2.2, '{'), 'object', startsWith(l2.2, '['), 'array', l2.2 IN ('true', 'false'), 'boolean', l2.2 = 'null', 'null', 'number'))]),
                            JSONExtractKeysAndValuesRaw(l1.2))),
                        [(concat('attrs.', l1.1), multiIf(startsWith(l1.2, '"'), if(length(l1.2) <= 41 AND (isIPv4String(substring(l1.2, 2, length(l1.2) - 2)) OR isIPv6String(substring(l1.2, 2, length(l1.2) - 2))), 'ip', 'string'), startsWith(l1.2, '{'), 'object', startsWith(l1.2, '['), 'array', l1.2 IN ('true', 'false'), 'boolean', l1.2 = 'null', 'null', 'number'))]),
                    JSONExtractKeysAndValuesRaw(attrs))))
        )) AS path
    FROM logs_raw_mt
)
GROUP BY customer_id, day, field, type, service;
