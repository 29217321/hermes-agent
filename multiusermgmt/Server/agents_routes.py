"""Agent API: create a container-backed Hermes Agent, list the user's containers, console I/O."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Annotated

import anyio
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool

from agent_runtime import (AgentRuntime, AgentSpec, ContainerMissing, ExecExit, ExecOutput, RuntimeUnavailable,
                           agent_data_dir, hermes_console_command, model_env)
import agent_settings
from agent_settings import SettingsError, load_agent_settings, save_agent_settings, settings_env
from billing import InsufficientBalance, apply_ledger_entry
from config import Settings
from deps import (CurrentUser, CurrentUserDep, HostHealthDep, PoolDep, RuntimeDep, SecretBoxDep, SettingsDep,
                  api_error)
from model_config import KEEP_TOKEN, delete_model_config, load_model_config, model_summaries, save_model_config
from placement import NoCapacity, check_host_room, choose_host
from schemas import (AgentCreateIn, AgentDeleteIn, AgentListOut, AgentOut, AgentSettingsIn, AgentSettingsOut,
                     MessageIn, MessageOut, ModelConfigIn, ModelConfigOut, ModelSummary, SettingsSchemaOut)
from secretbox import SecretBox

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agents", tags=["agents"])

PROVISION_FAILED = "容器创建失败，请稍后重试或联系管理员"
PROVISION_INTERRUPTED = "服务重启导致创建中断"
STALE_PROVISIONING = timedelta(minutes=30)
_AGENT_COLUMNS = """id, user_id, name, status, host, container_name, volume_name, data_dir, container_id, image,
                    error, busy_since, created_at, updated_at, paused_at, console_session"""
# Counted against MAX_AGENTS_PER_USER: a paused agent keeps its container and data, so it holds its slot.
_HELD_STATUSES = ("creating", "running", "paused")


def _model_summary(summary: dict | None) -> ModelSummary | None:
    if summary is None:
        return None
    return ModelSummary(base_url=summary["base_url"], model=summary["model"], token_set=summary["token_set"],
                        token_hint=summary["api_token_hint"], updated_at=summary["updated_at"])


def _agent_out(row: dict, container_state: str | None = None, model: dict | None = None) -> AgentOut:
    return AgentOut(id=row["id"], name=row["name"], status=row["status"], container_name=row["container_name"],
                    container_id=row["container_id"], image=row["image"], error=row["error"],
                    busy=row["busy_since"] is not None, created_at=row["created_at"], updated_at=row["updated_at"],
                    paused_at=row["paused_at"], console_session=row["console_session"], model=_model_summary(model),
                    container_state=container_state)


def _valid_settings(settings: dict, soul: str | None) -> tuple[dict, str | None]:
    try:
        return agent_settings.validate(settings, soul)
    except SettingsError as exc:
        # Same shape as the app's request-validation errors.
        raise HTTPException(status_code=422, detail={"code": "invalid_setting", "message": str(exc),
                                                     "fields": [exc.field]}) from None


async def _container_env(conn: AsyncConnection, box: SecretBox, agent_id: uuid.UUID) -> dict[str, str]:
    """Everything an agent's container is created with: its backend model and its Hermes settings."""
    return {**model_env(await load_model_config(conn, box, agent_id)),
            **settings_env(*await load_agent_settings(conn, agent_id))}


def _spec(agent: dict) -> AgentSpec:
    return AgentSpec(agent_id=str(agent["id"]), owner_id=str(agent["user_id"]), container_name=agent["container_name"],
                     volume_name=agent["volume_name"], image=agent["image"], host=agent["host"],
                     data_dir=agent["data_dir"], name=agent["name"])


def _busy_cutoff(settings: Settings) -> datetime:
    """A busy claim older than one console run's time limit belongs to a process that died."""
    return datetime.now(UTC) - timedelta(seconds=settings.agent_exec_timeout_seconds + 60)


