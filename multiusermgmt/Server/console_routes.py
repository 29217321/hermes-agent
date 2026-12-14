"""Live web console over plain HTTP: one streamed response carries the agent's ACP messages to the browser,
and the browser's messages arrive as POSTs naming that stream's channel (see acp_console for the guard).

    GET  /api/agents/{id}/console/stream          NDJSON: ``_mum/ready`` (session to continue, channel id),
                                                  then every message for the browser; an empty line every
                                                  HEARTBEAT_SECONDS; ``_mum/closed`` when the agent side ends
    POST /api/agents/{id}/console/channels/{ch}  one JSON-RPC message from the browser; 204, or 404 when the
                                                  channel is gone (the page opens a new stream)

Both carry the user's normal ``Authorization`` header, and any HTTP reverse proxy that streams responses
(such as BackendService's /AgentService) can sit in front: no WebSocket anywhere. A channel lives in the
process that opened its stream; the service runs one process.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from acp_console import MAX_BROWSER_MESSAGE_BYTES, AcpGuard, ExecStream, closed_message, ready_message, rpc_error
from agent_runtime import RuntimeUnavailable, acp_command
from agents_routes import AGENT_SELECT
from billing import InsufficientBalance, apply_ledger_entry
from config import Settings
from deps import CurrentUserDep, PoolDep, api_error

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agents", tags=["console"])

MAX_VIEWERS_PER_AGENT = 3
# Keeps idle streams alive through proxies and mobile networks, and finds dead ones (the write fails).
HEARTBEAT_SECONDS = 20


@dataclass
class ConsoleChannel:
    id: str
    user_id: uuid.UUID
    agent: dict
    guard: AcpGuard
    stream: ExecStream
    outbox: asyncio.Queue = field(default_factory=asyncio.Queue)  # dicts for the browser; None ends the stream
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)      # one browser message through the guard at a time
    pump: asyncio.Task | None = None
    closed: bool = False


class ConsoleChannels:
    """Open console streams of this process, and how many each agent has."""

    def __init__(self) -> None:
        self._channels: dict[str, ConsoleChannel] = {}

    def viewers(self, agent_id: uuid.UUID) -> int:
        return sum(1 for c in self._channels.values() if c.agent["id"] == agent_id)

    def add(self, channel: ConsoleChannel) -> None:
        self._channels[channel.id] = channel

    def get(self, channel_id: str, user_id: uuid.UUID, agent_id: uuid.UUID) -> ConsoleChannel | None:
        channel = self._channels.get(channel_id)
        if channel is None or channel.closed or channel.user_id != user_id or channel.agent["id"] != agent_id:
            return None
        return channel

    async def close(self, channel: ConsoleChannel) -> None:
        """Idempotent. Only this viewer goes: Hermes' gateway keeps running whatever the user submitted."""
        if channel.closed:
            return
        channel.closed = True
        self._channels.pop(channel.id, None)
        if channel.pump is not None:
            channel.pump.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await channel.pump
        await channel.stream.close()


async def _charge_prompt(pool, settings: Settings, agent: dict) -> bool:
    if settings.agent_message_fee_cents <= 0:
        return True
    try:
        async with pool.connection() as conn, conn.transaction():
            await apply_ledger_entry(conn, agent["user_id"], -settings.agent_message_fee_cents, "agent_message",
                                     f"智能体「{agent['name']}」执行指令", agent["id"])
    except InsufficientBalance:
        return False
    return True


async def _pump_agent(channel: ConsoleChannel, pool) -> None:
    """Hermes → guard → browser (and the guard's own answers back to Hermes), until the agent side ends."""
    try:
        async for message in channel.stream.messages():
            async with channel.lock:
                routed = channel.guard.from_agent(message)
                if routed.new_session_id:
                    async with pool.connection() as conn:
                        await conn.execute("UPDATE agents SET acp_session_id = %s, updated_at = now() WHERE id = %s",
                                           (routed.new_session_id, channel.agent["id"]))
                for reply in routed.to_agent:
                    await channel.stream.send(reply)
            for item in routed.to_browser:
                channel.outbox.put_nowait(item)
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    except Exception:
        logger.warning("console of %s ended with an error", channel.agent["container_name"], exc_info=True)
    channel.outbox.put_nowait(None)


