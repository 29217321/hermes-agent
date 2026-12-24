-- Tables for the Hermes multi-user management service (PostgreSQL 13+).
--
--   psql "postgresql://hermes_mum:<password>@127.0.0.1:5432/multiusermgmt" -f sql/01_schema.sql
--
-- Safe to re-run: every object is created only when missing.

BEGIN;

CREATE TABLE IF NOT EXISTS admin_users (
    username text PRIMARY KEY,
    password_hash text NOT NULL,
    failures integer NOT NULL DEFAULT 0,
    locked_until timestamptz
);

CREATE TABLE IF NOT EXISTS admin_sessions (
    digest text PRIMARY KEY,
    username text NOT NULL REFERENCES admin_users ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS platform_models (
    id uuid PRIMARY KEY,
    attributes jsonb NOT NULL,
    base_url text NOT NULL,
    model text NOT NULL,
    enabled boolean NOT NULL,
    token_ciphertext bytea NOT NULL,
    position integer NOT NULL
);

CREATE TABLE IF NOT EXISTS platform_defaults (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    config_version bigint NOT NULL DEFAULT 1 CHECK (config_version > 0),
    default_model_id uuid REFERENCES platform_models(id),
    policy jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- One row per person. Email users start "pending" until they prove the mailbox;
-- WeChat / QQ users are created "active" and may have no email at all.
CREATE TABLE IF NOT EXISTS users (
    id                 uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    email              text,
    password_hash      text,
    display_name       text        NOT NULL CHECK (char_length(display_name) BETWEEN 1 AND 64),
    status             text        NOT NULL DEFAULT 'pending'
                                   CHECK (status IN ('pending', 'active', 'disabled')),
    email_verified_at  timestamptz,
    failed_login_count integer     NOT NULL DEFAULT 0,
    locked_until       timestamptz,
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT users_email_lowercase CHECK (email IS NULL OR email = lower(email))
);
CREATE UNIQUE INDEX IF NOT EXISTS users_email_uq ON users (email) WHERE email IS NOT NULL;

-- Email verification codes. The password chosen at registration lives on the code row and
-- is copied to the user only when that code is confirmed, so re-registering a pending
-- address cannot plant a different password on someone else's mailbox.
CREATE TABLE IF NOT EXISTS email_verifications (
    id            bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id       uuid        NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    code_hash     text        NOT NULL,
    password_hash text        NOT NULL,
    display_name  text,
    -- Set when a signed-in user without an email binds one (see account_routes); NULL for registration.
    email         text,
    attempts      integer     NOT NULL DEFAULT 0,
    expires_at    timestamptz NOT NULL,
    consumed_at   timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS email_verifications_user_idx
    ON email_verifications (user_id, created_at DESC);

-- Third-party sign-in. subject is "union:<unionid>" when the provider returns a unionid,
-- otherwise the app-scoped openid, so one person maps to one row per provider.
CREATE TABLE IF NOT EXISTS user_identities (
    id            bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id       uuid        NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    provider      text        NOT NULL CHECK (provider IN ('wechat', 'qq')),
    subject       text        NOT NULL,
    openid        text        NOT NULL,
    union_id      text,
    nickname      text,
    avatar_url    text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    last_login_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT user_identities_provider_subject_uq UNIQUE (provider, subject)
);
CREATE INDEX IF NOT EXISTS user_identities_user_idx ON user_identities (user_id);

-- OAuth "state" values awaiting the provider callback (stored hashed, single use).
CREATE TABLE IF NOT EXISTS oauth_states (
    state_hash text        PRIMARY KEY,
    provider   text        NOT NULL CHECK (provider IN ('wechat', 'qq')),
    variant    text        NOT NULL,
    -- Set when a signed-in user links this provider to their account instead of signing in.
    link_user_id uuid      REFERENCES users (id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Signed-in devices. The browser holds the refresh token in an HttpOnly cookie; only its
-- SHA-256 digest is stored here.
CREATE TABLE IF NOT EXISTS auth_sessions (
    id                 uuid        PRIMARY KEY,
    user_id            uuid        NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    refresh_token_hash text        NOT NULL UNIQUE,
    auth_method        text        NOT NULL CHECK (auth_method IN ('password', 'wechat', 'qq')),
    user_agent         text,
    ip_address         text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    last_used_at       timestamptz NOT NULL DEFAULT now(),
    expires_at         timestamptz NOT NULL,
    revoked_at         timestamptz
);
CREATE INDEX IF NOT EXISTS auth_sessions_user_idx ON auth_sessions (user_id);

-- Prepaid balance in the smallest currency unit (fen for CNY).
CREATE TABLE IF NOT EXISTS accounts (
    user_id       uuid        PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
    balance_cents bigint      NOT NULL DEFAULT 0 CHECK (balance_cents >= 0),
    currency      char(3)     NOT NULL DEFAULT 'CNY',
    updated_at    timestamptz NOT NULL DEFAULT now()
);

-- One Podman container per web user: its Hermes gateway serves every one of the user's agents, each a
-- Hermes profile in the container's data directory (data_dir, <AGENT_DATA_ROOT>/users/<user_id>/containers/
-- <id>/hermes-home, mounted as /opt/data). Created with the user's first agent, removed with the last.
CREATE TABLE IF NOT EXISTS user_containers (
    id             uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id        uuid        NOT NULL UNIQUE REFERENCES users (id) ON DELETE CASCADE,
    -- Agent host (a name in AGENT_HOSTS_FILE) whose Podman runs the container and keeps its data.
    host           text        NOT NULL DEFAULT 'local',
    container_name text        NOT NULL UNIQUE,
    data_dir       text        NOT NULL UNIQUE,
    container_id   text,
    image          text        NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);

-- One agent = one Hermes profile in its user's container.
--   creating -> running <-> paused (console closed; the container stops when none of the user's agents runs)
--   creating -> failed (refunded; can be deleted); deleting -> row removed with its profile
CREATE TABLE IF NOT EXISTS agents (
    id             uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id        uuid        NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    name           text        NOT NULL CHECK (char_length(name) BETWEEN 1 AND 64),
    status         text        NOT NULL DEFAULT 'creating'
                               CHECK (status IN ('creating', 'running', 'paused', 'failed', 'deleting')),
    -- The agent's Hermes profile (agent_runtime.profile_name), under /opt/data/profiles/ in the container.
    profile        text        NOT NULL,
    selected_model_id uuid REFERENCES platform_models(id),
    -- V0 denotes the built-in baseline before the first platform publication.
    applied_config_version bigint CHECK (applied_config_version >= 0),
    config_sync_status text NOT NULL DEFAULT 'pending' CHECK (config_sync_status IN ('pending','applied','failed')),
    config_sync_at timestamptz,
    config_sync_error text,
    error          text,
    -- Set while a message is executing, so one agent runs one command at a time across workers.
    busy_since     timestamptz,
    -- Set while the agent is paused.
    paused_at      timestamptz,
    -- The web console continues Hermes session "web-console" (0) or "web-console-<n>"; bumped to start afresh.
    console_session integer    NOT NULL DEFAULT 0,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, profile)
);
CREATE INDEX IF NOT EXISTS agents_user_idx ON agents (user_id, created_at DESC);

-- Overlapping credentials keep already cached clients working during renewal.
CREATE TABLE IF NOT EXISTS agent_relay_tokens (
    digest         text PRIMARY KEY,
    agent_id       uuid NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    host           text NOT NULL,
    issued_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at     timestamptz NOT NULL,
    CHECK (expires_at > issued_at)
);
CREATE INDEX IF NOT EXISTS relay_agent_expiry ON agent_relay_tokens(agent_id, host, expires_at);

CREATE TABLE IF NOT EXISTS agent_attachments (
    id uuid PRIMARY KEY,
    agent_id uuid NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    console_session integer NOT NULL,
    original_name text NOT NULL,
    mime_type text NOT NULL,
    size_bytes integer NOT NULL CHECK (size_bytes > 0),
    sha256 text NOT NULL,
    status text NOT NULL CHECK (status IN ('pending','ready','attached','generated')),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS attachments_agent ON agent_attachments(agent_id,created_at);
CREATE INDEX IF NOT EXISTS attachments_expiry ON agent_attachments(expires_at);

-- Whitelisted Hermes config.yaml values (agent_settings.SETTINGS) and the agent's SOUL.md text, written
-- into its profile (agent_runtime.PROFILE_SCRIPT).
CREATE TABLE IF NOT EXISTS agent_settings (
    agent_id   uuid        PRIMARY KEY REFERENCES agents (id) ON DELETE CASCADE,
    settings   jsonb       NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(settings) = 'object'),
    soul       text        CHECK (char_length(soul) BETWEEN 1 AND 20000),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Accounts and machines the agent may use (connectors.KINDS), written into its profile as connectors.json
-- and a skill. ``secrets`` is a JSON object encrypted with MODEL_CONFIG_KEY (context "<agent id>:<kind>").
CREATE TABLE IF NOT EXISTS agent_connectors (
    agent_id   uuid        NOT NULL REFERENCES agents (id) ON DELETE CASCADE,
    kind       text        NOT NULL CHECK (kind IN ('local_pc', 'baidu_netdisk', 'qq_mail')),
    enabled    boolean     NOT NULL DEFAULT true,
    config     jsonb       NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(config) = 'object'),
    secrets    bytea,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (agent_id, kind)
);

-- Append-only ledger; every balance change writes one row in the same transaction.
CREATE TABLE IF NOT EXISTS billing_records (
    id                  bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id             uuid        NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    kind                text        NOT NULL CHECK (kind IN ('signup_bonus', 'agent_create',
                                        'agent_message', 'refund', 'top_up', 'adjustment')),
    amount_cents        bigint      NOT NULL CHECK (amount_cents <> 0),
    balance_after_cents bigint      NOT NULL CHECK (balance_after_cents >= 0),
    description         text        NOT NULL,
    agent_id            uuid        REFERENCES agents (id) ON DELETE SET NULL,
    created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS billing_records_user_idx ON billing_records (user_id, id DESC);

-- Console transcript shown when a user reopens an agent.
CREATE TABLE IF NOT EXISTS agent_messages (
    id         bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    agent_id   uuid        NOT NULL REFERENCES agents (id) ON DELETE CASCADE,
    role       text        NOT NULL CHECK (role IN ('user', 'agent')),
    content    text        NOT NULL,
    exit_code  integer,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS agent_messages_agent_idx ON agent_messages (agent_id, id DESC);

COMMIT;
