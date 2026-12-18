"""Web console routes: a single-use ticket, then a WebSocket attached to the agent's terminal session.

    POST /api/agents/{id}/console/ticket      (Bearer) a ticket for the WebSocket, valid TICKET_TTL_SECONDS, once
    WS   /api/agents/{id}/console/terminal?ticket=…&cols=…&rows=…

On the WebSocket the server sends binary frames (terminal output; the first one replays the scrollback) and
JSON text frames: ``attached`` (program started anew or not, terminal size), ``exited`` (the program ended;
the next input starts it again), ``reset`` (a new conversation: clear the screen), ``rejected`` (an input
refused, with the reason) and ``closed`` (before the server closes the connection, with the reason). The
browser sends JSON text frames only: ``{"type": "line", "text"}``, ``{"type": "key", "key"}`` and
``{"type": "resize", "cols", "rows"}``. An approved ``mode`` switch grants exclusive ``input`` frames.
Close codes 4401 (ticket),
4403 (origin), 4409 (agent not running), 4412 (no model configured), 4429 (too many windows / fell behind) and 4503 (runtime) tell the
page what happened.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import secrets
import time
import uuid
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

import attachments
from agent_runtime import RuntimeUnavailable
from agents_routes import has_model
from config import Settings
from deps import CurrentUserDep, PoolDep, api_error
from terminal_sessions import (DEFAULT_COLS, DEFAULT_ROWS, MAX_VIEWERS_PER_AGENT, AgentNotRunning, InputRejected,
                               TerminalManager, Viewer, clamp_size, key_input, line_input)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agents", tags=["console"])

TICKET_TTL_SECONDS = 30
MAX_MESSAGE_BYTES = 64 * 1024
CLOSE_UNAUTHORIZED, CLOSE_FORBIDDEN, CLOSE_NOT_READY, CLOSE_TOO_MANY, CLOSE_RUNTIME = 4401, 4403, 4409, 4429, 4503
# No model (own or platform default): Hermes would open its setup wizard, which edits the configuration.
CLOSE_NO_MODEL = 4412


class ConsoleTicketOut(BaseModel):
    ticket: str
    expires_in: int
    native_allowed: bool


class ConsoleTickets:
    """Single-use tickets that let a browser open the console WebSocket (it cannot send an Authorization
    header there). Kept in memory: the service runs one process."""

    def __init__(self) -> None:
        self._tickets: dict[str, tuple[uuid.UUID, uuid.UUID, uuid.UUID, float]] = {}

    def issue(self, user_id: uuid.UUID, agent_id: uuid.UUID, session_id: uuid.UUID) -> str:
        now = time.monotonic()
        self._tickets = {k: v for k, v in self._tickets.items() if v[3] > now}
        ticket = secrets.token_urlsafe(32)
        self._tickets[hashlib.sha256(ticket.encode()).hexdigest()] = (
            user_id, agent_id, session_id, now + TICKET_TTL_SECONDS)
        return ticket

    def redeem(self, ticket: str, agent_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID] | None:
        """The user the ticket was issued to, if it is fresh and for this agent; it cannot be used again."""
        entry = self._tickets.pop(hashlib.sha256(ticket.encode()).hexdigest(), None)
        if entry is None or entry[3] < time.monotonic() or entry[1] != agent_id:
            return None
        return entry[0], entry[2]


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


@router.post("/{agent_id}/console/ticket")
async def console_ticket(agent_id: uuid.UUID, request: Request, user: CurrentUserDep, pool: PoolDep) -> ConsoleTicketOut:
    async with pool.connection() as conn:
        cur = await conn.execute("""SELECT a.status, g.user_id IS NOT NULL AS native_allowed FROM agents a
                                    LEFT JOIN native_console_grants g ON g.user_id=a.user_id
                                    WHERE a.id = %s AND a.user_id = %s""", (agent_id, user.id))
        agent = await cur.fetchone()
    if agent is None:
        raise api_error(404, "agent_not_found", "智能体不存在")
    if agent["status"] != "running":
        raise api_error(409, "agent_not_ready", "智能体未在运行，无法打开交互窗口")
    tickets: ConsoleTickets = request.app.state.console_tickets
    return ConsoleTicketOut(ticket=tickets.issue(user.id, agent_id, user.session_id),
                            expires_in=TICKET_TTL_SECONDS, native_allowed=agent["native_allowed"])


async def _access(conn, agent_id, user_id, session_id):
    cur = await conn.execute(
        """SELECT a.status, c.host, c.container_name, g.user_id IS NOT NULL AS native_allowed
           FROM agents a JOIN users u ON u.id=a.user_id JOIN auth_sessions s ON s.user_id=u.id
           JOIN user_containers c ON c.user_id=u.id
           LEFT JOIN native_console_grants g ON g.user_id=u.id
           WHERE a.id=%s AND u.id=%s AND u.status='active' AND s.id=%s
             AND s.revoked_at IS NULL AND s.expires_at>now()""", (agent_id, user_id, session_id))
    return await cur.fetchone()


async def _check_native(app, agent_id, user_id, session_id):
    async with app.state.pool.connection() as conn:
        row = await _access(conn, agent_id, user_id, session_id)
    if not row or row["status"] != "running" or not row["native_allowed"]:
        raise InputRejected("未获原生 Console 授权，请联系管理员。")
    try:
        await asyncio.to_thread(app.state.runtime.check_native_console, row["host"], row["container_name"], user_id)
    except RuntimeUnavailable as exc:
        logger.warning("Native isolation check failed for %s: %s", agent_id, exc)
        raise InputRejected("主机隔离检查未通过，请管理员检查磁盘配额并重新应用网络规则。") from exc


async def _watch_access(app, viewer, agent_id, user_id, session_id):
    while True:
        await asyncio.sleep(15)
        if viewer.native:
            try:
                await _check_native(app, agent_id, user_id, session_id)
            except InputRejected as exc:
                viewer.close(CLOSE_FORBIDDEN, {"type": "closed", "reason": str(exc)})
                return
        else:
            async with app.state.pool.connection() as conn:
                row = await _access(conn, agent_id, user_id, session_id)
            if not row or row["status"] != "running":
                viewer.close(CLOSE_UNAUTHORIZED)
                return


def _size(websocket: WebSocket) -> tuple[int, int]:
    try:
        return clamp_size(int(websocket.query_params.get("cols", DEFAULT_COLS)),
                          int(websocket.query_params.get("rows", DEFAULT_ROWS)))
    except (ValueError, InputRejected):
        return DEFAULT_COLS, DEFAULT_ROWS


@router.websocket("/{agent_id}/console/terminal")
async def console_terminal(websocket: WebSocket, agent_id: uuid.UUID, ticket: str = "") -> None:
    app = websocket.app
    settings: Settings = app.state.settings
    # Accepted first, then closed with a code: the page (also behind BackendService's proxy) learns why.
    await websocket.accept()
    origin = websocket.headers.get("origin")
    if origin is not None and origin.lower() != _origin(settings.public_base_url):
        await websocket.close(code=CLOSE_FORBIDDEN, reason="origin")
        return
    identity = app.state.console_tickets.redeem(ticket, agent_id)
    if identity is None:
        await websocket.close(code=CLOSE_UNAUTHORIZED, reason="ticket")
        return
    user_id, session_id = identity
    async with app.state.pool.connection() as conn:
        agent = await _access(conn, agent_id, user_id, session_id)
        model = agent is not None and await has_model(conn, agent_id)
    if agent is None or agent["status"] != "running":
        await websocket.close(code=CLOSE_NOT_READY, reason="not running")
        return
    if not model:
        await websocket.close(code=CLOSE_NO_MODEL, reason="no model")
        return
    terminals: TerminalManager = app.state.terminals
    if terminals.viewers(agent_id) >= MAX_VIEWERS_PER_AGENT:
        await websocket.close(code=CLOSE_TOO_MANY, reason="too many windows")
        return
    viewer = Viewer()
    try:
        await terminals.attach(agent_id, viewer, *_size(websocket))
    except AgentNotRunning:
        await websocket.close(code=CLOSE_NOT_READY, reason="not running")
        return
    except RuntimeUnavailable:
        logger.warning("console of agent %s could not start", agent_id, exc_info=True)
        await websocket.close(code=CLOSE_RUNTIME, reason="runtime unavailable")
        return
    tasks = [asyncio.create_task(_to_browser(websocket, viewer)),
             asyncio.create_task(_from_browser(websocket, viewer, terminals, agent_id, user_id, session_id)),
             asyncio.create_task(_watch_access(app, viewer, agent_id, user_id, session_id))]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if not task.cancelled() and (error := task.exception()) and not isinstance(error, WebSocketDisconnect):
                logger.error("Console connection failed for %s", agent_id, exc_info=error)
                viewer.close_code = CLOSE_RUNTIME
    finally:
        terminals.detach(agent_id, viewer)
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        with contextlib.suppress(RuntimeError, WebSocketDisconnect):
            await websocket.close(code=viewer.close_code or 1000)


async def _to_browser(websocket: WebSocket, viewer: Viewer) -> None:
    while (item := await viewer.queue.get()) is not None:
        if isinstance(item, bytes):
            viewer.backlog -= len(item)
            if item:
                await websocket.send_bytes(item)
        else:
            await websocket.send_json(item)


async def _from_browser(websocket: WebSocket, viewer: Viewer, terminals: TerminalManager,
                        agent_id: uuid.UUID, user_id: uuid.UUID, session_id: uuid.UUID) -> None:
    while True:
        text = await websocket.receive_text()
        if len(text.encode()) > MAX_MESSAGE_BYTES:
            viewer.send({"type": "rejected", "message": "内容过长"})
            continue
        try:
            message = json.loads(text)
            kind = message.get("type") if isinstance(message, dict) else None
            if kind == "mode":
                enabled = message.get("native")
                if not isinstance(enabled, bool):
                    raise InputRejected("Console 模式无效")
                if enabled:
                    await _check_native(websocket.app, agent_id, user_id, session_id)
                    # Serialize ownership assignment with a revocation during the host check.
                    async with websocket.app.state.pool.connection() as conn:
                        grant = await conn.execute(
                            "SELECT 1 FROM native_console_grants WHERE user_id=%s FOR SHARE", (user_id,))
                        if not await grant.fetchone():
                            raise InputRejected("原生 Console 授权已撤销。")
                        terminals.set_native(agent_id, viewer, True)
                else:
                    terminals.set_native(agent_id, viewer, False)
            elif kind == "resize":
                await terminals.resize(agent_id, *clamp_size(message.get("cols"), message.get("rows")), viewer=viewer)
            elif kind == "input" and viewer.native:
                data = message.get("data")
                if not isinstance(data, str) or not data:
                    raise InputRejected("原生终端输入无效")
                await terminals.write(agent_id, data.encode("utf-8"), native=viewer)
            elif viewer.native:
                raise InputRejected("请切回受控模式发送消息或附件。")
            elif kind == "line" and "attachment_ids" in message:
                await attachments.submit(websocket.app.state.pool, terminals, agent_id, user_id,
                                         message.get("text", ""), message["attachment_ids"])
                viewer.send({"type": "submitted", "attachment_ids": message["attachment_ids"]})
            elif kind == "line":
                await terminals.write(agent_id, line_input(message.get("text")))
            elif kind == "key":
                await terminals.write(agent_id, key_input(message.get("key")))
            else:
                raise InputRejected("当前模式不支持该输入。")
        except (ValueError, InputRejected) as exc:
            viewer.send({"type": "rejected", "message": str(exc) if isinstance(exc, InputRejected) else "消息格式不正确"})
        except AgentNotRunning:
            viewer.close(CLOSE_NOT_READY, {"type": "closed", "reason": "智能体未在运行"})
            return
        except RuntimeUnavailable:
            viewer.close(CLOSE_RUNTIME, {"type": "closed", "reason": "智能体运行环境暂时不可用"})
            return
