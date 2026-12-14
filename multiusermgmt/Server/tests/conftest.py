"""Fixtures: a throwaway PostgreSQL (pgserver) loaded with sql/01_schema.sql, and an app wired to fakes."""

from __future__ import annotations

import json
import socket
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER_DIR))

from agent_runtime import ContainerInfo, ContainerMissing, ExecExit, ExecOutput, ProfileError, RuntimeUnavailable
from config import Settings
from server import create_app

TABLES = ("agent_messages", "billing_records", "agents", "user_containers", "accounts", "auth_sessions", "oauth_states",
          "user_identities", "email_verifications", "users")


class FakeMailer:
    def __init__(self) -> None:
        self.codes: dict[str, list[str]] = {}

    async def send_verification_code(self, email: str, code: str) -> None:
        self.codes.setdefault(email, []).append(code)


class FakeAcpAgent(threading.Thread):
    """``hermes acp`` behind ``podman exec -i``: raw JSON lines in, Podman-framed JSON lines out. During a
    prompt it first asks the client for a file (which the server must refuse), logs to stderr, then asks
    a permission question and answers with the chosen option."""

    def __init__(self, sock: socket.socket) -> None:
        super().__init__(daemon=True)
        self.sock = sock
        self.received: list[dict] = []
        self._prompt = None

    def send(self, message: dict, stream: int = 1) -> None:
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode()
        self.sock.sendall(bytes([stream, 0, 0, 0]) + len(data).to_bytes(4, "big") + data)

    def reply(self, request_id, result) -> None:
        self.send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def run(self) -> None:
        with self.sock.makefile("rb") as lines:
            for line in lines:
                message = json.loads(line)
                self.received.append(message)
                method, request_id = message.get("method"), message.get("id")
                if method == "initialize":
                    self.reply(request_id, {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}})
                elif method == "session/new":
                    self.reply(request_id, {"sessionId": "S1"})
                elif method == "session/load":
                    self.send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "S1", "update": {
                        "sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "earlier"}}}})
                    self.reply(request_id, {})
                elif method == "session/prompt":
                    self._prompt = message
                    self.send({"jsonrpc": "2.0", "id": "fs-1", "method": "fs/read_text_file",
                               "params": {"sessionId": "S1", "path": "/opt/data/.env"}})
                    self.send({"jsonrpc": "2.0", "method": "log"}, stream=2)
                    self.send({"jsonrpc": "2.0", "id": "perm-1", "method": "session/request_permission", "params": {
                        "sessionId": "S1", "toolCall": {"toolCallId": "t1", "title": "rm -rf build"},
                        "options": [{"optionId": "allow", "name": "Allow once", "kind": "allow_once"},
                                    {"optionId": "deny", "name": "Reject", "kind": "reject_once"}]}})
                elif request_id == "perm-1" and self._prompt is not None:
                    choice = message["result"]["outcome"].get("optionId", "cancelled")
                    text = self._prompt["params"]["prompt"][0]["text"]
                    self.send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "S1", "update": {
                        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"echo: {text} ({choice})"}}}})
                    self.reply(self._prompt["id"], {"stopReason": "end_turn"})
                    self._prompt = None


class FakeRuntime:
    """Podman stand-in: one container per user (by name), the agents' profiles in it."""

    def __init__(self) -> None:
        self.hosts: dict[str, str] = {}  # container name -> host it was created on
        self.down: set[str] = set()      # hosts whose Podman is unreachable
        self.containers: dict[str, ContainerInfo] = {}
        self.specs: dict[str, object] = {}  # container name -> ContainerSpec it was created with
        self.profiles: dict[str, dict[str, dict[str, str]]] = {}  # container -> profile -> last applied env
        self.ensured: list[str] = []     # ensure_container calls
        self.commands: list[tuple[str, list[str]]] = []
        self.paused: list[str] = []
        self.removed: list = []          # ContainerSpecs passed to remove_container()
        self.deleted_profiles: list[tuple[str, str]] = []
        self.parked: set[tuple[str, str]] = set()  # (container, profile) not served by its gateway
        self.fail_provision = False
        self.unavailable = False
        self.profile_error: str | None = None  # configure_profile raises ProfileError(created=True)
        self.consoles: list[FakeAcpAgent] = []
        self.console_argv: list[list[str]] = []

    def _reach(self, host):
        if host in self.down:
            raise RuntimeUnavailable(f"host {host} unreachable")
        if self.unavailable:
            raise RuntimeUnavailable("podman socket unreachable")

    def ensure_container(self, spec):
        if self.fail_provision:
            raise RuntimeError("image pull failed")
        self._reach(spec.host)
        self.ensured.append(spec.container_name)
        if spec.container_name not in self.containers:
            self.specs[spec.container_name] = spec
            self.hosts[spec.container_name] = spec.host
            self.profiles[spec.container_name] = {}
        self.containers[spec.container_name] = ContainerInfo(
            id=f"cid-{spec.container_id}", name=spec.container_name, state="running", owner_id=spec.owner_id)
        return f"cid-{spec.container_id}"

    def configure_profile(self, host, container_name, profile, env):
        self._reach(host)
        if container_name not in self.containers:
            raise ContainerMissing(container_name)
        self.profiles[container_name][profile] = env
        self.parked.discard((container_name, profile))
        if self.profile_error:
            raise ProfileError(self.profile_error, created=True)

    def delete_profile(self, host, container_name, profile):
        self._reach(host)
        self.profiles[container_name].pop(profile, None)
        self.deleted_profiles.append((container_name, profile))

    def park_profile(self, host, container_name, profile):
        self._reach(host)
        if container_name not in self.containers:
            raise ContainerMissing(container_name)
        self.parked.add((container_name, profile))

    def remove_container(self, spec):
        self._reach(spec.host)
        self.removed.append(spec)
        self.containers.pop(spec.container_name, None)
        self.profiles.pop(spec.container_name, None)

    def list_containers(self, host, owner_id):
        self._reach(host)
        return [c for name, c in self.containers.items() if c.owner_id == owner_id and self.hosts[name] == host]

    def list_managed_containers(self, host):
        self._reach(host)
        return [c for name, c in self.containers.items() if self.hosts[name] == host]

    def ensure_running(self, host, container_name):
        self._reach(host)
        assert self.hosts[container_name] == host
        self._set_state(container_name, "running")

    def _set_state(self, container_name, state):
        old = self.containers[container_name]
        self.containers[container_name] = ContainerInfo(id=old.id, name=container_name, state=state,
                                                        owner_id=old.owner_id)

    def pause(self, host, container_name):
        self._reach(host)
        if container_name not in self.containers:
            raise ContainerMissing(container_name)
        assert self.hosts[container_name] == host
        self.paused.append(container_name)
        self._set_state(container_name, "exited")

    def open_console(self, host, container_name, argv):
        self._reach(host)
        self.console_argv.append(argv)
        ours, theirs = socket.socketpair()
        agent = FakeAcpAgent(theirs)
        agent.start()
        self.consoles.append(agent)
        return ours

    def exec_stream(self, host, container_name, argv):
        assert self.hosts[container_name] == host
        self.commands.append((container_name, argv))
        yield ExecOutput("stdout", "你好，")
        yield ExecOutput("stdout", "我是 Hermes")
        yield ExecExit(0)

    def ping(self, host):
        if host in self.down:
            raise RuntimeUnavailable(f"host {host} unreachable")

    def close(self):
        pass

