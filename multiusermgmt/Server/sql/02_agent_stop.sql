-- Adds "terminate agent" to a database created before it existed (01_schema.sql already includes it).
--
--   psql "postgresql://hermes_mum:<password>@127.0.0.1:5432/hermes_multiuser" -f sql/02_agent_stop.sql

BEGIN;

ALTER TABLE agents ADD COLUMN IF NOT EXISTS stopped_at timestamptz;
ALTER TABLE agents DROP CONSTRAINT IF EXISTS agents_status_check;
ALTER TABLE agents ADD CONSTRAINT agents_status_check
    CHECK (status IN ('creating', 'running', 'failed', 'stopped'));

COMMIT;