async def _owned_agent(pool: AsyncConnectionPool, user: CurrentUser, agent_id: uuid.UUID) -> dict:
    """The agent row if it belongs to ``user``; 404 otherwise (never reveals other users' agents)."""
    async with pool.connection() as conn:
        cur = await conn.execute(f"SELECT {_AGENT_COLUMNS} FROM agents WHERE id = %s AND user_id = %s",
                                 (agent_id, user.id))
        row = await cur.fetchone()
    if row is None:
        raise api_error(404, "agent_not_found", "智能体不存在")
    return row


async def fail_agent(conn: AsyncConnection, agent_id: uuid.UUID, error: str) -> None:
    """Mark a still-creating agent failed and refund what its creation was charged."""
    cur = await conn.execute(
        """UPDATE agents SET status = 'failed', error = %s, updated_at = now()
            WHERE id = %s AND status = 'creating' RETURNING user_id, name""", (error, agent_id))
    agent = await cur.fetchone()
    if agent is None:
        return
    cur = await conn.execute(
        "SELECT -sum(amount_cents) AS charged FROM billing_records WHERE agent_id = %s AND kind = 'agent_create'",
        (agent_id,))
    charged = (await cur.fetchone())["charged"] or 0
    if charged > 0:
        await apply_ledger_entry(conn, agent["user_id"], int(charged), "refund",
                                 f"智能体「{agent['name']}」创建失败退款", agent_id)


async def fail_interrupted_provisioning(pool: AsyncConnectionPool) -> None:
    """Agents left "creating" by a stopped server process never finish; fail and refund them."""
    cutoff = datetime.now(UTC) - STALE_PROVISIONING
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT id FROM agents WHERE status = 'creating' AND updated_at < %s", (cutoff,))
        stale = [row["id"] for row in await cur.fetchall()]
    for agent_id in stale:
        async with pool.connection() as conn, conn.transaction():
            await fail_agent(conn, agent_id, PROVISION_INTERRUPTED)


async def stop_paused_containers(pool: AsyncConnectionPool, runtime: AgentRuntime) -> None:
    """Stop the containers of paused agents that a host reboot revived (Podman 4.x keeps restart=always)."""
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT host, container_name FROM agents WHERE status = 'paused'")
        rows = await cur.fetchall()
    by_host: dict[str, list[str]] = {}
    for row in rows:
        by_host.setdefault(row["host"], []).append(row["container_name"])
    for host, names in by_host.items():
        try:
            running = {c.name for c in await run_in_threadpool(runtime.list_managed_containers, host)
                       if c.state == "running"}
        except RuntimeUnavailable:
            logger.warning("Podman on host %s unreachable at start-up; its paused agents were not re-checked",
                           host, exc_info=True)
            continue
        for name in names:
            if name not in running:
                continue
            logger.info("stopping %s on %s: its agent is paused but the container is running again", name, host)
            try:
                await run_in_threadpool(runtime.pause, host, name)
            except RuntimeUnavailable:
                logger.warning("re-stopping %s failed", name, exc_info=True)


async def finish_interrupted_deletes(pool: AsyncConnectionPool, runtime: AgentRuntime) -> None:
    """Agents left "deleting" by a stopped server process: remove what is left of them."""
    async with pool.connection() as conn:
        cur = await conn.execute(f"SELECT {_AGENT_COLUMNS} FROM agents WHERE status = 'deleting'")
        rows = await cur.fetchall()
    for row in rows:
        try:
            await run_in_threadpool(runtime.remove, _spec(row))
        except RuntimeUnavailable:
            logger.warning("finishing the delete of %s failed; retried at the next start", row["container_name"],
                           exc_info=True)
            continue
        async with pool.connection() as conn:
            await conn.execute("DELETE FROM agents WHERE id = %s AND status = 'deleting'", (row["id"],))


