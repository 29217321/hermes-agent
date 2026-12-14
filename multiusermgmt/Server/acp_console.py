"""The web console: a browser talks to the agent's Hermes over ACP (Agent Client Protocol), through this server.

Each browser connection starts ``hermes acp`` in the agent's container (``podman exec -i``, no shell) and
relays newline-delimited JSON-RPC between the two. ``hermes acp`` is only a *viewer*: the session and its
turns belong to the container's ``hermes gateway run`` (Hermes' gateway authority). So a prompt the user
submitted keeps running to its end when the browser leaves, and ``session/load`` on the next connection
replays the conversation, re-asks open questions and follows a turn that is still running.

``AcpGuard`` is the security boundary. The browser may only use the agent methods a chat needs; every
parameter that reaches Hermes is rebuilt here (working directory, no editor MCP servers, text-only
prompts), and Hermes' requests to the client are forwarded only for permission prompts. The client
capabilities sent to Hermes deny file and terminal access, and any ``fs/*`` or ``terminal/*`` request
is refused here, so no path leads from the browser to a shell in the container.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import secrets
import socket
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from host_install import AGENT_DATA_DIR

logger = logging.getLogger(__name__)

ACP_ARGV = ["hermes", "acp"]
ACP_PROTOCOL_VERSION = 1
MAX_BROWSER_MESSAGE_BYTES = 64 * 1024
MAX_PROMPT_CHARS = 16_000
MAX_AGENT_LINE_BYTES = 16 * 1024 * 1024
TICKET_TTL_SECONDS = 30
READY_METHOD = "_mum/ready"  # this server's first message: which session the console continues

_SAFE_CLIENT_CAPABILITIES = {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
_PERMISSION_METHOD = "session/request_permission"


class ExecStream:
    """A Podman exec attach with ``Tty`` off: stdin is raw bytes, stdout/stderr arrive in frames of an
    8-byte header (stream type, three zero bytes, big-endian length) and the payload."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader, self._writer = reader, writer

    @classmethod
    async def open(cls, sock: socket.socket) -> ExecStream:
        sock.setblocking(False)
        reader, writer = await asyncio.open_connection(sock=sock, limit=MAX_AGENT_LINE_BYTES)
        return cls(reader, writer)

    async def messages(self) -> AsyncIterator[dict]:
        """The JSON objects the program writes to stdout, one per line; stderr goes to the log."""
        buffer = bytearray()
        while True:
            try:
                header = await self._reader.readexactly(8)
                payload = await self._reader.readexactly(int.from_bytes(header[4:8], "big"))
            except asyncio.IncompleteReadError:
                return
            if header[0] != 1:
                logger.debug("console stderr: %s", payload[-500:].decode(errors="replace").rstrip())
                continue
            buffer += payload
            if len(buffer) > MAX_AGENT_LINE_BYTES:
                raise ValueError("the agent wrote an oversized line")
            while (end := buffer.find(b"\n")) >= 0:
                line, buffer = bytes(buffer[:end]).strip(), buffer[end + 1:]
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    logger.debug("console stdout is not JSON: %r", line[:200])
                    continue
                if isinstance(message, dict):
                    yield message

    async def send(self, message: dict) -> None:
        self._writer.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
        await self._writer.drain()

    async def close(self) -> None:
        self._writer.close()
        with contextlib.suppress(OSError, ConnectionError):
            await self._writer.wait_closed()


@dataclass
class Routed:
    """What one message turns into: messages for each side, plus facts the caller acts on."""

    to_agent: list[dict] = field(default_factory=list)
    to_browser: list[dict] = field(default_factory=list)
    prompt_text: str | None = None       # a prompt about to be forwarded (billing)
    prompt_id: Any = None
    new_session_id: str | None = None    # the console's new Hermes session (persist it)


