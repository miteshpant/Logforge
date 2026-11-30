-- Typed promoted attributes (enterprise plan 1.2, apps/api/promoted_attrs.py NUMERIC): numeric
-- attrs keys as Nullable(Float64), each defined as exactly toFloat64OrNull of its promoted string
-- column (migration 044), which is what the query compiler computes for arithmetic, comparisons
-- and numeric aggregates. Answers don't change; the string isn't parsed on every row.
ALTER TABLE logs_raw_mt ADD COLUMN IF NOT EXISTS attr_duration_ms_num Nullable(Float64) MATERIALIZED toFloat64OrNull(attr_duration_ms);
ALTER TABLE logs_raw_mt ADD COLUMN IF NOT EXISTS attr_bytes_num Nullable(Float64) MATERIALIZED toFloat64OrNull(attr_bytes);
