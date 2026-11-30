-- Raw permit observations remain part of research lineage, including civic-only
-- and conflicting-PID candidates. Index the existing ILIKE predicate rather
-- than narrowing the evidence or skipping legacy observations.
-- Run outside a transaction: CONCURRENTLY keeps research/refresh writes usable.
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cross_source_permits_search
ON cross_source_records USING gin (attributes_json gin_trgm_ops)
WHERE dataset_id IN (
    'cbrm_permits', 'hrm_building_permit', 'hrm_issued_building_permits',
    'hrm_issued_construction_permits', 'hrm_issued_engineering_permits',
    'hrm_issued_landuse_permits', 'hrm_legacy_building_permits'
);
