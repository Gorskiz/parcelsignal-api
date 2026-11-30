-- Collector-owned tables. Never include these in pg_sync's replacement allowlist.
CREATE TABLE IF NOT EXISTS project_sources (
 source_id text PRIMARY KEY, jurisdiction text NOT NULL, kind text NOT NULL,
 url text NOT NULL, priority integer NOT NULL DEFAULT 20, cadence text NOT NULL DEFAULT 'daily',
 last_attempt_at timestamptz, last_success_at timestamptz, record_count integer,
 status text NOT NULL DEFAULT 'pending', last_error text
);
CREATE TABLE IF NOT EXISTS projects (
 project_id text PRIMARY KEY, jurisdiction text NOT NULL, kind text NOT NULL,
 publisher_id text, source_id text NOT NULL REFERENCES project_sources(source_id),
 priority integer NOT NULL, data jsonb NOT NULL, semantic_hash text NOT NULL,
 first_seen_at timestamptz NOT NULL, last_seen_at timestamptz NOT NULL,
 changed_at timestamptz NOT NULL, revision bigint NOT NULL DEFAULT 1,
 search_vector tsvector GENERATED ALWAYS AS (to_tsvector('simple',
  coalesce(data->>'description','') || ' ' || coalesce(data->>'address','') || ' ' ||
  coalesce(data->>'community','') || ' ' || coalesce(publisher_id,''))) STORED
);
CREATE INDEX IF NOT EXISTS projects_search ON projects USING gin(search_vector);
CREATE INDEX IF NOT EXISTS projects_data ON projects USING gin(data);
CREATE INDEX IF NOT EXISTS projects_kind_date ON projects(kind,changed_at,project_id);
CREATE TABLE IF NOT EXISTS project_observations (
 observation_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 project_id text NOT NULL REFERENCES projects(project_id), source_id text NOT NULL REFERENCES project_sources(source_id),
 source_record_key text NOT NULL, observed_at timestamptz NOT NULL,
 semantic_hash text NOT NULL, data jsonb NOT NULL, raw_attributes jsonb NOT NULL,
 source_url text NOT NULL, baseline boolean NOT NULL
);
CREATE INDEX IF NOT EXISTS project_observation_history ON project_observations(project_id,observation_id);
CREATE TABLE IF NOT EXISTS project_source_records (
 source_id text NOT NULL REFERENCES project_sources(source_id), source_record_key text NOT NULL,
 project_id text NOT NULL REFERENCES projects(project_id), semantic_hash text NOT NULL,
 observation_id bigint NOT NULL REFERENCES project_observations(observation_id),
 last_seen_at timestamptz NOT NULL, PRIMARY KEY(source_id,source_record_key)
);
CREATE TABLE IF NOT EXISTS project_events (
 event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 project_id text NOT NULL REFERENCES projects(project_id), observation_id bigint NOT NULL REFERENCES project_observations(observation_id),
 kind text NOT NULL CHECK(kind IN ('new','changed')), occurred_at timestamptz NOT NULL,
 changed_fields text[] NOT NULL, before_data jsonb, after_data jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS project_events_project ON project_events(project_id,event_id);
