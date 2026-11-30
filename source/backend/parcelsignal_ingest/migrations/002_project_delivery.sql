ALTER TABLE saved_searches ADD COLUMN IF NOT EXISTS search_type text NOT NULL DEFAULT 'property';
ALTER TABLE saved_searches ADD COLUMN IF NOT EXISTS changes text NOT NULL DEFAULT 'new_changed';
ALTER TABLE saved_searches ADD COLUMN IF NOT EXISTS delivery_time time NOT NULL DEFAULT '09:00';
ALTER TABLE saved_searches ADD COLUMN IF NOT EXISTS delivery_weekday integer NOT NULL DEFAULT 4;
ALTER TABLE saved_searches ADD COLUMN IF NOT EXISTS timezone text NOT NULL DEFAULT 'America/Halifax';
ALTER TABLE saved_searches ADD COLUMN IF NOT EXISTS last_event_id bigint NOT NULL DEFAULT 0;
ALTER TABLE saved_searches ADD COLUMN IF NOT EXISTS next_run_at timestamptz;
ALTER TABLE saved_searches ADD COLUMN IF NOT EXISTS generation bigint NOT NULL DEFAULT 1;
CREATE TABLE IF NOT EXISTS project_deliveries (
 delivery_id text PRIMARY KEY, saved_search_id text NOT NULL,
 generation bigint NOT NULL, account_email text NOT NULL,
 start_event_id bigint NOT NULL, end_event_id bigint NOT NULL,
 status text NOT NULL CHECK(status IN ('pending','accepted','workspace','failed','uncertain','cancelled')),
 payload jsonb NOT NULL, created_at timestamptz NOT NULL,
 first_attempt_at timestamptz, last_attempt_at timestamptz, attempts integer NOT NULL DEFAULT 0,
 provider_id text, last_error text,
 UNIQUE(saved_search_id,generation,start_event_id,end_event_id)
);
CREATE INDEX IF NOT EXISTS project_delivery_pending ON project_deliveries(status,created_at);
CREATE INDEX IF NOT EXISTS project_delivery_account ON project_deliveries(account_email,created_at);
ALTER TABLE project_deliveries ADD COLUMN IF NOT EXISTS delivery_provider text;
