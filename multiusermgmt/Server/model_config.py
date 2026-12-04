"""Per-agent backend model configuration storage; the API token is stored encrypted."""

from __future__ import annotations

import uuid

from psycopg import AsyncConnection

from agent_runtime import ModelConfig
from secretbox import SecretBox

KEEP_TOKEN = object()  # save_model_config: leave the stored token as it is


def token_hint(token: str) -> str:
    return f"…{token[-4:]}" if len(token) >= 12 else "已设置"


async def load_model_config(conn: AsyncConnection, box: SecretBox, agent_id: uuid.UUID) -> ModelConfig | None:
    cur = await conn.execute(
        "SELECT base_url, model, api_token_ciphertext FROM agent_model_configs WHERE agent_id = %s", (agent_id,))
    row = await cur.fetchone()
    if row is None:
        return None
    blob = row["api_token_ciphertext"]
    token = box.decrypt(bytes(blob), str(agent_id)) if blob is not None else None
    return ModelConfig(base_url=row["base_url"], model=row["model"], api_token=token)


async def save_model_config(conn: AsyncConnection, box: SecretBox, agent_id: uuid.UUID,
                            base_url: str, model: str, api_token: str | None | object = KEEP_TOKEN) -> None:
    """Upsert; ``api_token=KEEP_TOKEN`` (the default) keeps a previously stored token."""
    if api_token is KEEP_TOKEN:
        await conn.execute(
            """INSERT INTO agent_model_configs (agent_id, base_url, model) VALUES (%s, %s, %s)
               ON CONFLICT (agent_id) DO UPDATE
               SET base_url = EXCLUDED.base_url, model = EXCLUDED.model, updated_at = now()""",
            (agent_id, base_url, model))
        return
    ciphertext = box.encrypt(api_token, str(agent_id)) if api_token else None
    hint = token_hint(api_token) if api_token else None
    await conn.execute(
        """INSERT INTO agent_model_configs (agent_id, base_url, model, api_token_ciphertext, api_token_hint)
           VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (agent_id) DO UPDATE
           SET base_url = EXCLUDED.base_url, model = EXCLUDED.model,
               api_token_ciphertext = EXCLUDED.api_token_ciphertext, api_token_hint = EXCLUDED.api_token_hint,
               updated_at = now()""",
        (agent_id, base_url, model, ciphertext, hint))


async def delete_model_config(conn: AsyncConnection, agent_id: uuid.UUID) -> None:
    await conn.execute("DELETE FROM agent_model_configs WHERE agent_id = %s", (agent_id,))


async def model_summaries(conn: AsyncConnection, agent_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict]:
    """Display fields (never the token) for each agent that has a configuration."""
    if not agent_ids:
        return {}
    cur = await conn.execute(
        """SELECT agent_id, base_url, model, api_token_hint, api_token_ciphertext IS NOT NULL AS token_set, updated_at
             FROM agent_model_configs WHERE agent_id = ANY(%s)""", (agent_ids,))
    return {row.pop("agent_id"): row for row in await cur.fetchall()}
