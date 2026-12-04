-- Adds per-agent model configuration to a database created before it existed
-- (01_schema.sql already includes it). Safe to re-run.
--
--   psql "postgresql://hermes_mum:<password>@127.0.0.1:5432/hermes_multiuser" -f sql/03_agent_model_config.sql

BEGIN;

-- Backend LLM endpoint of one agent, handed to its container at start (see agent_runtime.BOOT_SCRIPT).
-- The token is AES-256-GCM encrypted with MODEL_CONFIG_KEY (12-byte nonce || ciphertext+tag, the
-- agent id as associated data); only its last characters are kept in clear for display.
CREATE TABLE IF NOT EXISTS agent_model_configs (
    agent_id             uuid        PRIMARY KEY REFERENCES agents (id) ON DELETE CASCADE,
    base_url             text        NOT NULL CHECK (char_length(base_url) BETWEEN 1 AND 500),
    model                text        NOT NULL CHECK (char_length(model) BETWEEN 1 AND 200),
    api_token_ciphertext bytea,
    api_token_hint       text,
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now()
);

COMMIT;
