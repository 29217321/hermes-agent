"""Agent API: one Hermes profile per agent in its user's container; lifecycle, configuration, console I/O.

A user's first agent creates the user's container (``user_containers``); every agent is a profile in it
(agent_runtime). Configuration changes are written into the agent's profile inside the running container:
the user's other agents keep running untouched.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated

import anyio
import psycopg
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool

import agent_settings
import connectors
import policy
from agent_runtime import (AgentRuntime, ContainerMissing, ContainerSpec, ExecExit, ExecOutput, ProfileError,
                           RuntimeUnavailable, container_data_dir, hermes_console_command, profile_name)
from agent_settings import SettingsError, load_agent_settings, save_agent_settings, settings_env
from billing import InsufficientBalance, apply_ledger_entry
from deps import (CurrentUser, CurrentUserDep, HostHealthDep, PoolDep, RuntimeDep, SecretBoxDep, SettingsDep,
                  TerminalsDep,
                  api_error)
from placement import ACTIVE_STATUSES, NoCapacity, check_host_room, choose_host
from schemas import (AgentCreateIn, AgentDeleteIn, AgentListOut, AgentOut, AgentSettingsIn, AgentSettingsOut,
                     MessageIn, MessageOut, ModelSelection, SettingsSchemaOut)
from security import new_opaque_token, token_digest

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agents", tags=["agents"])

PROVISION_FAILED = "智能体创建失败，请稍后重试或联系管理员"
PROVISION_INTERRUPTED = "服务重启导致创建中断"
STALE_PROVISIONING = timedelta(minutes=30)
# An agent row with its user's container (NULL columns while the user has none).
AGENT_SELECT = """SELECT a.id, a.user_id, a.name, a.status, a.profile, a.error, a.busy_since, a.created_at,
                         a.updated_at, a.paused_at, a.console_session,
                         c.id AS container_row, c.host, c.container_name, c.container_id, c.image, c.data_dir,
                         a.selected_model_id, m.id AS effective_model_id, d.policy,
                         (m.attributes->>'name') || ' ' || (m.attributes->>'version') AS model_name,
                         m.attributes AS capabilities, COALESCE(d.config_version,0) AS config_version
                    FROM agents a LEFT JOIN user_containers c ON c.user_id = a.user_id
                    LEFT JOIN platform_defaults d ON d.singleton
                    LEFT JOIN platform_models m ON m.id=COALESCE(a.selected_model_id,d.default_model_id) AND m.enabled"""
# Counted against MAX_AGENTS_PER_USER: a paused agent keeps its profile, so it holds its slot.
_HELD_STATUSES = ("creating", "running", "paused")
# One container operation per user at a time in this process (two agents created at once share one container).
_user_locks: dict[uuid.UUID, asyncio.Lock] = {}


def _user_lock(user_id: uuid.UUID) -> asyncio.Lock:
    return _user_locks.setdefault(user_id, asyncio.Lock())


async def _lock_user_rows(conn: AsyncConnection, user_id: uuid.UUID) -> None:
    """Transaction-scoped lock on one user's agents and container record, across server processes."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"agents:{user_id}",))


@asynccontextmanager
async def _user_guard(pool: AsyncConnectionPool, user_id: uuid.UUID) -> AsyncIterator[AsyncConnection]:
    """A transaction holding the user's lock for a whole Podman operation on the user's container, so that
    whether the container is still needed is decided and acted on as one step. Never nest two of them."""
    async with _user_lock(user_id), pool.connection() as conn, conn.transaction():
        await _lock_user_rows(conn, user_id)
        yield conn


async def _stop_if_idle(conn: AsyncConnection, runtime: AgentRuntime, user_id: uuid.UUID, host: str | None,
                        container_name: str | None) -> None:
    """Inside ``_user_guard``: stop the user's container when none of the user's agents needs it."""
    if container_name and not await _has_active_agents(conn, user_id):
        try:
            await run_in_threadpool(runtime.pause, host, container_name)
        except ContainerMissing:
            pass  # nothing to stop


def _agent_out(row: dict, container_state: str | None = None) -> AgentOut:
    return AgentOut(id=row["id"], name=row["name"], status=row["status"], profile=row["profile"],
                    container_name=row["container_name"] or "", container_id=row["container_id"],
                    image=row["image"] or "", error=row["error"], busy=row["busy_since"] is not None,
                    created_at=row["created_at"], updated_at=row["updated_at"], paused_at=row["paused_at"],
                    console_session=row["console_session"],
                    selected_model_id=row["selected_model_id"], model_name=row["model_name"],
                    container_state=container_state)


def _valid_settings(settings: dict, soul: str | None) -> tuple[dict, str | None]:
    try:
        return agent_settings.validate(settings, soul)
    except SettingsError as exc:
        # Same shape as the app's request-validation errors.
        raise HTTPException(status_code=422, detail={"code": "invalid_setting", "message": str(exc),
                                                     "fields": [exc.field]}) from None


