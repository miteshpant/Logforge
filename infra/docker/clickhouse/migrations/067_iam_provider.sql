-- Attack paths across clouds (enterprise plan Phase 9, apps/api/exposure/attack_paths*.py): which
-- cloud an IAM snapshot is from. Earlier snapshots are AWS.
ALTER TABLE iam_snapshots_mt ADD COLUMN IF NOT EXISTS provider LowCardinality(String) DEFAULT 'aws';
