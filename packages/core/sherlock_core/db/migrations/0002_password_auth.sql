-- Email + password sign-in with JWT bearer tokens (see docs/PLAN-single-service.md).
-- Tokens are stateless now, so the session and magic-link tables go. `users.email_verified_at` stays (unused).
alter table users add column if not exists password_hash text;      -- argon2id; null for anonymous users
drop table if exists auth_sessions;
drop table if exists login_tokens;
