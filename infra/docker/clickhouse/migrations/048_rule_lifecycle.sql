-- Detection lifecycle (enterprise plan 3.2, apps/api/rule_lifecycle.py):
-- draft -> testing (fixtures pass) -> staged (a recent backtest; alerts
-- counted, not raised) -> enabled, with an owner, a review date and every
-- change kept. A rule with no row here is enabled, as before.
CREATE TABLE IF NOT EXISTS rule_lifecycle_mt
(
    customer_id String,
    rule_id String,
    stage LowCardinality(String),
    action LowCardinality(String),
    owner String DEFAULT '',
    review_by Nullable(Date),
    note String DEFAULT '',
    evidence String DEFAULT '{}',
    changed_by String DEFAULT '',
    changed_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = MergeTree
ORDER BY (customer_id, rule_id, changed_at);

-- What staged rules would have alerted on, per day.
CREATE TABLE IF NOT EXISTS rule_staged_matches_mt
(
    customer_id String,
    rule_id String,
    day Date,
    matches SimpleAggregateFunction(sum, UInt64),
    last_match SimpleAggregateFunction(max, DateTime64(3, 'UTC'))
)
ENGINE = AggregatingMergeTree
ORDER BY (customer_id, rule_id, day)
TTL day + INTERVAL 400 DAY;