async def provision_agent(pool: AsyncConnectionPool, runtime: AgentRuntime, box: SecretBox, spec: AgentSpec) -> None:
    agent_id = uuid.UUID(spec.agent_id)
    try:
        async with pool.connection() as conn:
            env = await _container_env(conn, box, agent_id)
        container_id = await run_in_threadpool(runtime.provision, spec, env)
    except Exception:
        logger.exception("provisioning agent %s (%s) failed", spec.agent_id, spec.container_name)
        async with pool.connection() as conn, conn.transaction():
            await fail_agent(conn, agent_id, PROVISION_FAILED)
        return
    async with pool.connection() as conn:
        await conn.execute(
            """UPDATE agents SET status = 'running', container_id = %s, error = NULL, updated_at = now()
                WHERE id = %s AND status = 'creating'""", (container_id, agent_id))


@router.post("", status_code=202)
async def create_agent(payload: AgentCreateIn, background: BackgroundTasks, user: CurrentUserDep,
                       settings: SettingsDep, pool: PoolDep, runtime: RuntimeDep, box: SecretBoxDep,
                       health: HostHealthDep) -> AgentOut:
    """Charge the creation fee, place the agent on a host and start provisioning; poll
    ``GET /api/agents/{id}`` until ``running``. An optional ``model_config`` is stored and handed to
    the container when it is created, and so are optional ``settings`` and ``soul`` (see PUT .../settings)."""
    agent_id = uuid.uuid4()
    container_name = f"hermes-{user.id.hex[:8]}-{agent_id.hex[:12]}"
    initial_settings, initial_soul = _valid_settings(payload.settings, payload.soul)
    try:
        async with pool.connection() as conn, conn.transaction():
            # Serialise this user's creates so the limit check cannot be raced.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"agents:{user.id}",))
            cur = await conn.execute("SELECT count(*) AS n FROM agents WHERE user_id = %s AND status = ANY(%s)",
                                     (user.id, list(_HELD_STATUSES)))
            if (await cur.fetchone())["n"] >= settings.max_agents_per_user:
                raise api_error(409, "agent_limit", f"每个账户最多保留 {settings.max_agents_per_user} 个智能体"
                                "（含已暂停的），请先删除不再需要的智能体")
            host = await choose_host(conn, settings, health)
            spec = AgentSpec(agent_id=str(agent_id), owner_id=str(user.id), container_name=container_name,
                             volume_name=None, image=settings.container_image(), host=host,
                             data_dir=agent_data_dir(settings.data_root(host), str(user.id), str(agent_id)),
                             name=payload.name)
            cur = await conn.execute(
                f"""INSERT INTO agents (id, user_id, name, host, container_name, data_dir, image)
                    VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING {_AGENT_COLUMNS}""",
                (agent_id, user.id, payload.name, spec.host, spec.container_name, spec.data_dir, spec.image))
            row = await cur.fetchone()
            if payload.llm is not None:
                await save_model_config(conn, box, agent_id, payload.llm.base_url, payload.llm.model,
                                        payload.llm.api_token)
                summary = (await model_summaries(conn, [agent_id])).get(agent_id)
            else:
                summary = None
            await save_agent_settings(conn, agent_id, initial_settings, initial_soul)
            if settings.agent_create_fee_cents > 0:
                await apply_ledger_entry(conn, user.id, -settings.agent_create_fee_cents, "agent_create",
                                         f"创建智能体「{payload.name}」", agent_id)
    except InsufficientBalance:
        raise api_error(402, "insufficient_balance", "账户余额不足，无法创建智能体") from None
    except NoCapacity:
        raise api_error(503, "no_capacity", "平台暂时没有可用的运行资源，未扣费。请稍后再试或联系管理员") from None
    background.add_task(provision_agent, pool, runtime, box, spec)
    return _agent_out(row, model=summary)


