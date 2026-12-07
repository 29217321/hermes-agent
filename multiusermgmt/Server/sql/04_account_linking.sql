-- Adds account linking (WeChat / QQ bound to an existing account, email bound to a WeChat / QQ
-- account) to a database created before it existed (01_schema.sql already includes it). Safe to re-run.
--
--   psql "postgresql://hermes_mum:<password>@127.0.0.1:5432/hermes_multiuser" -f sql/04_account_linking.sql

BEGIN;

ALTER TABLE email_verifications ADD COLUMN IF NOT EXISTS email text;
ALTER TABLE oauth_states ADD COLUMN IF NOT EXISTS link_user_id uuid REFERENCES users (id) ON DELETE CASCADE;

COMMIT;
