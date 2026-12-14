-- Per-agent Hermes settings and the web console's session generation, for a database created before them
-- (01_schema.sql already includes them). Safe to re-run.
--
--   psql "postgresql://hermes_mum:<password>@127.0.0.1:5432/multiusermgmt" -f sql/07_agent_settings.sql

BEGIN;

-- Whitelisted Hermes config.yaml values (agent_settings.SETTINGS) and the agent's SOUL.md text, handed to
-- its container at start (agent_runtime.BOOT_SCRIPT).
CREATE TABLE IF NOT EXISTS agent_settings (
    agent_id   uuid        PRIMARY KEY REFERENCES agents (id) ON DELETE CASCADE,
    settings   jsonb       NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(settings) = 'object'),
    soul       text        CHECK (char_length(soul) BETWEEN 1 AND 20000),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- The web console continues Hermes session "web-console" (0) or "web-console-<n>"; bumped to start afresh.
ALTER TABLE agents ADD COLUMN IF NOT EXISTS console_session integer NOT NULL DEFAULT 0;

COMMIT;
