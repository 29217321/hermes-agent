"""配置智能体: connectors (connectors.py) and the web console's preferences."""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

import connectors
from agent_runtime import ProfileError, RuntimeUnavailable
from agents_routes import _agent_out, _owned_agent
from deps import CurrentUserDep, PoolDep, RuntimeDep, SecretBoxDep, api_error
from schemas import AgentOut

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agents", tags=["agent configuration"])


class ConnectorIn(BaseModel):
    enabled: bool = True
    config: dict[str, str | int | bool | None] = Field(default_factory=dict, max_length=30)
    # Secret fields; an omitted or empty value keeps the stored one.
    secrets: dict[str, str | None] = Field(default_factory=dict, max_length=10)


class ConnectorsOut(BaseModel):
    items: list[dict]
    applied: bool = True
    apply_error: str | None = None


class ConsolePrefsIn(BaseModel):
    show_console_keys: bool


@router.get("/connectors-schema")
async def connectors_schema(_: CurrentUserDep) -> list[dict]:
    """The connector kinds and their fields, for the 连接器 tab."""
    return connectors.schema()


async def _apply(pool, runtime, box, agent: dict, reset: list[str]) -> str | None:
    """Writes the enabled connectors into the agent's profile; returns why they were saved but not applied."""
    async with pool.connection() as conn:
        stored = await connectors.load_all(conn, box, agent["id"])
    data, skill = connectors.profile_files(agent["profile"], stored)
    if agent["status"] != "running":
        return "配置已保存，智能体恢复运行后生效。"
    try:
        await run_in_threadpool(runtime.ensure_running, agent["host"], agent["container_name"])
        await run_in_threadpool(runtime.write_connectors, agent["host"], agent["container_name"], agent["profile"],
                                data, skill, reset)
    except (ProfileError, RuntimeUnavailable):
        logger.warning("writing the connectors of %s failed", agent["profile"], exc_info=True)
        return "配置已保存，但智能体运行环境暂时不可用，尚未生效。请稍后重新保存。"
    return None


async def _out(pool, box, agent_id: uuid.UUID, apply_error: str | None = None) -> ConnectorsOut:
    async with pool.connection() as conn:
        stored = await connectors.load_all(conn, box, agent_id)
    return ConnectorsOut(items=connectors.summary(stored), applied=apply_error is None, apply_error=apply_error)


@router.get("/{agent_id}/connectors")
async def get_connectors(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep, box: SecretBoxDep) -> ConnectorsOut:
    """Every connector kind with its saved settings; secrets are only reported as set."""
    await _owned_agent(pool, user, agent_id)
    return await _out(pool, box, agent_id)


@router.put("/{agent_id}/connectors/{kind}")
async def put_connector(agent_id: uuid.UUID, kind: str, payload: ConnectorIn, user: CurrentUserDep, pool: PoolDep,
                        runtime: RuntimeDep, box: SecretBoxDep) -> ConnectorsOut:
    agent = await _owned_agent(pool, user, agent_id)
    if agent["status"] not in ("running", "paused"):
        raise api_error(409, "agent_not_ready", "智能体尚未就绪")
    async with pool.connection() as conn, conn.transaction():
        stored = (await connectors.load_all(conn, box, agent_id)).get(kind)
        try:
            config, secrets = connectors.validate(kind, payload.config, payload.secrets,
                                                  stored["secrets"] if stored else {})
        except connectors.ConnectorError as exc:
            raise HTTPException(status_code=422, detail={"code": "invalid_connector", "message": str(exc),
                                                         "fields": [exc.field]}) from None
        await connectors.save(conn, box, agent_id, kind, payload.enabled, config, secrets)
    # A newly entered Baidu refresh token replaces the one the agent keeps refreshing.
    reset = [connectors.BAIDU_TOKEN_FILE] if kind == "baidu_netdisk" and (payload.secrets.get("refresh_token") or "").strip() else []
    return await _out(pool, box, agent_id, await _apply(pool, runtime, box, agent, reset))


@router.delete("/{agent_id}/connectors/{kind}")
async def delete_connector(agent_id: uuid.UUID, kind: str, user: CurrentUserDep, pool: PoolDep, runtime: RuntimeDep,
                           box: SecretBoxDep) -> ConnectorsOut:
    agent = await _owned_agent(pool, user, agent_id)
    async with pool.connection() as conn:
        await connectors.delete(conn, agent_id, kind)
    reset = [connectors.BAIDU_TOKEN_FILE] if kind == "baidu_netdisk" else []
    return await _out(pool, box, agent_id, await _apply(pool, runtime, box, agent, reset))


@router.put("/{agent_id}/console-prefs")
async def put_console_prefs(agent_id: uuid.UUID, payload: ConsolePrefsIn, user: CurrentUserDep,
                            pool: PoolDep) -> AgentOut:
    await _owned_agent(pool, user, agent_id)
    async with pool.connection() as conn:
        await conn.execute("UPDATE agents SET show_console_keys = %s, updated_at = now() WHERE id = %s",
                           (payload.show_console_keys, agent_id))
    return _agent_out(await _owned_agent(pool, user, agent_id))