def qq_provider(request: httpx.Request) -> httpx.Response:
    """QQ Connect's three endpoints, for app id 101 and one fixed user."""
    path = request.url.path
    if path == "/oauth2.0/token":
        assert request.url.params["code"] == "good-code"
        return httpx.Response(200, json={"access_token": "qq-token", "expires_in": 7776000})
    if path == "/oauth2.0/me":
        return httpx.Response(200, json={"client_id": "101", "openid": "OPENID-1", "unionid": "UNION-1"})
    if path == "/user/get_user_info":
        return httpx.Response(200, json={"ret": 0, "nickname": "小企鹅", "figureurl_qq_2": "https://q.qlogo.cn/a.png"})
    return httpx.Response(404)


def wechat_provider(people: dict, request: httpx.Request) -> httpx.Response:
    """WeChat's token and userinfo endpoints. ``people`` maps an app id to the openid the user has in it;
    ``people["unionid"]`` (None = not returned) is shared across apps of one Open Platform account."""
    params = request.url.params
    if request.url.path == "/sns/oauth2/access_token":
        if params["code"] != "good-code" or params["secret"] != f"{params['appid']}-secret":
            return httpx.Response(200, text='{"errcode": 40029, "errmsg": "invalid code"}')
        body = {"access_token": f"tok-{params['appid']}", "openid": people[params["appid"]], "scope": "snsapi_login"}
        return httpx.Response(200, text=json.dumps(body))  # WeChat answers text/plain
    if request.url.path == "/sns/userinfo":
        body = {"openid": params["openid"], "nickname": "微信小明", "headimgurl": "https://thirdwx.qlogo.cn/m.png"}
        if people.get("unionid"):
            body["unionid"] = people["unionid"]
        return httpx.Response(200, text=json.dumps(body))
    return httpx.Response(404)


@pytest.fixture(scope="session")
def database_url(tmp_path_factory):
    pgserver = pytest.importorskip("pgserver")
    server = pgserver.get_server(tmp_path_factory.mktemp("pgdata"), cleanup_mode="stop")
    server.psql("CREATE DATABASE mum_test;")
    url = server.get_uri("mum_test")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute((SERVER_DIR / "sql" / "01_schema.sql").read_text(encoding="utf-8"))
    return url


@pytest.fixture
def env(database_url):
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(f"TRUNCATE {', '.join(TABLES)} CASCADE")
    settings = Settings(database_url=database_url, jwt_secret="t" * 48, public_base_url="http://testserver",
                        verification_resend_seconds=0, qq_app_id="101", qq_app_key="qq-key",
                        wechat_app_id="wx-web", wechat_app_secret="wx-web-secret",
                        wechat_mp_app_id="wx-mp", wechat_mp_app_secret="wx-mp-secret",
                        signup_bonus_cents=1000, agent_create_fee_cents=200, max_agents_per_user=3,
                        model_config_key=bytes(range(32)))
    mailer, runtime = FakeMailer(), FakeRuntime()
    wechat_people = {"wx-web": "WEB-OPENID", "wx-mp": "MP-OPENID", "unionid": "WX-UNION"}

    def providers(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.weixin.qq.com":
            return wechat_provider(wechat_people, request)
        return qq_provider(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(providers))
    app = create_app(settings, runtime=runtime, http_client=http, mailer=mailer)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, mailer=mailer, runtime=runtime, database_url=database_url,
                              settings=settings, http=http, wechat_people=wechat_people)
