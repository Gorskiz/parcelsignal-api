ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified_at TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS session_version BIGINT NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS account_tokens (
 token_hash TEXT PRIMARY KEY, email TEXT NOT NULL REFERENCES users(email), purpose TEXT NOT NULL,
 expires_at TIMESTAMPTZ NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), used_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS account_tokens_account ON account_tokens(email,purpose,created_at);
CREATE TABLE IF NOT EXISTS account_emails (
 id TEXT PRIMARY KEY, email TEXT NOT NULL REFERENCES users(email), subject TEXT NOT NULL,
 text_body TEXT NOT NULL, html_body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
 attempts INTEGER NOT NULL DEFAULT 0, provider_id TEXT, last_error TEXT,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(), attempted_at TIMESTAMPTZ,
 expires_at TIMESTAMPTZ NOT NULL DEFAULT now() + interval '24 hours'
);
