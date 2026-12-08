-- Pause / resume / delete and per-agent host directories, for a database created before them
-- (01_schema.sql already includes this). Safe to re-run.
--
--   psql "postgresql://hermes_mum:<password>@127.0.0.1:5432/multiusermgmt" -f sql/06_agent_lifecycle.sql
--
-- Terminated agents ("stopped") become paused: their containers and data still exist, so they can now be
-- resumed or deleted. Existing agents keep their named volume; new agents get a host directory.

BEGIN;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
                WHERE table_name = 'agents' AND column_name = 'stopped_at') THEN
        ALTER TABLE agents RENAME COLUMN stopped_at TO paused_at;
    END IF;
END $$;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS paused_at timestamptz;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS data_dir text;
ALTER TABLE agents ALTER COLUMN volume_name DROP NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS agents_data_dir_key ON agents (data_dir);

ALTER TABLE agents DROP CONSTRAINT IF EXISTS agents_status_check;
UPDATE agents SET status = 'paused' WHERE status = 'stopped';
ALTER TABLE agents ADD CONSTRAINT agents_status_check
    CHECK (status IN ('creating', 'running', 'paused', 'failed', 'deleting'));

COMMIT;
