-- Adds "terminate agent" to a database created before it existed (01_schema.sql already includes it).
--
--   psql "postgresql://hermes_mum:<password>@127.0.0.1:5432/multiusermgmt" -f sql/02_agent_stop.sql

BEGIN;

-- Skipped on a database already upgraded by 06_agent_lifecycle.sql (or created by the current 01_schema.sql).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'agents' AND column_name = 'paused_at') THEN
        ALTER TABLE agents ADD COLUMN IF NOT EXISTS stopped_at timestamptz;
        ALTER TABLE agents DROP CONSTRAINT IF EXISTS agents_status_check;
        ALTER TABLE agents ADD CONSTRAINT agents_status_check
            CHECK (status IN ('creating', 'running', 'failed', 'stopped'));
    END IF;
END $$;

COMMIT;
