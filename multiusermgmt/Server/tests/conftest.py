"""Fixtures: a throwaway PostgreSQL (pgserver) loaded with sql/01_schema.sql, and an app wired to fakes."""

from __future__ import annotations

import asyncio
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
          "user_identities", "email_verifications", "users", "admin_users", "admin_sessions", "platform_defaults",
          "platform_models")


class FakeMailer:
    def __init__(self) -> None:
        self.codes: dict[str, list[str]] = {}

    async def send_verification_code(self, email: str, code: str) -> None:
        self.codes.setdefault(email, []).append(code)


class FakeTerminalProgram(threading.Thread):
    """Hermes' command-line chat behind ``podman exec -t``: raw bytes both ways. It prints a banner, then
    echoes every chunk it reads as ``got <repr>``; ``exit`` ends it, as a crash would."""

    banner = ("\r\n\x1b[2J\x1b[H☤ NOUS HERMES\r\n"
              "Session local-abcdef found but has no messages. Starting fresh.\r\n"
              "Welcome to Hermes Agent! Type your message or /help for commands.\r\n"
              "\x1b[33m✦ Tip: /help\x1b[0m\r\nHermes 你好\r\n── web-console ──\r\n❯ ").encode()

    def __init__(self, sock: socket.socket, argv: list[str]) -> None:
        super().__init__(daemon=True)
        self.sock, self.argv = sock, argv
        self.received = bytearray()

    def run(self) -> None:
        try:
            self.sock.sendall(self.banner)
            while data := self.sock.recv(65536):
                self.received += data
                if b"exit" in data:
                    break
                self.sock.sendall(f"got {data!r}\r\n".encode())
        except OSError:
            pass
        finally:
            self.sock.close()


class FakeRuntime:

    def profile_file(self, spec, profile, action, name, data=b""):
        key = (spec.host, spec.container_name, profile, name)
        if action == "put":
            self.files[key] = data
        elif action == "delete":
            self.files.pop(key, None)
        elif action == "list":
            return json.dumps(["report.txt", "图表/plot.svg"]).encode()
        elif action == "export":
            return b"report"
        else:
            return self.files[key]
        return b""

    def sync_policy(self, host, config, dotenv, certificate, *, check):
        self._reach(host)
        if check:
            if self.policies.get(host) != (config, dotenv):
                raise RuntimeUnavailable("host policy mismatch")
        else:
            self.policies[host] = (config, dotenv)

    def apply_resources(self, spec):
        self.resources = spec.policy

    """Podman stand-in: one container per user (by name), the agents' profiles in it."""

    def __init__(self) -> None:
        self.files = {}
        self.policies = {}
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
        self.terminals: list[FakeTerminalProgram] = []
        self.relay_tokens: dict[str, tuple[str, int]] = {}
        self.resizes: list[tuple[str, int, int]] = []
        self.connector_files: dict[tuple[str, str], tuple[str, str, list[str]]] = {}  # last write_connectors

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

    def publish_relay_token(self, spec, profile, token, expires):
        self._reach(spec.host)
        self.relay_tokens[profile] = (token, expires)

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

    def remove_container(self, spec, *, expected_id=None):
        self._reach(spec.host)
        self.removed.append(spec)
        self.containers.pop(spec.container_name, None)
        self.profiles.pop(spec.container_name, None)

    def list_containers(self, host, owner_id):
        self._reach(host)
        return [c for name, c in self.containers.items() if c.owner_id == owner_id and self.hosts[name] == host]

    def catalog(self, host):
        self._reach(host)
        return {"web": ["web_search"], "stt": ["transcribe"]}, {"hermes-agent": "general", "codex": "coding"}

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

    def check_native_console(self, host, container_name, user_id, *, verify_only=False):
        return "100:42"

    def open_terminal(self, host, container_name, argv, cols, rows, *, profile, light):
        self._reach(host)
        assert self.containers[container_name].state == "running"
        ours, theirs = socket.socketpair()
        program = FakeTerminalProgram(theirs, argv)
        program.light = light
        program.start()
        self.terminals.append(program)
        exec_id = f"exec-{len(self.terminals)}"
        self.resizes.append((exec_id, cols, rows))
        return exec_id, ours

    def write_connectors(self, host, container_name, profile, data, skill, reset_state):
        self._reach(host)
        self.connector_files[(container_name, profile)] = (data, skill, reset_state)

    def resize_terminal(self, host, exec_id, cols, rows):
        self._reach(host)
        self.resizes.append((exec_id, cols, rows))

    def exec_stream(self, host, container_name, argv, timeout=900):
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
    settings = Settings(database_url=database_url, jwt_secret="t" * 48, public_base_url="https://testserver",
                        podman_url="unix:///run/test/podman.sock",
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
    # Psycopg async connections require a selector event loop on Windows.
    with TestClient(app, backend_options={"loop_factory": asyncio.SelectorEventLoop}) as client:
        yield SimpleNamespace(client=client, mailer=mailer, runtime=runtime, database_url=database_url,
                              settings=settings, http=http, wechat_people=wechat_people)
