-- Short numbered roads (for example 90 Q-7 RD) have few useful trigrams.
-- Run outside a transaction; matches SEARCH_NUMBERS_SQL in property_search.py.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_pi_location_numbers
ON property_intelligence USING gin ((regexp_split_to_array((
    COALESCE(civic_address, '') || ' ' || COALESCE(community, '') || ' ' ||
    COALESCE(municipal_unit, '') || ' ' || COALESCE(county, '') || ' ' ||
    COALESCE(pid, '') || ' ' || COALESCE(aan, '')
), '[^0-9]+')));