_RELAY_RENEW_WINDOW = timedelta(minutes=5)


async def _ensure_relay_token(conn: AsyncConnection, runtime: AgentRuntime, agent: dict) -> None:
    """Called under the user's transaction lock. A failed delivery must not retire the previous token."""
    if not agent["effective_model_id"]:
        await conn.execute("DELETE FROM agent_relay_tokens WHERE agent_id=%s", (agent["id"],))
        return
    current = await conn.execute("""SELECT 1 FROM agent_relay_tokens WHERE agent_id=%s AND host=%s
                                    AND expires_at > clock_timestamp() + %s LIMIT 1""",
                                 (agent["id"], agent["host"], _RELAY_RENEW_WINDOW))
    if await current.fetchone():
        return
    token = "tg-" + new_opaque_token()
    expires = datetime.now(UTC) + timedelta(minutes=30)
    await run_in_threadpool(runtime.publish_relay_token, container_spec(agent), agent["profile"],
                            token, int(expires.timestamp()))
    await conn.execute("DELETE FROM agent_relay_tokens WHERE agent_id=%s AND host<>%s",
                       (agent["id"], agent["host"]))
    await conn.execute("""INSERT INTO agent_relay_tokens (digest,agent_id,host,expires_at)
                          VALUES (%s,%s,%s,%s)""", (token_digest(token), agent["id"], agent["host"], expires))


async def renew_relay_tokens(pool: AsyncConnectionPool, runtime: AgentRuntime) -> None:
    async with pool.connection() as conn:
        await conn.execute("DELETE FROM agent_relay_tokens WHERE expires_at <= now()")
        due = await (await conn.execute("""
            SELECT a.id,a.user_id FROM agents a
            JOIN users u ON u.id=a.user_id AND u.status='active'
            JOIN user_containers c ON c.user_id=a.user_id
            CROSS JOIN platform_defaults d
            JOIN platform_models m ON m.enabled AND m.id=COALESCE(a.selected_model_id,d.default_model_id)
            WHERE a.status='running' AND NOT EXISTS (
                SELECT 1 FROM agent_relay_tokens t WHERE t.agent_id=a.id AND t.host=c.host
                AND t.expires_at > now() + %s)
            """, (_RELAY_RENEW_WINDOW,))).fetchall()
    for row in due:
        try:
            async with _user_guard(pool, row["user_id"]) as conn:
                agent = await load_agent(conn, row["id"])
                if agent and agent["status"] == "running":
                    await _ensure_relay_token(conn, runtime, agent)
        except (RuntimeUnavailable, ValueError, psycopg.Error) as exc:
            logger.warning("Relay credential delivery failed for agent %s (%s); will retry",
                           row["id"], type(exc).__name__)


async def rotate_relay_tokens(pool: AsyncConnectionPool, runtime: AgentRuntime) -> None:
    while True:
        try:
            await renew_relay_tokens(pool, runtime)
        except psycopg.Error as exc:
            logger.warning("Relay renewal query failed (%s); will retry", type(exc).__name__)
        await asyncio.sleep(60)


async def _write_profile(conn: AsyncConnection, runtime: AgentRuntime, agent: dict) -> None:
    """Serialize the version snapshot and the actual write against publication's pending marker."""
    agent_id = agent["id"]
    await conn.execute("SELECT id FROM agents WHERE id=%s FOR UPDATE", (agent_id,))
    agent = await load_agent(conn, agent_id)
    selected = agent["effective_model_id"]
    values, soul = await load_agent_settings(conn, agent_id)
    defaults = agent["policy"]
    if defaults:
        values.setdefault("timezone", defaults["timezone"])
        cap = defaults["max_turns"]
        values["agent.max_turns"] = min(cap, values.get("agent.max_turns", cap))
        disabled = set(defaults["disabled_toolsets"]) | set(values.get("agent.disabled_toolsets", []))
        if disabled:
            values["agent.disabled_toolsets"] = sorted(disabled)
        if not (agent["capabilities"] or {}).get("supports_reasoning"):
            values.pop("agent.reasoning_effort", None)
    env = settings_env(values, soul)
    await _ensure_relay_token(conn, runtime, agent)
    if selected:
        env["MUM_MODEL_NAME"] = policy.alias(selected)
    if defaults:
        env["MUM_POLICY_VERSION"] = str(agent["config_version"])
    # Hermes checks the raw profile (not Managed Scope) for an explicit, current answer.
    settings = ["telemetry.shared_metrics.enabled=false", "telemetry.shared_metrics.send=false",
                "telemetry.shared_metrics.offer_version=2"]
    # Hermes discovers skills from the raw profile, without the managed overlay.
    if defaults and defaults.get("disabled_skills"):
        settings.append("skills.disabled=" + json.dumps(defaults["disabled_skills"]))
    if selected:
        settings.append("model.supports_vision=" + str(agent["capabilities"]["supports_vision"]).lower())
    if env.get("MUM_CONFIG_SET"):
        settings.append(env["MUM_CONFIG_SET"])
    env["MUM_CONFIG_SET"] = "\n".join(settings)
    await run_in_threadpool(runtime.configure_profile, agent["host"], agent["container_name"], agent["profile"], env)
    await conn.execute("""UPDATE agents SET applied_config_version=%s, config_sync_status='applied',
                          config_sync_at=clock_timestamp(), config_sync_error=NULL WHERE id=%s""",
                       (agent["config_version"], agent_id))


