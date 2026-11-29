-- Learned peer groups (enterprise plan 3.3, apps/api/peer_groups.py): each
-- user's peer group, from the directory (department, then the smallest group
-- of a useful size) or, without one, from clustering users by the services
-- they use. Behaviour baselines compare a user with its group's members.
CREATE TABLE IF NOT EXISTS entity_peer_groups_mt
(
    customer_id String,
    entity_type LowCardinality(String),
    value String,
    peer_group String,
    source LowCardinality(String),
    members UInt32,
    computed_at DateTime64(3, 'UTC') DEFAULT now64()
)
ENGINE = ReplacingMergeTree(computed_at)
ORDER BY (customer_id, entity_type, value);