@router.get("")
async def list_agents(user: CurrentUserDep, pool: PoolDep, runtime: RuntimeDep) -> AgentListOut:
    """The user's agents, each joined with the live state of its Podman container. Hosts are queried in
    parallel; agents on an unreachable host show no live state and ``runtime_available`` is false."""
    async with pool.connection() as conn:
        cur = await conn.execute(f"SELECT {_AGENT_COLUMNS} FROM agents WHERE user_id = %s ORDER BY created_at DESC",
                                 (user.id,))
        rows = await cur.fetchall()
        models = await model_summaries(conn, [row["id"] for row in rows])

    async def containers_on(host: str) -> list | None:
        try:
            return await run_in_threadpool(runtime.list_containers, host, str(user.id))
        except RuntimeUnavailable:
            logger.warning("listing containers of %s on host %s failed", user.id, host, exc_info=True)
            return None

    hosts = sorted({row["host"] for row in rows})
    listed = dict(zip(hosts, await asyncio.gather(*(containers_on(host) for host in hosts))))
    states = {c.agent_id: c.state for containers in listed.values() if containers for c in containers}

    def live_state(row: dict) -> str | None:
        if listed[row["host"]] is None:
            return None
        return states.get(str(row["id"]), "missing" if row["status"] == "running" else None)

    items = [_agent_out(row, live_state(row), models.get(row["id"])) for row in rows]
    return AgentListOut(items=items, runtime_available=all(containers is not None for containers in listed.values()))


@router.get("/settings-schema")
async def settings_schema(_: CurrentUserDep) -> SettingsSchemaOut:
    """The Hermes settings a user may change (PUT /api/agents/{id}/settings), with types, bounds and labels."""
    return SettingsSchemaOut(fields=agent_settings.schema(), soul_max_chars=agent_settings.SOUL_MAX_CHARS)


@router.get("/{agent_id}")
async def get_agent(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep) -> AgentOut:
    agent = await _owned_agent(pool, user, agent_id)
    async with pool.connection() as conn:
        summary = (await model_summaries(conn, [agent_id])).get(agent_id)
    return _agent_out(agent, model=summary)


@router.get("/{agent_id}/messages")
async def list_messages(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep,
                        limit: Annotated[int, Query(ge=1, le=500)] = 200) -> list[MessageOut]:
    await _owned_agent(pool, user, agent_id)
    async with pool.connection() as conn:
        cur = await conn.execute(
            """SELECT id, role, content, exit_code, created_at FROM agent_messages
                WHERE agent_id = %s ORDER BY id DESC LIMIT %s""", (agent_id, limit))
        rows = await cur.fetchall()
    return [MessageOut(**row) for row in reversed(rows)]


@router.post("/{agent_id}/pause")
async def pause_agent(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep, runtime: RuntimeDep) -> AgentOut:
    """Stop the agent's container and keep it, with all of the agent's Hermes data, for ``resume``.
    A command that is running is interrupted."""
    await _owned_agent(pool, user, agent_id)
    # Marked first, so no new console command can start while the container is being stopped.
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"""UPDATE agents SET status = 'paused', paused_at = now(), updated_at = now()
                 WHERE id = %s AND status = 'running' RETURNING {_AGENT_COLUMNS}""", (agent_id,))
        marked = await cur.fetchone()
    if marked is None:
        agent = await _owned_agent(pool, user, agent_id)
        if agent["status"] == "paused":
            return _agent_out(agent)
        raise api_error(409, "agent_not_ready", "只有运行中的智能体可以暂停")
    try:
        await run_in_threadpool(runtime.pause, marked["host"], marked["container_name"])
    except ContainerMissing:
        pass  # removed outside the platform; deleting the agent cleans up the rest
    except RuntimeUnavailable:
        logger.warning("pausing %s failed", marked["container_name"], exc_info=True)
        async with pool.connection() as conn:
            await conn.execute(
                """UPDATE agents SET status = 'running', paused_at = NULL, updated_at = now()
                    WHERE id = %s AND status = 'paused'""", (agent_id,))
        raise api_error(503, "runtime_unavailable", "容器运行时暂时不可用，智能体未暂停，请稍后重试") from None
    return _agent_out(marked)


