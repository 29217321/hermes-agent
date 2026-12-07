-- Adds multi-host placement to a database created before it existed (01_schema.sql already
-- includes it). Existing agents are assigned to the host named "local", which is also the name of
-- the single default host when AGENT_HOSTS_FILE is not set. Safe to re-run.
--
--   psql "postgresql://hermes_mum:<password>@127.0.0.1:5432/hermes_multiuser" -f sql/05_agent_hosts.sql

BEGIN;

ALTER TABLE agents ADD COLUMN IF NOT EXISTS host text NOT NULL DEFAULT 'local';
CREATE INDEX IF NOT EXISTS agents_active_host_idx ON agents (host) WHERE status IN ('creating', 'running');

COMMIT;
