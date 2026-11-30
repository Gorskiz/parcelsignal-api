CREATE TABLE IF NOT EXISTS integration_keys (
 key_id text PRIMARY KEY, account_email text NOT NULL, name text NOT NULL,
 token_hash text NOT NULL UNIQUE, prefix text NOT NULL,
 created_at timestamptz NOT NULL, expires_at timestamptz NOT NULL,
 revoked_at timestamptz, last_used_at timestamptz
);
CREATE INDEX IF NOT EXISTS integration_key_owner ON integration_keys(account_email,created_at);
CREATE TABLE IF NOT EXISTS integration_usage (
 account_email text NOT NULL, bucket text NOT NULL, requests integer NOT NULL,
 PRIMARY KEY(account_email,bucket)
);
