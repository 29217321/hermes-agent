"""Agent API: create a container-backed Hermes Agent, list the user's containers, console I/O."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone, UTC
from typing import Annotated

import anyio
from fastapi import APIRouter, BackgroundTasks, Query
from fastapi.responses import StreamingResponse
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool

from agent_runtime import (AgentRuntime, AgentSpec, ContainerMissing, ExecExit, ExecOutput, RuntimeUnavailable,
                           hermes_console_command, model_env)
from billing import InsufficientBalance, apply_ledger_entry
from config import Settings
from deps import (CurrentUser, CurrentUserDep, HostHealthDep, PoolDep, RuntimeDep, SecretBoxDep, SettingsDep,
                  api_error)
from model_config import KEEP_TOKEN, delete_model_config, load_model_config, model_summaries, save_model_config
from placement import NoCapacity, choose_host
from schemas import (AgentCreateIn, AgentListOut, AgentOut, MessageIn, MessageOut, ModelConfigIn, ModelConfigOut,
                     ModelSummary)
from secretbox import SecretBox

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agents", tags=["agents"])

PROVISION_FAILED = "容器创建失败，请稍后重试或联系管理员"
PROVISION_INTERRUPTED = "服务重启导致创建中断"
STALE_PROVISIONING = timedelta(minutes=30)
_AGENT_COLUMNS = """id, user_id, name, status, host, container_name, volume_name, container_id, image, error,
                    busy_since, created_at, updated_at, stopped_at"""


def _model_summary(summary: dict | None) -> ModelSummary | None:
    if summary is None:
        return None
    return ModelSummary(base_url=summary["base_url"], model=summary["model"], token_set=summary["token_set"],
                        token_hint=summary["api_token_hint"], updated_at=summary["updated_at"])


def _agent_out(row: dict, container_state: str | None = None, model: dict | None = None) -> AgentOut:
    return AgentOut(id=row["id"], name=row["name"], status=row["status"], container_name=row["container_name"],
                    container_id=row["container_id"], image=row["image"], error=row["error"],
                    busy=row["busy_since"] is not None, created_at=row["created_at"], updated_at=row["updated_at"],
                    stopped_at=row["stopped_at"], model=_model_summary(model), container_state=container_state)


def _spec(agent: dict) -> AgentSpec:
    return AgentSpec(agent_id=str(agent["id"]), owner_id=str(agent["user_id"]), container_name=agent["container_name"],
                     volume_name=agent["volume_name"], image=agent["image"], host=agent["host"])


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
        raise api_error(404, "agent_not_found", "Agent 不存在")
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
                                 f"Agent「{agent['name']}」创建失败退款", agent_id)


async def fail_interrupted_provisioning(pool: AsyncConnectionPool) -> None:
    """Agents left "creating" by a stopped server process never finish; fail and refund them."""
    cutoff = datetime.now(UTC) - STALE_PROVISIONING
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT id FROM agents WHERE status = 'creating' AND updated_at < %s", (cutoff,))
        stale = [row["id"] for row in await cur.fetchall()]
    for agent_id in stale:
        async with pool.connection() as conn, conn.transaction():
            await fail_agent(conn, agent_id, PROVISION_INTERRUPTED)


async def stop_terminated_containers(pool: AsyncConnectionPool, runtime: AgentRuntime) -> None:
    """Stop the containers of terminated agents that a host reboot revived (Podman 4.x keeps restart=always)."""
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT host, container_name FROM agents WHERE status = 'stopped'")
        rows = await cur.fetchall()
    by_host: dict[str, list[str]] = {}
    for row in rows:
        by_host.setdefault(row["host"], []).append(row["container_name"])
    for host, names in by_host.items():
        try:
            running = {c.name for c in await run_in_threadpool(runtime.list_managed_containers, host)
                       if c.state == "running"}
        except RuntimeUnavailable:
            logger.warning("Podman on host %s unreachable at start-up; its terminated agents were not re-checked",
                           host, exc_info=True)
            continue
        for name in names:
            if name not in running:
                continue
            logger.info("stopping %s on %s: its agent was terminated but the container is running again", name, host)
            try:
                await run_in_threadpool(runtime.stop, host, name)
            except RuntimeUnavailable:
                logger.warning("re-stopping %s failed", name, exc_info=True)


async def provision_agent(pool: AsyncConnectionPool, runtime: AgentRuntime, box: SecretBox, spec: AgentSpec) -> None:
    agent_id = uuid.UUID(spec.agent_id)
    try:
        async with pool.connection() as conn:
            env = model_env(await load_model_config(conn, box, agent_id))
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
    the container when it is created."""
    agent_id = uuid.uuid4()
    container_name = f"hermes-{user.id.hex[:8]}-{agent_id.hex[:12]}"
    try:
        async with pool.connection() as conn, conn.transaction():
            # Serialise this user's creates so the limit check cannot be raced.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"agents:{user.id}",))
            # Terminated agents no longer use CPU or memory, so they do not count toward the limit.
            cur = await conn.execute(
                "SELECT count(*) AS n FROM agents WHERE user_id = %s AND status IN ('creating', 'running')", (user.id,))
            if (await cur.fetchone())["n"] >= settings.max_agents_per_user:
                raise api_error(409, "agent_limit", f"每个账户最多可创建 {settings.max_agents_per_user} 个 Agent")
            spec = AgentSpec(agent_id=str(agent_id), owner_id=str(user.id), container_name=container_name,
                             volume_name=f"{container_name}-data", image=settings.agent_image,
                             host=await choose_host(conn, settings, health))
            cur = await conn.execute(
                f"""INSERT INTO agents (id, user_id, name, host, container_name, volume_name, image)
                    VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING {_AGENT_COLUMNS}""",
                (agent_id, user.id, payload.name, spec.host, spec.container_name, spec.volume_name, spec.image))
            row = await cur.fetchone()
            if payload.llm is not None:
                await save_model_config(conn, box, agent_id, payload.llm.base_url, payload.llm.model,
                                        payload.llm.api_token)
                summary = (await model_summaries(conn, [agent_id])).get(agent_id)
            else:
                summary = None
            if settings.agent_create_fee_cents > 0:
                await apply_ledger_entry(conn, user.id, -settings.agent_create_fee_cents, "agent_create",
                                         f"创建 Agent「{payload.name}」", agent_id)
    except InsufficientBalance:
        raise api_error(402, "insufficient_balance", "账户余额不足，无法创建 Agent") from None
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