@router.get("/{agent_id}/console/stream")
async def console_stream(agent_id: uuid.UUID, request: Request, user: CurrentUserDep, pool: PoolDep) -> StreamingResponse:
    """Opens ``hermes -p <profile> acp`` in the user's container and streams what it says to the browser."""
    app = request.app
    async with pool.connection() as conn:
        cur = await conn.execute(f"{AGENT_SELECT} WHERE a.id = %s AND a.user_id = %s", (agent_id, user.id))
        agent = await cur.fetchone()
    if agent is None:
        raise api_error(404, "agent_not_found", "智能体不存在")
    if agent["status"] != "running" or not agent["container_name"]:
        raise api_error(409, "agent_not_ready", "智能体未在运行，无法打开交互窗口")
    channels: ConsoleChannels = app.state.console_channels
    if channels.viewers(agent_id) >= MAX_VIEWERS_PER_AGENT:
        raise api_error(429, "too_many_windows", "该智能体打开的窗口过多（刚断开的连接可能尚未释放），稍后自动重试…")
    runtime = app.state.runtime
    try:
        await run_in_threadpool(runtime.ensure_running, agent["host"], agent["container_name"])
        sock = await run_in_threadpool(runtime.open_console, agent["host"], agent["container_name"],
                                       acp_command(agent["profile"]))
    except RuntimeUnavailable:
        logger.warning("console for %s could not start", agent["container_name"], exc_info=True)
        raise api_error(503, "runtime_unavailable", "智能体运行环境暂时不可用，请稍后重试") from None
    channel = ConsoleChannel(id=secrets.token_urlsafe(24), user_id=user.id, agent=agent,
                             guard=AcpGuard(agent["acp_session_id"]), stream=await ExecStream.open(sock))
    channels.add(channel)
    channel.pump = asyncio.create_task(_pump_agent(channel, pool))

    async def lines() -> AsyncIterator[bytes]:
        try:
            yield _line(ready_message(channel.guard.session_id, channel.id))
            while True:
                try:
                    item = await asyncio.wait_for(channel.outbox.get(), HEARTBEAT_SECONDS)
                except TimeoutError:
                    yield b"\n"
                    continue
                if item is None:
                    yield _line(closed_message("agent_disconnected"))
                    return
                yield _line(item)
        finally:
            await channels.close(channel)

    # The cleanup also runs as a background task: a client gone before the first byte never starts lines().
    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
                             background=BackgroundTask(channels.close, channel))


def _line(message: dict) -> bytes:
    return json.dumps(message, ensure_ascii=False).encode() + b"\n"


@router.post("/{agent_id}/console/channels/{channel_id}", status_code=204)
async def console_send(agent_id: uuid.UUID, channel_id: str, request: Request, user: CurrentUserDep,
                       pool: PoolDep) -> Response:
    """One JSON-RPC message from the browser, through the guard, to the agent's ``hermes acp``."""
    channel = request.app.state.console_channels.get(channel_id, user.id, agent_id)
    if channel is None:
        raise api_error(404, "console_closed", "交互窗口的连接已关闭，正在重新连接…")
    body = await request.body()
    if len(body) > MAX_BROWSER_MESSAGE_BYTES:
        raise api_error(413, "message_too_large", "消息过长")
    try:
        message = json.loads(body)
    except ValueError:
        raise api_error(400, "invalid_message", "消息格式不正确") from None
    settings: Settings = request.app.state.settings
    async with channel.lock:
        routed = channel.guard.from_browser(message)
        if routed.prompt_text is not None and not await _charge_prompt(pool, settings, channel.agent):
            channel.guard.cancel_prompt(routed.prompt_id)
            channel.outbox.put_nowait(rpc_error(routed.prompt_id, -32000, "账户余额不足，无法执行指令"))
            return Response(status_code=204)
        try:
            for item in routed.to_agent:
                await channel.stream.send(item)
        except (ConnectionError, OSError):
            raise api_error(404, "console_closed", "交互窗口的连接已关闭，正在重新连接…") from None
    for item in routed.to_browser:
        channel.outbox.put_nowait(item)
    return Response(status_code=204)