async def _sync_failed(conn: AsyncConnection, agent_id: uuid.UUID, exc: Exception) -> None:
    # Podman stderr may contain user-supplied data. Only persist a safe category.
    reason = "智能体配置写入失败" if isinstance(exc, ProfileError) else "安全运行环境不可用"
    if isinstance(exc, ValueError):
        reason = "配置读取或解密失败"
    await conn.execute("""UPDATE agents SET config_sync_status='failed', config_sync_at=clock_timestamp(),
                          config_sync_error=%s WHERE id=%s""", (reason, agent_id))


async def has_model(conn: AsyncConnection, agent_id: uuid.UUID) -> bool:
    """Without a model Hermes' chat would start its setup wizard, which edits the configuration."""
    row = await load_agent(conn, agent_id)
    return bool(row and row["effective_model_id"])


def container_spec(row: dict) -> ContainerSpec:
    return ContainerSpec(container_id=str(row["container_row"]), owner_id=str(row["user_id"]),
                         container_name=row["container_name"], image=row["image"], host=row["host"],
                         data_dir=row["data_dir"], policy=policy.runtime_policy(row))


async def _check_selection(conn: AsyncConnection, selected: uuid.UUID | None) -> None:
    if selected is not None:
        cur = await conn.execute("SELECT id FROM platform_models WHERE id=%s AND enabled FOR SHARE", (selected,))
        if not await cur.fetchone():
            raise api_error(422, "model_unavailable", "请选择已启用的模型")


async def _check_cap(conn: AsyncConnection, values: dict) -> None:
    if "agent.max_turns" in values:
        row = await (await conn.execute("SELECT policy FROM platform_defaults")).fetchone()
        if row and values["agent.max_turns"] > row["policy"]["max_turns"]:
            raise api_error(422, "turn_limit", "任务轮数超过平台上限")


async def load_agent(conn: AsyncConnection, agent_id: uuid.UUID, user_id: uuid.UUID | None = None) -> dict | None:
    if user_id is None:
        cur = await conn.execute(f"{AGENT_SELECT} WHERE a.id = %s", (agent_id,))
    else:
        cur = await conn.execute(f"{AGENT_SELECT} WHERE a.id = %s AND a.user_id = %s", (agent_id, user_id))
    return await cur.fetchone()


async def _owned_agent(pool: AsyncConnectionPool, user: CurrentUser, agent_id: uuid.UUID) -> dict:
    """The agent row if it belongs to ``user``; 404 otherwise (never reveals other users' agents)."""
    async with pool.connection() as conn:
        row = await load_agent(conn, agent_id, user.id)
    if row is None:
        raise api_error(404, "agent_not_found", "智能体不存在")
    return row


async def _has_active_agents(conn: AsyncConnection, user_id: uuid.UUID, *, besides: uuid.UUID | None = None) -> bool:
    cur = await conn.execute(
        "SELECT 1 FROM agents WHERE user_id = %s AND id IS DISTINCT FROM %s AND status = ANY(%s) LIMIT 1",
        (user_id, besides, list(ACTIVE_STATUSES)))
    return await cur.fetchone() is not None