@router.post("/{agent_id}/resume")
async def resume_agent(agent_id: uuid.UUID, user: CurrentUserDep, settings: SettingsDep, pool: PoolDep,
                       runtime: RuntimeDep) -> AgentOut:
    """Start a paused agent's container again on its host; its Hermes data is as it was when paused."""
    agent = await _owned_agent(pool, user, agent_id)
    if agent["status"] == "running":
        return _agent_out(agent)
    if agent["status"] != "paused":
        raise api_error(409, "agent_not_paused", "只有已暂停的智能体可以恢复")
    try:
        async with pool.connection() as conn, conn.transaction():
            await check_host_room(conn, settings, agent["host"])
            cur = await conn.execute(
                f"""UPDATE agents SET status = 'running', paused_at = NULL, updated_at = now()
                     WHERE id = %s AND status = 'paused' RETURNING {_AGENT_COLUMNS}""", (agent_id,))
            marked = await cur.fetchone()
    except NoCapacity:
        raise api_error(503, "no_capacity", "该智能体所在主机的资源已满，请稍后再试或联系管理员") from None
    if marked is None:
        raise api_error(409, "agent_not_paused", "智能体状态已变化，请刷新后重试")
    try:
        await run_in_threadpool(runtime.resume, marked["host"], marked["container_name"])
    except RuntimeUnavailable as exc:
        logger.warning("resuming %s failed", marked["container_name"], exc_info=True)
        async with pool.connection() as conn:
            await conn.execute(
                """UPDATE agents SET status = 'paused', paused_at = %s, updated_at = now()
                    WHERE id = %s AND status = 'running'""", (agent["paused_at"], agent_id))
        if isinstance(exc, ContainerMissing):
            raise api_error(409, "container_missing", "该智能体的容器已不存在，无法恢复，只能删除") from None
        raise api_error(503, "runtime_unavailable", "容器运行时暂时不可用，智能体未恢复，请稍后重试") from None
    return _agent_out(marked)


@router.delete("/{agent_id}", status_code=204)
async def delete_agent(agent_id: uuid.UUID, payload: AgentDeleteIn, user: CurrentUserDep, pool: PoolDep,
                       runtime: RuntimeDep) -> Response:
    """Delete the agent with its container, all of its Hermes data and its transcript. Irreversible: the
    body must repeat the agent's name. Charges already made are not refunded; billing records stay."""
    agent = await _owned_agent(pool, user, agent_id)
    if payload.confirm_name != agent["name"]:
        raise api_error(400, "confirm_name_mismatch", "输入的名称与智能体名称不一致，未删除")
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"""UPDATE agents SET status = 'deleting', updated_at = now()
                 WHERE id = %s AND status IN ('running', 'paused', 'failed') RETURNING {_AGENT_COLUMNS}""",
            (agent_id,))
        marked = await cur.fetchone()
    if marked is None:
        raise api_error(409, "agent_not_ready", "智能体正在创建或删除中，请稍后再试")
    try:
        await run_in_threadpool(runtime.remove, _spec(marked))
    except RuntimeUnavailable:
        logger.warning("deleting %s failed", marked["container_name"], exc_info=True)
        async with pool.connection() as conn:
            await conn.execute("UPDATE agents SET status = %s, updated_at = now() WHERE id = %s AND status = 'deleting'",
                               (agent["status"], agent_id))
        raise api_error(503, "runtime_unavailable", "容器运行时暂时不可用，智能体未被删除，请稍后重试") from None
    async with pool.connection() as conn:
        await conn.execute("DELETE FROM agents WHERE id = %s", (agent_id,))
    return Response(status_code=204)


