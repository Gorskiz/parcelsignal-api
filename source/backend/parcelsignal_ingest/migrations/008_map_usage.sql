CREATE TABLE IF NOT EXISTS map_usage_events (
    event_id uuid PRIMARY KEY,
    visitor_id uuid NOT NULL,
    session_id uuid NOT NULL,
    name text NOT NULL CHECK (name IN ('map_visit','search','property_click')),
    source text NOT NULL CHECK (source IN ('map','location','boundary','result','filters')),
    result_count integer CHECK (result_count BETWEEN 0 AND 300),
    occurred_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS map_usage_events_time ON map_usage_events (occurred_at);
CREATE INDEX IF NOT EXISTS map_usage_events_visitor ON map_usage_events (visitor_id, occurred_at);
CREATE TABLE IF NOT EXISTS map_usage_exclusions (
    visitor_id uuid PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now()
);
