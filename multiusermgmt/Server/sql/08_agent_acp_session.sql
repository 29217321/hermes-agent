-- The Hermes session the live web console continues (acp_console.py), for a database created before it
-- (01_schema.sql already includes it). Safe to re-run.
--
--   psql "postgresql://hermes_mum:<password>@127.0.0.1:5432/multiusermgmt" -f sql/08_agent_acp_session.sql

BEGIN;

ALTER TABLE agents ADD COLUMN IF NOT EXISTS acp_session_id text;

COMMIT;