async def _model_config_out(pool: AsyncConnectionPool, agent_id: uuid.UUID,
                            applied: bool = True, apply_error: str | None = None) -> ModelConfigOut:
    async with pool.connection() as conn:
        summary = _model_summary((await model_summaries(conn, [agent_id])).get(agent_id))
    return ModelConfigOut(configured=summary is not None, config=summary, applied=applied, apply_error=apply_error)


@router.get("/{agent_id}/model-config")
async def get_model_config(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep) -> ModelConfigOut:
    """The agent's backend model endpoint and model name; the token itself is never returned."""
    await _owned_agent(pool, user, agent_id)
    return await _model_config_out(pool, agent_id)


async def _reconfigure(pool: AsyncConnectionPool, runtime: AgentRuntime, box: SecretBox, settings: Settings,
                       user: CurrentUser, agent_id: uuid.UUID, change) -> str | None:
    """Run ``change(conn)`` and restart the agent's container with the result, holding the console lock
    so no command runs inside a container that is being replaced. Returns why it was saved but not applied."""
    agent = await _owned_agent(pool, user, agent_id)
    if agent["status"] == "paused":
        raise api_error(409, "agent_paused", "该智能体已暂停，请先恢复再修改配置")
    if agent["status"] != "running":
        raise api_error(409, "agent_not_ready", "智能体尚未创建完成，请稍后再配置")
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            """UPDATE agents SET busy_since = now()
                WHERE id = %s AND status = 'running' AND (busy_since IS NULL OR busy_since < %s) RETURNING id""",
            (agent_id, _busy_cutoff(settings)))
        if await cur.fetchone() is None:
            raise api_error(409, "agent_busy", "智能体正在执行命令，请稍后再修改配置")
        await change(conn)
    try:
        async with pool.connection() as conn:
            env = await _container_env(conn, box, agent_id)
        container_id = await run_in_threadpool(runtime.replace, _spec(agent), env)
    except RuntimeUnavailable:
        logger.warning("applying the configuration of %s failed", agent["container_name"], exc_info=True)
        return "配置已保存，但重启容器失败，配置尚未生效。请稍后重新保存。"
    else:
        async with pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE agents SET container_id = %s, updated_at = now() WHERE id = %s RETURNING status",
                (container_id, agent_id))
            current = await cur.fetchone()
        if current is not None and current["status"] == "paused":
            # Paused while the container was being replaced: the new one must not keep running.
            try:
                await run_in_threadpool(runtime.pause, agent["host"], agent["container_name"])
            except RuntimeUnavailable:
                logger.warning("re-pausing %s failed", agent["container_name"], exc_info=True)
    finally:
        with anyio.CancelScope(shield=True):
            async with pool.connection() as conn:
                await conn.execute("UPDATE agents SET busy_since = NULL WHERE id = %s", (agent_id,))
    return None


async def _change_model_config(pool: AsyncConnectionPool, runtime: AgentRuntime, box: SecretBox, settings: Settings,
                               user: CurrentUser, agent_id: uuid.UUID, change) -> ModelConfigOut:
    apply_error = await _reconfigure(pool, runtime, box, settings, user, agent_id, change)
    return await _model_config_out(pool, agent_id, applied=apply_error is None, apply_error=apply_error)


@router.put("/{agent_id}/model-config")
async def put_model_config(agent_id: uuid.UUID, payload: ModelConfigIn, user: CurrentUserDep, settings: SettingsDep,
                           pool: PoolDep, runtime: RuntimeDep, box: SecretBoxDep) -> ModelConfigOut:
    """Save the endpoint, model and (optionally) token, then restart the agent's container with them.
    An omitted ``api_token`` keeps the stored one. The data volume, memory and sessions are kept."""
    token = payload.api_token if payload.api_token else KEEP_TOKEN

    async def change(conn) -> None:
        await save_model_config(conn, box, agent_id, payload.base_url, payload.model, token)

    return await _change_model_config(pool, runtime, box, settings, user, agent_id, change)


