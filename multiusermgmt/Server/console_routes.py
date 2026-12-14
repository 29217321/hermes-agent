"""Live web console routes: a single-use ticket, then the WebSocket that relays ACP (see acp_console)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from acp_console import (MAX_BROWSER_MESSAGE_BYTES, TICKET_TTL_SECONDS, AcpGuard, ConsoleTickets, ExecStream,
                         ready_message, rpc_error)
from agent_runtime import RuntimeUnavailable, acp_command
from agents_routes import AGENT_SELECT
from billing import InsufficientBalance, apply_ledger_entry
from config import Settings
from deps import CurrentUserDep, PoolDep, api_error

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agents", tags=["console"])

MAX_VIEWERS_PER_AGENT = 3
# WebSocket close codes (4000-4999 are the application's own); the page explains each.
CLOSE_FORBIDDEN, CLOSE_UNAUTHORIZED, CLOSE_NOT_READY, CLOSE_TOO_MANY, CLOSE_RUNTIME = 4403, 4401, 4409, 4429, 4503


class ConsoleTicketOut(BaseModel):
    ticket: str
    expires_in: int


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


@router.post("/{agent_id}/console/ticket")
async def console_ticket(agent_id: uuid.UUID, request: Request, user: CurrentUserDep, pool: PoolDep) -> ConsoleTicketOut:
    """A single-use ticket, valid for a few seconds, to open ``WS /api/agents/{id}/console/live``."""
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT status FROM agents WHERE id = %s AND user_id = %s", (agent_id, user.id))
        agent = await cur.fetchone()
    if agent is None:
        raise api_error(404, "agent_not_found", "智能体不存在")
    if agent["status"] != "running":
        raise api_error(409, "agent_not_ready", "智能体未在运行，无法打开交互窗口")
    tickets: ConsoleTickets = request.app.state.console_tickets
    return ConsoleTicketOut(ticket=tickets.issue(user.id, agent_id), expires_in=TICKET_TTL_SECONDS)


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


@router.websocket("/{agent_id}/console/live")
async def console_live(websocket: WebSocket, agent_id: uuid.UUID, ticket: str = "") -> None:
    """Relays ACP between the browser and ``hermes acp`` in the agent's container. The first message is
    ``_mum/ready`` naming the session to load (null: create one with ``session/new``)."""
    app = websocket.app
    settings: Settings = app.state.settings
    # Accepted first, then closed with a code: the page (also behind BackendService's proxy) learns why.
    await websocket.accept()
    origin = websocket.headers.get("origin")
    if origin is not None and origin.lower() != _origin(settings.public_base_url):
        await websocket.close(code=CLOSE_FORBIDDEN, reason="origin")
        return
    user_id = app.state.console_tickets.redeem(ticket, agent_id)
    if user_id is None:
        await websocket.close(code=CLOSE_UNAUTHORIZED, reason="ticket")
        return
    pool = app.state.pool
    async with pool.connection() as conn:
        cur = await conn.execute(
            f"""{AGENT_SELECT} JOIN users u ON u.id = a.user_id
                WHERE a.id = %s AND a.user_id = %s AND u.status = 'active'""", (agent_id, user_id))
        agent = await cur.fetchone()
    if agent is None or agent["status"] != "running" or not agent["container_name"]:
        await websocket.close(code=CLOSE_NOT_READY, reason="not running")
        return
    viewers: dict[uuid.UUID, int] = app.state.console_viewers
    if viewers.get(agent_id, 0) >= MAX_VIEWERS_PER_AGENT:
        await websocket.close(code=CLOSE_TOO_MANY, reason="too many windows")
        return
    viewers[agent_id] = viewers.get(agent_id, 0) + 1
    try:
        runtime = app.state.runtime
        try:
            await run_in_threadpool(runtime.ensure_running, agent["host"], agent["container_name"])
            sock = await run_in_threadpool(runtime.open_console, agent["host"], agent["container_name"],
                                           acp_command(agent["profile"]))
        except RuntimeUnavailable:
            logger.warning("console for %s could not start", agent["container_name"], exc_info=True)
            await websocket.close(code=CLOSE_RUNTIME, reason="runtime unavailable")
            return
        stream = await ExecStream.open(sock)
        try:
            await _relay(websocket, stream, AcpGuard(agent["acp_session_id"]), pool, settings, agent)
        finally:
            # Only this viewer goes: Hermes' gateway keeps running whatever the user submitted.
            await stream.close()
    finally:
        viewers[agent_id] -= 1
        if not viewers[agent_id]:
            del viewers[agent_id]


async def _relay(websocket: WebSocket, stream: ExecStream, guard: AcpGuard, pool, settings: Settings,
                 agent: dict) -> None:
    async def to_agent(messages: list[dict]) -> None:
        for message in messages:
            await stream.send(message)

    async def to_browser(messages: list[dict]) -> None:
        for message in messages:
            await websocket.send_json(message)

    async def agent_side() -> None:
        async for message in stream.messages():
            routed = guard.from_agent(message)
            if routed.new_session_id:
                async with pool.connection() as conn:
                    await conn.execute("UPDATE agents SET acp_session_id = %s, updated_at = now() WHERE id = %s",
                                       (routed.new_session_id, agent["id"]))
            await to_agent(routed.to_agent)
            await to_browser(routed.to_browser)

    async def browser_side() -> None:
        while True:
            text = await websocket.receive_text()
            if len(text.encode()) > MAX_BROWSER_MESSAGE_BYTES:
                continue
            try:
                message = json.loads(text)
            except ValueError:
                continue
            routed = guard.from_browser(message)
            if routed.prompt_text is not None and not await _charge_prompt(pool, settings, agent):
                guard.cancel_prompt(routed.prompt_id)
                await to_browser([rpc_error(routed.prompt_id, -32000, "账户余额不足，无法执行指令")])
                continue
            await to_agent(routed.to_agent)
            await to_browser(routed.to_browser)

    await websocket.send_json(ready_message(guard.session_id))
    tasks = [asyncio.create_task(agent_side()), asyncio.create_task(browser_side())]
    done: set[asyncio.Task] = set()
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            if task not in done:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
    for task in done:
        error = task.exception()
        if error is not None and not isinstance(error, (WebSocketDisconnect, ConnectionError)):
            logger.warning("console relay for %s ended with an error", agent["container_name"], exc_info=error)
    if tasks[0] in done:
        # The agent side ended first (container stopped or replaced): tell the page why the window closed.
        with contextlib.suppress(RuntimeError, WebSocketDisconnect):
            await websocket.close(code=CLOSE_RUNTIME, reason="agent disconnected")