@router.post("/{agent_id}/stop")
async def stop_agent(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep, runtime: RuntimeDep) -> AgentOut:
    """Terminate the agent: stop its container for good. The data volume and transcript are kept."""
    await _owned_agent(pool, user, agent_id)
    # Marked first, so no new console command can start while the container is being stopped.
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"""UPDATE agents SET status = 'stopped', stopped_at = now(), updated_at = now()
                 WHERE id = %s AND status = 'running' RETURNING {_AGENT_COLUMNS}""", (agent_id,))
        marked = await cur.fetchone()
    if marked is None:
        agent = await _owned_agent(pool, user, agent_id)
        if agent["status"] == "stopped":
            return _agent_out(agent)
        raise api_error(409, "agent_not_ready", "Agent 尚未创建完成，暂时不能终止")
    try:
        await run_in_threadpool(runtime.stop, marked["host"], marked["container_name"])
    except ContainerMissing:
        pass  # already removed outside the platform: nothing left to stop
    except RuntimeUnavailable:
        logger.warning("stopping %s failed", marked["container_name"], exc_info=True)
        async with pool.connection() as conn:
            await conn.execute(
                """UPDATE agents SET status = 'running', stopped_at = NULL, updated_at = now()
                    WHERE id = %s AND status = 'stopped'""", (agent_id,))
        raise api_error(503, "runtime_unavailable", "容器运行时暂时不可用，Agent 未被终止，请稍后重试") from None
    return _agent_out(marked)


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