@router.delete("/{agent_id}/model-config")
async def delete_model_config_route(agent_id: uuid.UUID, user: CurrentUserDep, settings: SettingsDep,
                                    pool: PoolDep, runtime: RuntimeDep, box: SecretBoxDep) -> ModelConfigOut:
    """Remove the configuration; the restarted container falls back to the image's default model settings."""
    async def change(conn) -> None:
        await delete_model_config(conn, agent_id)

    return await _change_model_config(pool, runtime, box, settings, user, agent_id, change)


async def _settings_out(pool: AsyncConnectionPool, agent_id: uuid.UUID, apply_error: str | None = None
                        ) -> AgentSettingsOut:
    async with pool.connection() as conn:
        row = await agent_settings.load_settings_row(conn, agent_id)
        cur = await conn.execute("SELECT console_session FROM agents WHERE id = %s", (agent_id,))
        generation = (await cur.fetchone())["console_session"]
    return AgentSettingsOut(settings=row["settings"] if row else {}, soul=row["soul"] if row else None,
                            updated_at=row["updated_at"] if row else None, console_session=generation,
                            applied=apply_error is None, apply_error=apply_error)


async def _next_console_session(conn: AsyncConnection, agent_id: uuid.UUID) -> None:
    # Both consoles start afresh: the live (ACP) one creates a new Hermes session on its next connection.
    await conn.execute("""UPDATE agents SET console_session = console_session + 1, acp_session_id = NULL,
                                 updated_at = now() WHERE id = %s""", (agent_id,))


@router.get("/{agent_id}/settings")
async def get_agent_settings(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep) -> AgentSettingsOut:
    """The Hermes settings and identity (SOUL.md) this platform manages for the agent."""
    await _owned_agent(pool, user, agent_id)
    return await _settings_out(pool, agent_id)


@router.put("/{agent_id}/settings")
async def put_agent_settings(agent_id: uuid.UUID, payload: AgentSettingsIn, user: CurrentUserDep,
                             settings: SettingsDep, pool: PoolDep, runtime: RuntimeDep,
                             box: SecretBoxDep) -> AgentSettingsOut:
    """Replace the agent's settings and identity, then restart its container with them (data, memory and
    sessions are kept). Hermes keeps a session's system prompt, so the web console sees a new identity or
    personality from its next session: ``new_session`` starts one now."""
    values, soul = _valid_settings(payload.settings, payload.soul)

    async def change(conn) -> None:
        await save_agent_settings(conn, agent_id, values, soul)
        if payload.new_session:
            await _next_console_session(conn, agent_id)

    apply_error = await _reconfigure(pool, runtime, box, settings, user, agent_id, change)
    return await _settings_out(pool, agent_id, apply_error)


@router.delete("/{agent_id}/settings")
async def delete_agent_settings(agent_id: uuid.UUID, user: CurrentUserDep, settings: SettingsDep, pool: PoolDep,
                                runtime: RuntimeDep, box: SecretBoxDep) -> AgentSettingsOut:
    """Back to Hermes' defaults: the restarted container unsets every managed key and removes the managed SOUL.md."""
    async def change(conn) -> None:
        await save_agent_settings(conn, agent_id, {}, None)

    apply_error = await _reconfigure(pool, runtime, box, settings, user, agent_id, change)
    return await _settings_out(pool, agent_id, apply_error)


@router.post("/{agent_id}/console/new-session")
async def new_console_session(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep) -> AgentOut:
    """The web console's next message starts a fresh Hermes session (current identity, settings and memory).
    The transcript shown in the browser is kept; the earlier session stays in the agent's own history."""
    agent = await _owned_agent(pool, user, agent_id)
    if agent["status"] not in ("running", "paused"):
        raise api_error(409, "agent_not_ready", "智能体尚未就绪")
    async with pool.connection() as conn:
        await _next_console_session(conn, agent_id)
    return _agent_out(await _owned_agent(pool, user, agent_id))