async def fail_agent(conn: AsyncConnection, agent_id: uuid.UUID, error: str) -> None:
    """Mark a still-creating agent failed and refund what its creation was charged."""
    cur = await conn.execute(
        """UPDATE agents SET status = 'failed', error = %s, updated_at = now(), config_sync_status='failed',
                          config_sync_at=clock_timestamp(), config_sync_error='智能体创建失败'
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
    """Stop the containers of users with no running agent that a host reboot revived (Podman 4.x keeps
    restart=always)."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """SELECT c.user_id, c.host, c.container_name FROM user_containers c
                WHERE NOT EXISTS (SELECT 1 FROM agents a WHERE a.user_id = c.user_id AND a.status = ANY(%s))""",
            (list(ACTIVE_STATUSES),))
        rows = await cur.fetchall()
    by_host: dict[str, list[dict]] = {}
    for row in rows:
        by_host.setdefault(row["host"], []).append(row)
    for host, candidates in by_host.items():
        try:
            running = {c.name for c in await run_in_threadpool(runtime.list_managed_containers, host)
                       if c.state == "running"}
        except RuntimeUnavailable:
            logger.warning("Podman on host %s unreachable at start-up; its idle containers were not re-checked",
                           host, exc_info=True)
            continue
        for row in candidates:
            if row["container_name"] not in running:
                continue
            logger.info("stopping %s on %s unless one of its agents runs again", row["container_name"], host)
            try:
                async with _user_guard(pool, row["user_id"]) as conn:
                    await _stop_if_idle(conn, runtime, row["user_id"], host, row["container_name"])
            except RuntimeUnavailable:
                logger.warning("re-stopping %s failed", row["container_name"], exc_info=True)


async def finish_interrupted_deletes(pool: AsyncConnectionPool, runtime: AgentRuntime) -> None:
    """Agents left "deleting" by a stopped server process: remove what is left of them."""
    async with pool.connection() as conn:
        cur = await conn.execute(f"{AGENT_SELECT} WHERE a.status = 'deleting'")
        rows = await cur.fetchall()
    for row in rows:
        try:
            await _remove_agent(pool, runtime, row)
        except RuntimeUnavailable:
            logger.warning("finishing the delete of agent %s failed; retried at the next start", row["id"],
                           exc_info=True)


async def provision_agent(pool: AsyncConnectionPool, runtime: AgentRuntime, agent_id: uuid.UUID) -> None:
    """Start the user's container if needed, then create and configure the agent's profile in it."""
    async with pool.connection() as conn:
        row = await load_agent(conn, agent_id)
    if row is None:
        logger.warning("Agent %s disappeared before provisioning", agent_id)
        return
    note = None
    async with _user_guard(pool, row["user_id"]) as conn:
        try:
            row = await load_agent(conn, agent_id)
            if row is None:
                logger.warning("Agent %s disappeared during provisioning", agent_id)
                return
            container_id = await run_in_threadpool(runtime.ensure_container, container_spec(row))
            try:
                await _write_profile(conn, runtime, row)
            except ProfileError as exc:
                if not exc.created:
                    raise
                await _sync_failed(conn, agent_id, exc)
                logger.warning("agent %s: some settings were not applied: %s", agent_id, exc)
                note = "部分设置未能应用，可在“模型配置”中重新保存"
        except Exception:
            logger.exception("provisioning agent %s (%s in %s) failed", agent_id, row["profile"], row["container_name"])
            await fail_agent(conn, agent_id, PROVISION_FAILED)
            try:
                await _stop_if_idle(conn, runtime, row["user_id"], row["host"], row["container_name"])
            except RuntimeUnavailable:
                logger.warning("stopping %s after a failed provisioning failed", row["container_name"], exc_info=True)
            return
        await conn.execute("UPDATE user_containers SET container_id = %s, updated_at = now() WHERE id = %s",
                           (container_id, row["container_row"]))
        await conn.execute(
            """UPDATE agents SET status = 'running', error = %s, updated_at = now()
                WHERE id = %s AND status = 'creating'""", (note, agent_id))


@router.post("", status_code=202)
async def create_agent(payload: AgentCreateIn, background: BackgroundTasks, user: CurrentUserDep,
                       settings: SettingsDep, pool: PoolDep, runtime: RuntimeDep,
                       health: HostHealthDep) -> AgentOut:
    """Charge the creation fee and start provisioning the agent's profile in the user's container (created,
    with its host, for the user's first agent); poll ``GET /api/agents/{id}`` until ``running``. An optional
    model selection, settings and identity are stored and written into the profile."""
    agent_id = uuid.uuid4()
    # Store only user overrides, so inherited fields follow subsequent administrator changes.
    initial_settings, initial_soul = _valid_settings(payload.settings, payload.soul)
    try:
        async with pool.connection() as conn, conn.transaction():
            # Serialise this user's creates so the limit check and the container record cannot be raced.
            await _lock_user_rows(conn, user.id)
            await _check_selection(conn, payload.selected_model_id)
            await _check_cap(conn, initial_settings)
            cur = await conn.execute("SELECT count(*) AS n FROM agents WHERE user_id = %s AND status = ANY(%s)",
                                     (user.id, list(_HELD_STATUSES)))
            if (await cur.fetchone())["n"] >= settings.max_agents_per_user:
                raise api_error(409, "agent_limit", f"每个账户最多保留 {settings.max_agents_per_user} 个智能体"
                                "（含已暂停的），请先删除不再需要的智能体")
            cur = await conn.execute("SELECT host FROM user_containers WHERE user_id = %s", (user.id,))
            container = await cur.fetchone()
            if container is None:
                host = await choose_host(conn, settings, health)
                row_id = uuid.uuid4()
                await conn.execute(
                    """INSERT INTO user_containers (id, user_id, host, container_name, data_dir, image)
                       VALUES (%s, %s, %s, %s, %s, %s)""",
                    (row_id, user.id, host, f"hermes-{user.id.hex[:8]}-{row_id.hex[:8]}",
                     container_data_dir(settings.data_root(host), str(user.id), str(row_id)),
                     settings.container_image()))
            else:
                await check_host_room(conn, settings, container["host"], user.id)
            await conn.execute("""INSERT INTO agents (id,user_id,name,profile,selected_model_id)
                                  VALUES (%s,%s,%s,%s,%s)""",
                               (agent_id, user.id, payload.name, profile_name(agent_id), payload.selected_model_id))
            await save_agent_settings(conn, agent_id, initial_settings, initial_soul)
            if settings.agent_create_fee_cents > 0:
                await apply_ledger_entry(conn, user.id, -settings.agent_create_fee_cents, "agent_create",
                                         f"创建智能体「{payload.name}」", agent_id)
            row = await load_agent(conn, agent_id)
    except InsufficientBalance:
        raise api_error(402, "insufficient_balance", "账户余额不足，无法创建智能体") from None
    except NoCapacity:
        raise api_error(503, "no_capacity", "平台暂时没有可用的运行资源，未扣费。请稍后再试或联系管理员") from None
    background.add_task(provision_agent, pool, runtime, agent_id)
    return _agent_out(row)


@router.get("")
async def list_agents(user: CurrentUserDep, pool: PoolDep, runtime: RuntimeDep) -> AgentListOut:
    """The user's agents with the live state of the user's container (one per user); an unreachable host
    shows no live state and ``runtime_available`` is false."""
    async with pool.connection() as conn:
        cur = await conn.execute(f"{AGENT_SELECT} WHERE a.user_id = %s ORDER BY a.created_at DESC", (user.id,))
        rows = await cur.fetchall()
    container = next((row for row in rows if row["container_name"]), None)
    state: str | None = None
    available = True
    if container is not None:
        try:
            listed = await run_in_threadpool(runtime.list_containers, container["host"], str(user.id))
        except RuntimeUnavailable:
            logger.warning("listing the container of %s on host %s failed", user.id, container["host"], exc_info=True)
            available = False
        else:
            state = next((c.state for c in listed if c.name == container["container_name"]), "missing")

    def live_state(row: dict) -> str | None:
        if state == "missing" and row["status"] != "running":
            return None
        return state

    items = [_agent_out(row, live_state(row)) for row in rows]
    return AgentListOut(items=items, runtime_available=available)


@router.get("/settings-schema")
async def settings_schema(_: CurrentUserDep, pool: PoolDep) -> SettingsSchemaOut:
    """The Hermes settings a user may change (PUT /api/agents/{id}/settings), with types, bounds and labels."""
    async with pool.connection() as conn:
        row = await (await conn.execute("SELECT policy FROM platform_defaults")).fetchone()
    fields = agent_settings.schema()
    for field in fields:
        if row and field["key"] == "agent.max_turns":
            field["maximum"] = row["policy"]["max_turns"]
    return SettingsSchemaOut(fields=fields, soul_max_chars=agent_settings.SOUL_MAX_CHARS)


@router.get("/{agent_id}")
async def get_agent(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep) -> AgentOut:
    agent = await _owned_agent(pool, user, agent_id)
    return _agent_out(agent)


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
async def pause_agent(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep, runtime: RuntimeDep,
                      terminals: TerminalsDep) -> AgentOut:
    """Pause the agent: its console closes, the gateway stops serving its profile (its running turn and cron
    jobs stop) and the profile is kept as it is. The user's container stops when none of the user's agents is
    running any more."""
    await _owned_agent(pool, user, agent_id)
    try:
        async with _user_guard(pool, user.id) as conn:
            cur = await conn.execute(
                """UPDATE agents SET status = 'paused', paused_at = now(), updated_at = now()
                    WHERE id = %s AND status = 'running' RETURNING id""", (agent_id,))
            marked = await cur.fetchone() is not None
            agent = await load_agent(conn, agent_id)
            if marked:
                await conn.execute("DELETE FROM agent_relay_tokens WHERE agent_id=%s", (agent_id,))
            if marked and agent["container_name"]:
                try:
                    try:
                        await run_in_threadpool(runtime.park_profile, agent["host"], agent["container_name"],
                                                agent["profile"])
                    except ProfileError:
                        logger.warning("parking %s in %s failed", agent["profile"], agent["container_name"],
                                       exc_info=True)
                    await _stop_if_idle(conn, runtime, user.id, agent["host"], agent["container_name"])
                except ContainerMissing:
                    pass  # removed outside the platform; resuming recreates it on the same data
    except RuntimeUnavailable:
        logger.warning("pausing agent %s failed", agent_id, exc_info=True)
        raise api_error(503, "runtime_unavailable", "智能体运行环境暂时不可用，智能体未暂停，请稍后重试") from None
    if not marked:
        if agent["status"] == "paused":
            return _agent_out(agent)
        raise api_error(409, "agent_not_ready", "只有运行中的智能体可以暂停")
    await terminals.stop(agent_id, "智能体已暂停")
    return _agent_out(agent)


@router.post("/{agent_id}/resume")
async def resume_agent(agent_id: uuid.UUID, user: CurrentUserDep, settings: SettingsDep, pool: PoolDep,
                       runtime: RuntimeDep, box: SecretBoxDep) -> AgentOut:
    """Resume a paused agent: the user's container is started again (recreated on the same data if it was
    removed outside the platform) and the agent's saved settings are written into its profile again."""
    agent = await _owned_agent(pool, user, agent_id)
    if agent["status"] == "running":
        return _agent_out(agent)
    if agent["status"] != "paused":
        raise api_error(409, "agent_not_paused", "只有已暂停的智能体可以恢复")
    try:
        async with _user_guard(pool, user.id) as conn:
            await check_host_room(conn, settings, agent["host"], user.id)
            cur = await conn.execute(
                """UPDATE agents SET status = 'running', paused_at = NULL, updated_at = now()
                    WHERE id = %s AND status = 'paused' RETURNING id""", (agent_id,))
            marked = await cur.fetchone() is not None
            if marked:
                agent = await load_agent(conn, agent_id)
                if agent is None:
                    raise RuntimeUnavailable("Agent disappeared during resume")
                await run_in_threadpool(runtime.ensure_container, container_spec(agent))
                # Serves the parked profile again, with settings and connectors saved while it was paused.
                stored = await connectors.load_all(conn, box, agent_id)
                try:
                    await _write_profile(conn, runtime, agent)
                except ProfileError as exc:
                    await _sync_failed(conn, agent_id, exc)
                    logger.warning("re-applying profile %s failed", agent_id, exc_info=True)
                try:
                    await run_in_threadpool(runtime.write_connectors, agent["host"], agent["container_name"],
                                            agent["profile"], *connectors.profile_files(agent["profile"], stored), [])
                except ProfileError:
                    logger.warning("re-applying the connectors of %s in %s failed", agent["profile"],
                                   agent["container_name"], exc_info=True)
    except NoCapacity:
        raise api_error(503, "no_capacity", "该智能体所在主机的资源已满，请稍后再试或联系管理员") from None
    except RuntimeUnavailable:
        logger.warning("resuming %s failed", agent["container_name"], exc_info=True)
        raise api_error(503, "runtime_unavailable", "智能体运行环境暂时不可用，智能体未恢复，请稍后重试") from None
    if not marked:
        raise api_error(409, "agent_not_paused", "智能体状态已变化，请刷新后重试")
    return _agent_out(await _owned_agent(pool, user, agent_id))


async def _remove_agent(pool: AsyncConnectionPool, runtime: AgentRuntime, agent: dict) -> None:
    """Remove a ``deleting`` agent's profile, or the user's whole container and data when it is the user's
    last agent, then the agent's row (and the container's). All under the user's lock: a create, resume or
    another delete of the same user waits, so the container is never removed while an agent needs it.
    Raises RuntimeUnavailable leaving the rows as they are (a restart retries the delete)."""
    user_id = agent["user_id"]
    async with _user_guard(pool, user_id) as conn:
        agent = await load_agent(conn, agent["id"])
        if agent is None:
            return
        cur = await conn.execute("SELECT 1 FROM agents WHERE user_id = %s AND id <> %s LIMIT 1", (user_id, agent["id"]))
        last = await cur.fetchone() is None
        if agent["container_name"]:
            try:
                if last:
                    await run_in_threadpool(runtime.remove_container, container_spec(agent))
                else:
                    await run_in_threadpool(runtime.ensure_container, container_spec(agent))
                    await run_in_threadpool(runtime.delete_profile, agent["host"], agent["container_name"],
                                            agent["profile"])
            except ProfileError as exc:
                raise RuntimeUnavailable(str(exc)) from exc
            if last:
                await conn.execute("DELETE FROM user_containers WHERE id = %s", (agent["container_row"],))
        await conn.execute("DELETE FROM agents WHERE id = %s", (agent["id"],))
        if not last:
            try:
                await _stop_if_idle(conn, runtime, user_id, agent["host"], agent["container_name"])
            except RuntimeUnavailable:
                logger.info("stopping the idle container %s failed", agent["container_name"], exc_info=True)

@router.delete("/{agent_id}", status_code=204)
async def delete_agent(agent_id: uuid.UUID, payload: AgentDeleteIn, user: CurrentUserDep, pool: PoolDep,
                       runtime: RuntimeDep, terminals: TerminalsDep) -> Response:
    """Delete the agent with its Hermes profile (memories, skills, sessions, settings) and its transcript.
    Deleting the user's last agent also removes the user's container and data directory. Irreversible: the
    body must repeat the agent's name. Charges already made are not refunded; billing records stay."""
    agent = await _owned_agent(pool, user, agent_id)
    if payload.confirm_name != agent["name"]:
        raise api_error(400, "confirm_name_mismatch", "输入的名称与智能体名称不一致，未删除")
    async with pool.connection() as conn:
        cur = await conn.execute(
            """UPDATE agents SET status = 'deleting', updated_at = now()
                WHERE id = %s AND status IN ('running', 'paused', 'failed') RETURNING id""", (agent_id,))
        marked = await cur.fetchone() is not None
    if not marked:
        raise api_error(409, "agent_not_ready", "智能体正在创建或删除中，请稍后再试")
    await terminals.stop(agent_id, "智能体已删除")
    try:
        await _remove_agent(pool, runtime, agent)
    except RuntimeUnavailable:
        logger.warning("deleting agent %s failed", agent_id, exc_info=True)
        async with pool.connection() as conn:
            await conn.execute("UPDATE agents SET status = %s, updated_at = now() WHERE id = %s AND status = 'deleting'",
                               (agent["status"], agent_id))
        raise api_error(503, "runtime_unavailable", "智能体运行环境暂时不可用，智能体未被删除，请稍后重试") from None
    return Response(status_code=204)


async def _next_console_session(conn: AsyncConnection, agent_id: uuid.UUID) -> None:
    # The console continues its Hermes session by title (agent_runtime.console_session_title): a new title, a new session.
    await conn.execute("UPDATE agents SET console_session = console_session + 1, updated_at = now() WHERE id = %s",
                       (agent_id,))


async def apply_running_profile(pool, runtime, user_id: uuid.UUID, agent_id: uuid.UUID) -> bool:
    failure = None
    async with _user_guard(pool, user_id) as conn:
        agent = await load_agent(conn, agent_id, user_id)
        if not agent or agent["status"] != "running":
            return False
        try:
            await run_in_threadpool(runtime.ensure_running, agent["host"], agent["container_name"])
            await _write_profile(conn, runtime, agent)
        except (RuntimeUnavailable, ProfileError, ValueError) as exc:
            await _sync_failed(conn, agent_id, exc)
            failure = exc
    # Commit the failure marker before propagating the runtime error.
    if failure is not None:
        raise failure
    return True


async def _reconfigure(pool: AsyncConnectionPool, runtime: AgentRuntime, user: CurrentUser,
                       agent_id: uuid.UUID, change) -> str | None:
    """Run ``change(conn)``, then write the result into the agent's profile in the running container (no
    restart: the user's other agents are not touched). Returns why it was saved but not applied."""
    agent = await _owned_agent(pool, user, agent_id)
    if agent["status"] == "paused":
        raise api_error(409, "agent_paused", "该智能体已暂停，请先恢复再修改配置")
    if agent["status"] != "running":
        raise api_error(409, "agent_not_ready", "智能体尚未创建完成，请稍后再配置")
    async with pool.connection() as conn, conn.transaction():
        await change(conn)
        await conn.execute("UPDATE agents SET config_sync_status='pending', config_sync_error=NULL WHERE id=%s",
                           (agent_id,))
    try:
        if not await apply_running_profile(pool, runtime, user.id, agent_id):
            return "配置已保存，智能体恢复运行后生效。"
    except ProfileError:
        logger.warning("configuring profile %s in %s failed", agent["profile"], agent["container_name"])
        return "配置已保存，但部分设置未能写入智能体，请重试。"
    except RuntimeUnavailable:
        logger.warning("configuring profile %s in %s failed", agent["profile"], agent["container_name"], exc_info=True)
        return "配置已保存，但智能体运行环境暂时不可用，配置尚未生效。请稍后重新保存。"
    except ValueError:
        logger.warning("Cannot read configuration for agent %s", agent_id)
        return "配置已保存，但读取或解密配置失败，请联系管理员。"
    return None


@router.put("/{agent_id}/model")
async def select_model(agent_id: uuid.UUID, payload: ModelSelection, user: CurrentUserDep, pool: PoolDep,
                       runtime: RuntimeDep, terminals: TerminalsDep):
    async def change(conn) -> None:
        await _check_selection(conn, payload.selected_model_id)
        await conn.execute("UPDATE agents SET selected_model_id=%s WHERE id=%s", (payload.selected_model_id, agent_id))
        await _next_console_session(conn, agent_id)

    apply_error = await _reconfigure(pool, runtime, user, agent_id, change)
    await terminals.stop(agent_id, "模型配置已更改", restart=True)
    return {"applied": apply_error is None, "apply_error": apply_error}


async def _settings_out(pool: AsyncConnectionPool, agent_id: uuid.UUID, apply_error: str | None = None
                        ) -> AgentSettingsOut:
    async with pool.connection() as conn:
        row = await agent_settings.load_settings_row(conn, agent_id)
        cur = await conn.execute("SELECT console_session FROM agents WHERE id = %s", (agent_id,))
        generation = (await cur.fetchone())["console_session"]
    return AgentSettingsOut(settings=row["settings"] if row else {}, soul=row["soul"] if row else None,
                            updated_at=row["updated_at"] if row else None, console_session=generation,
                            applied=apply_error is None, apply_error=apply_error)


@router.get("/{agent_id}/settings")
async def get_agent_settings(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep) -> AgentSettingsOut:
    """The Hermes settings and identity (SOUL.md) this platform manages for the agent."""
    await _owned_agent(pool, user, agent_id)
    return await _settings_out(pool, agent_id)


@router.put("/{agent_id}/settings")
async def put_agent_settings(agent_id: uuid.UUID, payload: AgentSettingsIn, user: CurrentUserDep, pool: PoolDep,
                             runtime: RuntimeDep, terminals: TerminalsDep) -> AgentSettingsOut:
    """Replace the agent's settings and identity and write them into its profile. Hermes keeps a session's
    system prompt, so the web console sees a new identity or personality from its next session:
    ``new_session`` starts one now."""
    values, soul = _valid_settings(payload.settings, payload.soul)

    async def change(conn) -> None:
        await _check_cap(conn, values)
        await save_agent_settings(conn, agent_id, values, soul)
        if payload.new_session:
            await _next_console_session(conn, agent_id)

    apply_error = await _reconfigure(pool, runtime, user, agent_id, change)
    if payload.new_session:
        await terminals.stop(agent_id, "已开始新话题", restart=True)
    return await _settings_out(pool, agent_id, apply_error)


@router.delete("/{agent_id}/settings")
async def delete_agent_settings(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep,
                                runtime: RuntimeDep) -> AgentSettingsOut:
    """Back to Hermes' defaults: every managed key is unset and the profile's own SOUL.md comes back."""
    async def change(conn) -> None:
        await save_agent_settings(conn, agent_id, {}, None)

    apply_error = await _reconfigure(pool, runtime, user, agent_id, change)
    return await _settings_out(pool, agent_id, apply_error)


@router.post("/{agent_id}/console/new-session")
async def new_console_session(agent_id: uuid.UUID, user: CurrentUserDep, pool: PoolDep,
                              terminals: TerminalsDep) -> AgentOut:
    """"开始新话题": the console's program starts again on a fresh Hermes session (current identity, settings
    and memory); the earlier session stays in the agent's own history."""
    agent = await _owned_agent(pool, user, agent_id)
    if agent["status"] not in ("running", "paused"):
        raise api_error(409, "agent_not_ready", "智能体尚未就绪")
    async with pool.connection() as conn:
        await _next_console_session(conn, agent_id)
    await terminals.stop(agent_id, "已开始新话题", restart=True)
    return _agent_out(await _owned_agent(pool, user, agent_id))


def _line(event: dict) -> bytes:
    return (json.dumps(event, ensure_ascii=False) + "\n").encode()


@router.post("/{agent_id}/messages")
async def send_message(agent_id: uuid.UUID, payload: MessageIn, user: CurrentUserDep, settings: SettingsDep,
                       pool: PoolDep, runtime: RuntimeDep) -> StreamingResponse:
    """Run one console input through the agent (``hermes -p <profile> chat -Q``). The response is NDJSON, one
    event per line: ``start`` → ``output`` (``stream``, ``text``)* → ``done`` (``exit_code``) or ``error``."""
    agent = await _owned_agent(pool, user, agent_id)
    if agent["status"] == "paused":
        raise api_error(409, "agent_paused", "该智能体已暂停，请先恢复")
    if agent["status"] != "running":
        raise api_error(409, "agent_not_ready", "智能体尚未就绪，无法执行命令")
    timeout = (agent["policy"] or {}).get("timeout", 900)
    busy_cutoff = datetime.now(UTC) - timedelta(seconds=timeout + 60)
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
                                 hermes_console_command(agent["profile"], text, agent["console_session"]),
                                 timeout=(agent["policy"] or {}).get("timeout", 900))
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
        output.append("[智能体运行环境不存在，可能已被管理员删除]")
        yield _line({"type": "error", "message": "智能体运行环境不存在"})
    except RuntimeUnavailable:
        logger.warning("console run in %s failed", agent["container_name"], exc_info=True)
        output.append("[智能体运行环境暂时不可用]")
        yield _line({"type": "error", "message": "智能体运行环境暂时不可用，请稍后重试"})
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
