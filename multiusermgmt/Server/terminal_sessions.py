"""Web console terminals: Hermes' own command-line chat on a pseudo-terminal, kept by this server.

Each agent has at most one ``TerminalSession``: ``hermes -p <profile> chat --cli --continue=<title>`` started
with ``podman exec -t`` in the user's container (no shell). The session belongs to the server, not to a
browser: browsers attach to it over a WebSocket (console_routes.py) and detach again, any number of times.
Closing the page, reloading it or losing the network therefore never touches the program, and whatever
the user submitted runs to its end. Every attach first receives the recent output (``SCROLLBACK_BYTES``),
then the live output. Only the first attached viewer writes and resizes the PTY. When it leaves,
the next viewer takes over. Native input is unfiltered; isolation is mandatory before opening a PTY.

A session ends when its agent is paused, deleted or reconfigured, after ``IDLE_SECONDS`` with no viewer
and no output, or when this server stops. The conversation itself lives in Hermes: the next session
continues it by title, so Hermes shows it again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from dataclasses import dataclass, field

from starlette.concurrency import run_in_threadpool

from agent_runtime import AgentRuntime, IsolationUnavailable, ProfileError, RuntimeUnavailable, terminal_command

logger = logging.getLogger(__name__)

SCROLLBACK_BYTES = 1024 * 1024
MAX_VIEWERS_PER_AGENT = 3
# A viewer that cannot keep up (more queued than this) is dropped; it reconnects and gets the scrollback.
MAX_VIEWER_BACKLOG_BYTES = 4 * 1024 * 1024
IDLE_SECONDS = 6 * 3600
DEFAULT_COLS, DEFAULT_ROWS = 100, 30
MIN_SIZE, MAX_COLS, MAX_ROWS = 10, 500, 200


class InputRejected(ValueError):
    """A rejected terminal message; the reason is shown to the user."""


class AgentNotRunning(Exception):
    pass


def clamp_size(cols: object, rows: object) -> tuple[int, int]:
    if not isinstance(cols, int) or not isinstance(rows, int) or isinstance(cols, bool) or isinstance(rows, bool):
        raise InputRejected("终端尺寸不正确")
    return max(MIN_SIZE, min(cols, MAX_COLS)), max(MIN_SIZE // 2, min(rows, MAX_ROWS))


@dataclass(eq=False)
class Viewer:
    """One attached browser: what to send it (bytes: terminal output; dict: a control message; None: close)."""
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    backlog: int = 0
    close_code: int | None = None
    light: bool = False

    def send(self, item: bytes | dict) -> bool:
        if isinstance(item, bytes):
            self.backlog += len(item)
            if self.backlog > MAX_VIEWER_BACKLOG_BYTES:
                return False
        self.queue.put_nowait(item)
        return True

    def close(self, code: int, message: dict | None = None) -> None:
        if message is not None:
            self.queue.put_nowait(message)
        self.close_code = code
        self.queue.put_nowait(None)


@dataclass(eq=False)
class TerminalSession:
    agent_id: uuid.UUID
    generation: int = 0
    viewers: list[Viewer] = field(default_factory=list)
    scrollback: bytearray = field(default_factory=bytearray)
    cols: int = DEFAULT_COLS
    rows: int = DEFAULT_ROWS
    host: str | None = None
    container_name: str | None = None
    user_id: uuid.UUID | None = None
    identity: str | None = None
    exec_id: str | None = None
    writer: asyncio.StreamWriter | None = None
    pump: asyncio.Task | None = None
    last_activity: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def running(self) -> bool:
        return self.writer is not None

    def remember(self, data: bytes) -> None:
        self.scrollback += data
        if len(self.scrollback) > SCROLLBACK_BYTES:
            # Cut at a line start, so a replay does not begin inside an escape sequence or a character.
            cut = len(self.scrollback) - SCROLLBACK_BYTES
            newline = self.scrollback.find(b"\n", cut)
            del self.scrollback[: newline + 1 if newline != -1 else cut]

    def owns_input(self, viewer: Viewer) -> bool:
        return bool(self.viewers) and self.viewers[0] is viewer and viewer.close_code is None

    def remove(self, viewer: Viewer) -> None:
        if viewer in self.viewers:
            owner = self.viewers[0] is viewer
            self.viewers.remove(viewer)
            if owner and self.viewers:
                self.viewers[0].send({"type": "readonly", "active": False})

    def broadcast(self, item: bytes | dict) -> None:
        for viewer in list(self.viewers):
            if not viewer.send(item):
                logger.info("dropping a console viewer of %s that fell behind", self.agent_id)
                self.remove(viewer)
                viewer.close(4429)


class TerminalManager:
    """The console terminals of this server process (the service runs one process)."""

    def __init__(self, runtime: AgentRuntime, prepare=None) -> None:
        self._runtime = runtime
        # async (agent_id, host, container_name, profile): writes the platform-managed configuration into the
        # profile again before Hermes starts, so changes made from inside the container do not last.
        self._prepare = prepare
        self._sessions: dict[uuid.UUID, TerminalSession] = {}
        self._pool = None
        self._sweeper: asyncio.Task | None = None

    def start(self, pool) -> None:
        self._pool = pool
        self._sweeper = asyncio.create_task(self._sweep())

    def viewers(self, agent_id: uuid.UUID) -> int:
        session = self._sessions.get(agent_id)
        return len(session.viewers) if session else 0

    async def attach(self, agent_id: uuid.UUID, viewer: Viewer, cols: int, rows: int) -> None:
        """Adds ``viewer``: it gets a status message, the scrollback, then live output. Starts the program
        when it is not running. Raises AgentNotRunning / RuntimeUnavailable."""
        while True:
            session = self._sessions.setdefault(agent_id, TerminalSession(agent_id))
            async with session.lock:
                if self._sessions.get(agent_id) is not session:
                    continue  # stop() removed it while this waited for the lock: use the current one
                if len(session.viewers) >= MAX_VIEWERS_PER_AGENT:
                    viewer.close(4429)
                    return
                if not session.viewers:
                    session.cols, session.rows = cols, rows
                restarted = not session.running
                if restarted:
                    try:
                        await self._start(session, viewer)
                    except BaseException:
                        if not session.viewers:
                            self._sessions.pop(agent_id, None)
                        raise
                else:
                    await self.verify(agent_id)
                    if session.exec_id and not session.viewers:
                        await self._resize(session)
                # No await between the snapshot and joining: nothing is missed or sent twice.
                viewer.send({"type": "attached", "restarted": restarted, "cols": session.cols, "rows": session.rows})
                viewer.send(bytes(session.scrollback))
                viewer.send({"type": "readonly", "active": bool(session.viewers)})
                session.viewers.append(viewer)
                session.last_activity = time.monotonic()
                return

    async def verify(self, agent_id: uuid.UUID) -> None:
        session = self._sessions.get(agent_id)
        if not session or not session.host or not session.container_name or not session.user_id:
            raise IsolationUnavailable("Terminal identity unavailable")
        identity = await run_in_threadpool(self._runtime.check_native_console, session.host,
                                           session.container_name, session.user_id, verify_only=True)
        if session.identity != identity:
            raise IsolationUnavailable("Container changed during terminal session")

    def detach(self, agent_id: uuid.UUID, viewer: Viewer) -> None:
        session = self._sessions.get(agent_id)
        if session is not None:
            session.remove(viewer)
            session.last_activity = time.monotonic()

    async def write(self, agent_id: uuid.UUID, data: bytes, *, viewer: Viewer,
                    generation: int | None = None) -> None:
        """Input for the program; a program that ended is started again first (its conversation continues)."""
        session = self._sessions.get(agent_id)
        if session is None:
            raise AgentNotRunning
        async with session.lock:
            if self._sessions.get(agent_id) is not session:
                raise RuntimeUnavailable("console session replaced")  # closed with 4503: the page reconnects
            if not session.owns_input(viewer):
                raise InputRejected("当前窗口没有终端输入权。")
            if not session.running:
                await self._start(session, viewer)
                session.broadcast({"type": "attached", "restarted": True, "cols": session.cols, "rows": session.rows})
                for other in session.viewers:
                    other.send({"type": "readonly", "active": not session.owns_input(other)})
                if not session.owns_input(viewer):
                    raise InputRejected("当前窗口没有终端输入权。")
            if generation is not None and session.generation != generation:
                raise InputRejected("对话已切换，请重新上传附件")
            session.writer.write(data)
            await session.writer.drain()
            session.last_activity = time.monotonic()

    async def resize(self, agent_id: uuid.UUID, cols: int, rows: int, *, viewer: Viewer) -> None:
        session = self._sessions.get(agent_id)
        if session is None or (session.cols, session.rows) == (cols, rows):
            return
        if not session.owns_input(viewer):
            return
        session.cols, session.rows = cols, rows
        if session.exec_id:
            await self._resize(session)

    async def stop(self, agent_id: uuid.UUID, reason: str, *, restart: bool = False, code: int = 4409) -> None:
        """Hang the program up. ``restart``: start it again for the attached viewers with an empty screen (a new
        conversation or a new model); otherwise the viewers are told ``reason`` and disconnected."""
        session = self._sessions.get(agent_id)
        if session is None:
            return
        async with session.lock:
            await self._hang_up(session)
            session.scrollback.clear()
            if restart and session.viewers:
                session.broadcast({"type": "reset"})
                try:
                    await self._start(session, session.viewers[0])
                except (AgentNotRunning, RuntimeUnavailable):
                    logger.warning("restarting the console of %s failed", agent_id, exc_info=True)
                    self._close_viewers(session, 4503, reason)
                return
            self._close_viewers(session, code, reason)
            self._sessions.pop(agent_id, None)

    async def close(self) -> None:
        if self._sweeper is not None:
            self._sweeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweeper
        for agent_id in list(self._sessions):
            await self.stop(agent_id, "服务正在重启，稍后自动重新连接")

    def _close_viewers(self, session: TerminalSession, code: int, reason: str) -> None:
        for viewer in list(session.viewers):
            viewer.close(code, {"type": "closed", "reason": reason})
        session.viewers.clear()

    async def _start(self, session: TerminalSession, viewer: Viewer) -> None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """SELECT a.user_id, a.status, a.profile, a.console_session, c.host, c.container_name
                     FROM agents a JOIN user_containers c ON c.user_id = a.user_id WHERE a.id = %s""",
                (session.agent_id,))
            row = await cur.fetchone()
        if row is None or row["status"] != "running":
            raise AgentNotRunning
        if self._prepare is None:
            await run_in_threadpool(self._runtime.ensure_running, row["host"], row["container_name"])
        else:
            try:
                if not await self._prepare(row["user_id"], session.agent_id):
                    raise AgentNotRunning
            except (ProfileError, ValueError) as exc:
                raise RuntimeUnavailable("profile configuration failed") from exc
        session.identity = await run_in_threadpool(self._runtime.check_native_console, row["host"],
                                                   row["container_name"], row["user_id"])
        session.container_name, session.user_id = row["container_name"], row["user_id"]
        exec_id, sock = await run_in_threadpool(
            self._runtime.open_terminal, row["host"], row["container_name"],
            terminal_command(row["profile"], row["console_session"]), session.cols, session.rows,
            profile=row["profile"], light=viewer.light)
        sock.setblocking(False)
        reader, writer = await asyncio.open_connection(sock=sock)
        session.generation = row["console_session"]
        session.host, session.exec_id, session.writer = row["host"], exec_id, writer
        session.pump = asyncio.create_task(self._pump(session, reader, writer))

    async def _pump(self, session: TerminalSession, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                session.remember(data)
                session.broadcast(data)
                session.last_activity = time.monotonic()
        except (ConnectionError, OSError):
            pass
        finally:
            if session.writer is writer:  # not replaced by a restart meanwhile
                session.writer = session.exec_id = None
                session.broadcast({"type": "exited"})
            writer.close()

    async def _hang_up(self, session: TerminalSession) -> None:
        writer, pump = session.writer, session.pump
        session.writer = session.exec_id = session.pump = None
        if writer is not None:
            writer.close()
        if pump is not None:
            pump.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pump

    async def _resize(self, session: TerminalSession) -> None:
        try:
            await run_in_threadpool(self._runtime.resize_terminal, session.host, session.exec_id,
                                    session.cols, session.rows)
        except RuntimeUnavailable:
            logger.debug("resizing the console of %s failed", session.agent_id, exc_info=True)

    async def _sweep(self) -> None:
        while True:
            await asyncio.sleep(300)
            now = time.monotonic()
            for agent_id, session in list(self._sessions.items()):
                if not session.viewers and now - session.last_activity > IDLE_SECONDS:
                    logger.info("closing the idle console of %s", agent_id)
                    await self.stop(agent_id, "idle")
