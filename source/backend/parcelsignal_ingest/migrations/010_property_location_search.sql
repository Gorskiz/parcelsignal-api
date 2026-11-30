-- Run outside a transaction so existing property research remains available.
-- Must match SEARCH_TEXT_SQL in property_search.py and pg_sync's derived index.
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_pi_location_search
ON property_intelligence USING gin ((
    COALESCE(civic_address, '') || ' ' || COALESCE(community, '') || ' ' ||
    COALESCE(municipal_unit, '') || ' ' || COALESCE(county, '') || ' ' ||
    COALESCE(pid, '') || ' ' || COALESCE(aan, '')
) gin_trgm_ops);