def rpc_error(request_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class AcpGuard:
    """Filters one console connection in both directions; see the module docstring."""

    def __init__(self, session_id: str | None) -> None:
        self.session_id = session_id
        self._browser_calls: dict[str, str] = {}  # browser request id -> method, until Hermes answers
        self._open_questions: set[str] = set()    # Hermes' permission requests awaiting the browser

    @staticmethod
    def _key(request_id: Any) -> str:
        return json.dumps(request_id)

    def _request(self, method: str, request_id: Any, params: dict) -> dict:
        self._browser_calls[self._key(request_id)] = method
        return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}

    def from_browser(self, message: Any) -> Routed:
        routed = Routed()
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return routed
        method, request_id, params = message.get("method"), message.get("id"), message.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        if method is None:
            # The browser's answer to one of Hermes' permission questions.
            key = self._key(request_id)
            if key in self._open_questions and isinstance(message.get("result"), dict):
                outcome = message["result"].get("outcome")
                if isinstance(outcome, dict) and outcome.get("outcome") == "selected" \
                        and isinstance(outcome.get("optionId"), str) and len(outcome["optionId"]) <= 200:
                    clean = {"outcome": "selected", "optionId": outcome["optionId"]}
                else:
                    clean = {"outcome": "cancelled"}
                self._open_questions.discard(key)
                routed.to_agent.append({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": clean}})
            return routed
        if not isinstance(method, str):
            return routed
        if request_id is None:
            if method == "session/cancel" and self.session_id and params.get("sessionId") == self.session_id:
                routed.to_agent.append({"jsonrpc": "2.0", "method": method, "params": {"sessionId": self.session_id}})
            return routed
        if not isinstance(request_id, (str, int)) or isinstance(request_id, bool) or len(str(request_id)) > 100:
            return routed
        if self._key(request_id) in self._browser_calls:
            routed.to_browser.append(rpc_error(request_id, -32600, "duplicate request id"))
            return routed

        if method == "initialize":
            routed.to_agent.append(self._request(method, request_id, {
                "protocolVersion": ACP_PROTOCOL_VERSION, "clientCapabilities": _SAFE_CLIENT_CAPABILITIES,
                "clientInfo": {"name": "tanggou-web-console", "version": "1"}}))
        elif method == "session/new":
            routed.to_agent.append(self._request(method, request_id, {"cwd": AGENT_DATA_DIR, "mcpServers": []}))
        elif method in ("session/load", "session/resume"):
            if not self.session_id or params.get("sessionId") != self.session_id:
                routed.to_browser.append(rpc_error(request_id, -32602, "unknown session"))
            else:
                routed.to_agent.append(self._request(method, request_id, {
                    "sessionId": self.session_id, "cwd": AGENT_DATA_DIR, "mcpServers": []}))
        elif method == "session/prompt":
            text = self._prompt_text(params)
            if not self.session_id or params.get("sessionId") != self.session_id:
                routed.to_browser.append(rpc_error(request_id, -32602, "unknown session"))
            elif text is None:
                routed.to_browser.append(rpc_error(
                    request_id, -32602, f"prompt must be 1 to {MAX_PROMPT_CHARS} characters of text"))
            else:
                routed.prompt_text, routed.prompt_id = text, request_id
                routed.to_agent.append(self._request(method, request_id, {
                    "sessionId": self.session_id, "prompt": [{"type": "text", "text": text}]}))
        else:
            routed.to_browser.append(rpc_error(request_id, -32601, f"{method} is not available in the web console"))
        return routed

    @staticmethod
    def _prompt_text(params: dict) -> str | None:
        blocks = params.get("prompt")
        if not isinstance(blocks, list) or not blocks:
            return None
        texts = [b.get("text") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
        if len(texts) != len(blocks) or not all(isinstance(t, str) for t in texts):
            return None
        text = "".join(texts)
        return text if text.strip() and len(text) <= MAX_PROMPT_CHARS else None

    def cancel_prompt(self, request_id: Any) -> None:
        """The prompt was refused here (e.g. no balance): its answer will not come from Hermes."""
        self._browser_calls.pop(self._key(request_id), None)

    def from_agent(self, message: dict) -> Routed:
        routed = Routed()
        method, request_id = message.get("method"), message.get("id")
        if method is None:
            method_called = self._browser_calls.pop(self._key(request_id), None)
            if method_called is None:
                return routed
            result = message.get("result")
            if method_called == "session/new" and isinstance(result, dict) and isinstance(result.get("sessionId"), str):
                self.session_id = routed.new_session_id = result["sessionId"]
            routed.to_browser.append({k: message[k] for k in ("jsonrpc", "id", "result", "error") if k in message})
        elif request_id is None:
            if method == "session/update":
                routed.to_browser.append(message)
        elif method == _PERMISSION_METHOD:
            self._open_questions.add(self._key(request_id))
            routed.to_browser.append(message)
        else:
            # fs/*, terminal/*, elicitation/* and anything new: this client offers none of them.
            routed.to_agent.append(rpc_error(request_id, -32601, f"{method} is not supported by this client"))
        return routed


def ready_message(session_id: str | None) -> dict:
    return {"jsonrpc": "2.0", "method": READY_METHOD, "params": {"sessionId": session_id}}


class ConsoleTickets:
    """Single-use tickets that let a browser open the console WebSocket (it cannot send an Authorization
    header there). Kept in memory: the service runs one process."""

    def __init__(self) -> None:
        self._tickets: dict[str, tuple[uuid.UUID, uuid.UUID, float]] = {}

    def issue(self, user_id: uuid.UUID, agent_id: uuid.UUID) -> str:
        now = time.monotonic()
        self._tickets = {k: v for k, v in self._tickets.items() if v[2] > now}
        ticket = secrets.token_urlsafe(32)
        self._tickets[hashlib.sha256(ticket.encode()).hexdigest()] = (user_id, agent_id, now + TICKET_TTL_SECONDS)
        return ticket

    def redeem(self, ticket: str, agent_id: uuid.UUID) -> uuid.UUID | None:
        """The user the ticket was issued to, if it is fresh and for this agent; it cannot be used again."""
        entry = self._tickets.pop(hashlib.sha256(ticket.encode()).hexdigest(), None)
        if entry is None or entry[2] < time.monotonic() or entry[1] != agent_id:
            return None
        return entry[0]