def _line(event: dict) -> bytes:
    return (json.dumps(event, ensure_ascii=False) + "\n").encode()


@router.post("/{agent_id}/messages")
async def send_message(agent_id: uuid.UUID, payload: MessageIn, user: CurrentUserDep, settings: SettingsDep,
                       pool: PoolDep, runtime: RuntimeDep) -> StreamingResponse:
    """Run one console input through the agent. The response is NDJSON, one event per line:
    ``start`` → ``output`` (``stream``, ``text``)* → ``done`` (``exit_code``) or ``error`` (``message``)."""
    agent = await _owned_agent(pool, user, agent_id)
    if agent["status"] == "paused":
        raise api_error(409, "agent_paused", "该智能体已暂停，请先恢复")
    if agent["status"] != "running":
        raise api_error(409, "agent_not_ready", "智能体尚未就绪，无法执行命令")
    busy_cutoff = _busy_cutoff(settings)
    try:
        async with pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                """UPDATE agents SET busy_since = now()
                    WHERE id = %s AND status = 'running' AND (busy_since IS NULL OR busy_since < %s)
                RETURNING id""",
                (agent_id, busy_cutoff))
            if await cur.fetchone() is None:
                raise api_error(409, "agent_busy", "智能体正在执行上一条命令或已暂停，请刷新后重试")
            if settings.agent_message_fee_cents > 0:
                await apply_ledger_entry(conn, user.id, -settings.agent_message_fee_cents, "agent_message",
                                         f"智能体「{agent['name']}」执行命令", agent_id)
            cur = await conn.execute(
                "INSERT INTO agent_messages (agent_id, role, content) VALUES (%s, 'user', %s) RETURNING id",
                (agent_id, payload.text))
            message_id = (await cur.fetchone())["id"]
    except InsufficientBalance:
        raise api_error(402, "insufficient_balance", "账户余额不足，无法执行命令") from None
    return StreamingResponse(_run_console(pool, runtime, agent, payload.text, message_id),
                             media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


async def _run_console(pool: AsyncConnectionPool, runtime: AgentRuntime, agent: dict,
                       text: str, message_id: int) -> AsyncIterator[bytes]:
    output: list[str] = []
    exit_code: int | None = None
    events = runtime.exec_stream(agent["host"], agent["container_name"],
                                 hermes_console_command(text, agent["console_session"]))
    try:
        yield _line({"type": "start", "message_id": message_id})
        await run_in_threadpool(runtime.ensure_running, agent["host"], agent["container_name"])
        async for event in iterate_in_threadpool(events):
            if isinstance(event, ExecOutput):
                output.append(event.text)
                yield _line({"type": "output", "stream": event.stream, "text": event.text})
            elif isinstance(event, ExecExit):
                exit_code = event.exit_code
        yield _line({"type": "done", "exit_code": exit_code})
    except ContainerMissing:
        output.append("[容器不存在，可能已被管理员删除]")
        yield _line({"type": "error", "message": "该智能体的容器不存在"})
    except RuntimeUnavailable:
        logger.warning("console run on %s failed", agent["container_name"], exc_info=True)
        output.append("[容器运行时不可用]")
        yield _line({"type": "error", "message": "容器运行时暂时不可用，请稍后重试"})
    finally:
        # Shielded: also runs when the browser disconnects mid-stream and this task is cancelled.
        with anyio.CancelScope(shield=True):
            try:
                await run_in_threadpool(events.close)
            except ValueError:
                pass  # the worker thread is still blocked inside the generator; it ends with its stream
            async with pool.connection() as conn:
                await conn.execute(
                    "INSERT INTO agent_messages (agent_id, role, content, exit_code) VALUES (%s, 'agent', %s, %s)",
                    (agent["id"], "".join(output), exit_code))
                await conn.execute("UPDATE agents SET busy_since = NULL WHERE id = %s", (agent["id"],))