async def _change_model_config(pool: AsyncConnectionPool, runtime: AgentRuntime, box: SecretBox, settings: Settings,
                               user: CurrentUser, agent_id: uuid.UUID, change) -> ModelConfigOut:
    """Run ``change(conn)`` and restart the agent's container with the result, holding the console lock
    so no command runs inside a container that is being replaced."""
    agent = await _owned_agent(pool, user, agent_id)
    if agent["status"] == "stopped":
        raise api_error(409, "agent_stopped", "该 Agent 已终止，不能修改模型配置")
    if agent["status"] != "running":
        raise api_error(409, "agent_not_ready", "Agent 尚未创建完成，请稍后再配置")
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            """UPDATE agents SET busy_since = now()
                WHERE id = %s AND status = 'running' AND (busy_since IS NULL OR busy_since < %s) RETURNING id""",
            (agent_id, _busy_cutoff(settings)))
        if await cur.fetchone() is None:
            raise api_error(409, "agent_busy", "Agent 正在执行命令，请稍后再修改配置")
        await change(conn)
    try:
        async with pool.connection() as conn:
            env = model_env(await load_model_config(conn, box, agent_id))
        container_id = await run_in_threadpool(runtime.replace, _spec(agent), env)
    except RuntimeUnavailable:
        logger.warning("applying the model configuration of %s failed", agent["container_name"], exc_info=True)
        return await _model_config_out(pool, agent_id, applied=False,
                                       apply_error="配置已保存，但重启容器失败，配置尚未生效。请稍后重新保存。")
    else:
        async with pool.connection() as conn:
            await conn.execute("UPDATE agents SET container_id = %s, updated_at = now() WHERE id = %s",
                               (container_id, agent_id))
    finally:
        with anyio.CancelScope(shield=True):
            async with pool.connection() as conn:
                await conn.execute("UPDATE agents SET busy_since = NULL WHERE id = %s", (agent_id,))
    return await _model_config_out(pool, agent_id)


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


def _line(event: dict) -> bytes:
    return (json.dumps(event, ensure_ascii=False) + "\n").encode()


@router.post("/{agent_id}/messages")
async def send_message(agent_id: uuid.UUID, payload: MessageIn, user: CurrentUserDep, settings: SettingsDep,
                       pool: PoolDep, runtime: RuntimeDep) -> StreamingResponse:
    """Run one console input through the agent. The response is NDJSON, one event per line:
    ``start`` → ``output`` (``stream``, ``text``)* → ``done`` (``exit_code``) or ``error`` (``message``)."""
    agent = await _owned_agent(pool, user, agent_id)
    if agent["status"] == "stopped":
        raise api_error(409, "agent_stopped", "该 Agent 已终止，无法执行命令")
    if agent["status"] != "running":
        raise api_error(409, "agent_not_ready", "Agent 尚未就绪，无法执行命令")
    busy_cutoff = _busy_cutoff(settings)
    try:
        async with pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                """UPDATE agents SET busy_since = now()
                    WHERE id = %s AND status = 'running' AND (busy_since IS NULL OR busy_since < %s)
                RETURNING id""",
                (agent_id, busy_cutoff))
            if await cur.fetchone() is None:
                raise api_error(409, "agent_busy", "Agent 正在执行上一条命令或已终止，请刷新后重试")
            if settings.agent_message_fee_cents > 0:
                await apply_ledger_entry(conn, user.id, -settings.agent_message_fee_cents, "agent_message",
                                         f"Agent「{agent['name']}」执行命令", agent_id)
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
    events = runtime.exec_stream(agent["host"], agent["container_name"], hermes_console_command(text))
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
        yield _line({"type": "error", "message": "该 Agent 的容器不存在"})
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
