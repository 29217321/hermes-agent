"""Web console terminals: Hermes' own command-line chat on a pseudo-terminal, kept by this server.

Each agent has at most one ``TerminalSession``: ``hermes -p <profile> chat --cli --continue=<title>`` started
with ``podman exec -t`` in the user's container (no shell). The session belongs to the server, not to a
browser: browsers attach to it over a WebSocket (console_routes.py) and detach again, any number of times.
Closing the page, reloading it or losing the network therefore never touches the program, and whatever
the user submitted runs to its end. Every attach first receives the recent output (``SCROLLBACK_BYTES``),
then the live output; the terminal takes the size the latest browser reported.

In controlled mode input is limited (``line_input``, ``key_input``): text, checked here and pasted into Hermes
as one bracketed paste followed by Enter, and a few keys (Enter, ↑/↓, Space, Esc, Ctrl-C, digits) for menus, history
and interrupting. No line may start with ``/`` (Hermes' commands) or ``!`` (Hermes' shell mode), so neither is
reachable from the console; ``EDITOR`` is /bin/false in the terminal as well (editors run shell commands).
Native mode is an exclusive writer for an authorized, host-verified user. Its input is not command filtered.

A session ends when its agent is paused, deleted or reconfigured, after ``IDLE_SECONDS`` with no viewer
and no output, or when this server stops. The conversation itself lives in Hermes: the next session
continues it by title, so Hermes shows it again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from dataclasses import dataclass, field

from starlette.concurrency import run_in_threadpool

from agent_runtime import AgentRuntime, ProfileError, RuntimeUnavailable, terminal_command

logger = logging.getLogger(__name__)

SCROLLBACK_BYTES = 1024 * 1024
MAX_VIEWERS_PER_AGENT = 3
# A viewer that cannot keep up (more queued than this) is dropped; it reconnects and gets the scrollback.
MAX_VIEWER_BACKLOG_BYTES = 4 * 1024 * 1024
IDLE_SECONDS = 6 * 3600
DEFAULT_COLS, DEFAULT_ROWS = 100, 30
MIN_SIZE, MAX_COLS, MAX_ROWS = 10, 500, 200
MAX_LINE_CHARS = 16_000

KEYS = {
    "enter": b"\r", "up": b"\x1b[A", "down": b"\x1b[B", "esc": b"\x1b", "interrupt": b"\x03",
    "space": b" ",
    **{str(n): str(n).encode() for n in range(10)},  # Hermes' numbered approval / question choices
}
_PASTE_START, _PASTE_END = b"\x1b[200~", b"\x1b[201~"
# What Hermes' input cleaning may remove from the start of a line (paste markers like [200~ / 00~ / ^[[200~,
# mouse and cursor reports like <1;2;3M / [12;5R), taken as broadly as possible.
_JUNK_PREFIX = re.compile(r"^[\s^\[\]~<;0-9MmR]*")


_CSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
_WELCOME = "WelcometoHermesAgent!Typeyourmessageor/helpforcommands."
_EMPTY_SESSION = re.compile(r"Session(local-[0-9a-f]+)foundbuthasnomessages\.Startingfresh\.")


class StartupOutput:
    """Match only Hermes decorations. Forward original bytes, including terminal controls, otherwise."""

    def __init__(self) -> None:
        self.banner = True
        self.panel = ""
        self.starting = True
        self.empty_session: str | None = None

    async def read(self, reader: asyncio.StreamReader) -> bytes:
        while data := await reader.read(65536):
            if not self.starting and not self.empty_session:
                return data
            # Rich can split one print across PTY reads. Never wait for a newline on a live prompt.
            batch = bytearray(data)
            while len(batch) < 65536:
                try:
                    more = await asyncio.wait_for(reader.read(65536), 0.025)
                except asyncio.TimeoutError:
                    break
                if not more:
                    break
                batch.extend(more)
            if visible := self.filter(bytes(batch)):
                return visible
        return b""

    def _decoration(self, line: str) -> bool:
        if self.panel:
            if line.startswith(self.panel):
                return True
            bottom = "╰─" if self.panel == "│" else "╚═"
            self.panel = ""
            if line.startswith(bottom):
                self.banner = bottom == "╚═"
                return True
        if line.startswith("╭") and "Hermes Agent" in line and line.endswith("╮"):
            self.panel = "│"
            return True
        if line.startswith("╔═") and line.endswith("╗"):
            self.panel = "║"
            return True
        if line.startswith("● tanggou-"):
            self.banner = False
            return True
        return line.startswith("☤ NOUS HERMES") or bool(re.fullmatch(r"[█╔╗╚╝═║ ]+", line))

    def _notice_end(self, text: list[str], start: int) -> int:
        # Rich wraps even the session id on narrow terminals.
        joined = ""
        for j in range(start, min(start + 18, len(text))):
            joined += "".join(text[j].split())
            match = _EMPTY_SESSION.fullmatch(joined)
            if match and (self.starting or match[1] == self.empty_session):
                self.empty_session = match[1] if self.starting else None
                return j + 1
            if self.starting and joined == _WELCOME:
                self.banner = False
                return j + 1
        return start

    def filter(self, data: bytes) -> bytes:
        lines = data.splitlines(keepends=True)
        text = [_CSI.sub(b"", line).decode("utf-8", "replace").strip() for line in lines]
        output = bytearray()
        i = 0
        while i < len(lines):
            line, raw = text[i], lines[i]
            i += 1
            if self.starting and self.banner and (not raw.strip() or self._decoration(line)):
                if line.startswith("● tanggou-"):
                    while i < len(lines) and text[i].startswith(("·", "provider:", "auth:", "tools")):
                        i += 1
                continue
            if line.startswith("Session local-") or (self.starting and line.startswith("Welcome to")):
                end = self._notice_end(text, i - 1)
                if end >= i:
                    i = end
                    continue
            if self.starting and line.startswith("✦ Tip:"):
                # Rich repeats the same SGR style on wrapped rows of the tip.
                style = re.match(rb"(?:\x1b\[[0-9;]+m)+", raw)
                if style:
                    while i < len(lines) and lines[i].startswith(style[0]) and text[i]:
                        i += 1
                self.starting = False
                continue
            if line.startswith(("❯", "☤ Hermes")):
                self.starting = False
                if "☤ Hermes" in line:
                    self.empty_session = None
            output.extend(raw)
        return bytes(output)


class InputRejected(ValueError):
    """A line the console does not pass to Hermes; the message is shown to the user."""


class AgentNotRunning(Exception):
    pass


def line_input(text: object) -> bytes:
    """The bytes that submit ``text`` to Hermes: one bracketed paste, then Enter. Control characters other than
    newline and tab are dropped, so nothing in the text can act as a key.

    Hermes treats submitted text as a command when it starts with ``/`` (``!``: shell mode), after cleaning it
    (leaked paste markers such as ``[200~``, mouse and cursor reports such as ``<1;2;3M``). Text is pasted at
    Hermes' cursor, which ↑/↓, Esc+Enter (a new line) and digits can move into earlier text, but no key the
    console sends deletes anything. So the start of what Hermes submits is always the start of some paste, and
    no line of a paste may start with ``/`` or ``!`` once everything such cleaning could remove is gone."""
    if not isinstance(text, str):
        raise InputRejected("消息格式不正确")
    clean = "".join(ch for ch in text.replace("\r\n", "\n").replace("\r", "\n")
                    if ch in "\n\t" or (ord(ch) >= 0x20 and not 0x7F <= ord(ch) <= 0x9F))
    if not clean.strip():
        raise InputRejected("内容为空")
    if len(clean) > MAX_LINE_CHARS:
        raise InputRejected(f"内容过长（最多 {MAX_LINE_CHARS} 字）")
    for line in clean.split("\n"):
        rest = _JUNK_PREFIX.sub("", line)
        if rest.startswith("/"):
            raise InputRejected(f"交互窗口中不能使用 Hermes 命令（{rest.split(maxsplit=1)[0]}）：以 / 开头的行不会发送。"
                                "需要开始新的对话请点击“开始新话题”")
        if rest.startswith("!"):
            raise InputRejected("交互窗口中不能执行 shell 命令（以 ! 开头的行），请让智能体帮你完成")
    # Hermes completes a path word while typing (↑/↓ pick an entry) and replaces it with its normalized
    # relative form: "./!x" or "a/../!x" becomes "!x". Only a "." or ".." segment can disappear that way.
    if "./" in clean:
        raise InputRejected("交互窗口中的文字不能包含 ./ 或 ../ 形式的路径，请直接写文件名或完整路径")
    return _PASTE_START + clean.encode() + _PASTE_END + b"\r"


def key_input(name: object) -> bytes:
    data = KEYS.get(name) if isinstance(name, str) else None
    if data is None:
        raise InputRejected("不支持的按键")
    return data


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
    native: bool = False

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
    viewers: set[Viewer] = field(default_factory=set)
    scrollback: bytearray = field(default_factory=bytearray)
    cols: int = DEFAULT_COLS
    rows: int = DEFAULT_ROWS
    host: str | None = None
    exec_id: str | None = None
    writer: asyncio.StreamWriter | None = None
    pump: asyncio.Task | None = None
    last_activity: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    native_owner: Viewer | None = None
    used_native: bool = False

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

    def change_owner(self, viewer: Viewer, enabled: bool) -> None:
        self.native_owner = viewer if enabled else None
        self.used_native |= enabled
        viewer.native = enabled
        for other in self.viewers:
            if other is not viewer:
                other.send({"type": "readonly", "active": enabled})

    def broadcast(self, item: bytes | dict) -> None:
        for viewer in list(self.viewers):
            if not viewer.send(item):
                logger.info("dropping a console viewer of %s that fell behind", self.agent_id)
                self.viewers.discard(viewer)
                if self.native_owner is viewer:
                    self.change_owner(viewer, False)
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
                if not session.native_owner:
                    session.cols, session.rows = cols, rows
                restarted = not session.running
                if restarted:
                    try:
                        await self._start(session)
                    except BaseException:
                        if not session.viewers:
                            self._sessions.pop(agent_id, None)
                        raise
                elif session.exec_id and not session.native_owner:
                    await self._resize(session)
                # No await between the snapshot and joining: nothing is missed or sent twice.
                viewer.send({"type": "attached", "restarted": restarted, "cols": session.cols, "rows": session.rows})
                viewer.send(bytes(session.scrollback))
                if session.native_owner:
                    viewer.send({"type": "readonly", "active": True})
                session.viewers.add(viewer)
                session.last_activity = time.monotonic()
                return

    def detach(self, agent_id: uuid.UUID, viewer: Viewer) -> None:
        session = self._sessions.get(agent_id)
        if session is not None:
            if session.native_owner is viewer:
                session.change_owner(viewer, False)
            session.viewers.discard(viewer)
            session.last_activity = time.monotonic()

    async def revoke_native(self, agent_id: uuid.UUID) -> None:
        session = self._sessions.get(agent_id)
        if session and session.used_native:
            await self.stop(agent_id, "原生 Console 授权已撤销，终端已关闭。")

    def set_native(self, agent_id: uuid.UUID, viewer: Viewer, enabled: bool) -> None:
        session = self._sessions.get(agent_id)
        if not session or viewer not in session.viewers or (enabled and viewer.close_code):
            raise AgentNotRunning
        if session.native_owner and session.native_owner is not viewer:
            raise InputRejected("另一窗口正在使用原生 Console，请先在该窗口切回受控模式。")
        if enabled and not session.running:
            raise InputRejected("请先在受控模式重启智能体终端。")
        if viewer.native != enabled:
            session.change_owner(viewer, enabled)
        viewer.send({"type": "mode", "native": enabled})

    async def write(self, agent_id: uuid.UUID, data: bytes, *, generation: int | None = None,
                    native: Viewer | None = None) -> None:
        """Input for the program; a program that ended is started again first (its conversation continues)."""
        session = self._sessions.get(agent_id)
        if session is None:
            raise AgentNotRunning
        async with session.lock:
            if self._sessions.get(agent_id) is not session:
                raise RuntimeUnavailable("console session replaced")  # closed with 4503: the page reconnects
            if session.native_owner is not native or (native and (not native.native or native.close_code)):
                raise InputRejected("当前窗口没有终端输入权。")
            if not session.running:
                if native:
                    raise InputRejected("终端已退出，请切回受控模式。")
                await self._start(session)
                session.broadcast({"type": "attached", "restarted": True, "cols": session.cols, "rows": session.rows})
            if generation is not None and session.generation != generation:
                raise InputRejected("对话已切换，请重新上传附件")
            session.writer.write(data)
            await session.writer.drain()
            session.last_activity = time.monotonic()

    async def resize(self, agent_id: uuid.UUID, cols: int, rows: int, *, viewer: Viewer | None = None) -> None:
        session = self._sessions.get(agent_id)
        if session is None or (session.cols, session.rows) == (cols, rows):
            return
        if session.native_owner and session.native_owner is not viewer:
            return
        session.cols, session.rows = cols, rows
        if session.exec_id:
            await self._resize(session)

    async def stop(self, agent_id: uuid.UUID, reason: str, *, restart: bool = False) -> None:
        """Hang the program up. ``restart``: start it again for the attached viewers with an empty screen (a new
        conversation or a new model); otherwise the viewers are told ``reason`` and disconnected."""
        session = self._sessions.get(agent_id)
        if session is None:
            return
        async with session.lock:
            await self._hang_up(session)
            if session.native_owner:
                self.set_native(agent_id, session.native_owner, False)
            session.scrollback.clear()
            if restart and session.viewers:
                session.broadcast({"type": "reset"})
                try:
                    await self._start(session)
                except (AgentNotRunning, RuntimeUnavailable):
                    logger.warning("restarting the console of %s failed", agent_id, exc_info=True)
                    self._close_viewers(session, 4503, reason)
                return
            self._close_viewers(session, 4409, reason)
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

    async def _start(self, session: TerminalSession) -> None:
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
        exec_id, sock = await run_in_threadpool(
            self._runtime.open_terminal, row["host"], row["container_name"],
            terminal_command(row["profile"], row["console_session"]), session.cols, session.rows)
        sock.setblocking(False)
        reader, writer = await asyncio.open_connection(sock=sock)
        session.generation = row["console_session"]
        session.host, session.exec_id, session.writer = row["host"], exec_id, writer
        session.pump = asyncio.create_task(self._pump(session, reader, writer))

    async def _pump(self, session: TerminalSession, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        startup = StartupOutput()
        try:
            while data := await startup.read(reader):
                session.remember(data)
                session.broadcast(data)
                session.last_activity = time.monotonic()
        except (ConnectionError, OSError):
            pass
        finally:
            if session.writer is writer:  # not replaced by a restart meanwhile
                session.writer = session.exec_id = None
                if session.native_owner:
                    self.set_native(session.agent_id, session.native_owner, False)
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
