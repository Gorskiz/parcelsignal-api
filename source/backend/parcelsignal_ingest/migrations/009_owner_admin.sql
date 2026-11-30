CREATE TABLE IF NOT EXISTS admin_invitations (
 id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, label TEXT NOT NULL,
 email TEXT, max_users INTEGER NOT NULL CHECK(max_users BETWEEN 1 AND 10000),
 duration_days INTEGER NOT NULL CHECK(duration_days BETWEEN 1 AND 3650),
 expires_at TIMESTAMPTZ NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 created_by TEXT NOT NULL, revoked_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS beta_grants (
 user_id TEXT PRIMARY KEY REFERENCES users(user_id), expires_at TIMESTAMPTZ NOT NULL,
 revoked_at TIMESTAMPTZ, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_by TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_redemptions (
 invitation_id TEXT REFERENCES admin_invitations(id), user_id TEXT REFERENCES users(user_id),
 redeemed_at TIMESTAMPTZ NOT NULL DEFAULT now(), expires_at TIMESTAMPTZ NOT NULL,
 PRIMARY KEY(invitation_id,user_id)
);
CREATE TABLE IF NOT EXISTS admin_reports (
 id TEXT PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), category TEXT NOT NULL,
 details TEXT NOT NULL, email TEXT, session_json TEXT NOT NULL DEFAULT '{}',
 status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','in_progress','resolved','dismissed')),
 screenshot BYTEA, screenshot_mime TEXT, legacy_screenshot_size INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS admin_reports_created ON admin_reports(created_at DESC,id);
CREATE TABLE IF NOT EXISTS admin_report_notes (
 id TEXT PRIMARY KEY, report_id TEXT NOT NULL REFERENCES admin_reports(id),
 body TEXT NOT NULL, actor TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS admin_audit (
 id BIGSERIAL PRIMARY KEY, actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS admin_imports (name TEXT PRIMARY KEY, imported_at TIMESTAMPTZ NOT NULL DEFAULT now());
