-- Promoted attributes (enterprise plan 1.2, apps/api/promoted_attrs.py):
-- frequently queried attrs keys as their own columns, so a query reads the
-- column instead of parsing every event's JSON. Each expression is exactly
-- what the query compiler reads for attrs.<key> (query_engine.attrs_path_sql),
-- so answers don't change. New events are filled on insert; older parts are
-- computed on read until scripts/materialize_promoted_attrs.py backfills them.
-- MATERIALIZED columns are left out of SELECT *.
ALTER TABLE logs_raw_mt ADD COLUMN IF NOT EXISTS attr_outcome String MATERIALIZED if(JSONExtractString(attrs, 'outcome') != '', JSONExtractString(attrs, 'outcome'), JSONExtractString(attrs, 'attrs', 'outcome'));
ALTER TABLE logs_raw_mt ADD COLUMN IF NOT EXISTS attr_duration_ms String MATERIALIZED if(JSONExtractString(attrs, 'duration_ms') != '', JSONExtractString(attrs, 'duration_ms'), JSONExtractString(attrs, 'attrs', 'duration_ms'));
ALTER TABLE logs_raw_mt ADD COLUMN IF NOT EXISTS attr_uri String MATERIALIZED if(JSONExtractString(attrs, 'uri') != '', JSONExtractString(attrs, 'uri'), JSONExtractString(attrs, 'attrs', 'uri'));
ALTER TABLE logs_raw_mt ADD COLUMN IF NOT EXISTS attr_country String MATERIALIZED if(JSONExtractString(attrs, 'country') != '', JSONExtractString(attrs, 'country'), JSONExtractString(attrs, 'attrs', 'country'));
ALTER TABLE logs_raw_mt ADD COLUMN IF NOT EXISTS attr_method String MATERIALIZED if(JSONExtractString(attrs, 'method') != '', JSONExtractString(attrs, 'method'), JSONExtractString(attrs, 'attrs', 'method'));
ALTER TABLE logs_raw_mt ADD COLUMN IF NOT EXISTS attr_bytes String MATERIALIZED if(JSONExtractString(attrs, 'bytes') != '', JSONExtractString(attrs, 'bytes'), JSONExtractString(attrs, 'attrs', 'bytes'));
ALTER TABLE logs_raw_mt ADD COLUMN IF NOT EXISTS attr_user_agent String MATERIALIZED if(JSONExtractString(attrs, 'user_agent') != '', JSONExtractString(attrs, 'user_agent'), JSONExtractString(attrs, 'attrs', 'user_agent'));
ALTER TABLE logs_raw_mt ADD COLUMN IF NOT EXISTS attr_query String MATERIALIZED if(JSONExtractString(attrs, 'query') != '', JSONExtractString(attrs, 'query'), JSONExtractString(attrs, 'attrs', 'query'));
