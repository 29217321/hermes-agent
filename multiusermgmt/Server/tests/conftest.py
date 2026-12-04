"""Fixtures: a throwaway PostgreSQL (pgserver) loaded with sql/01_schema.sql, and an app wired to fakes."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER_DIR))

from agent_runtime import ContainerInfo, ExecExit, ExecOutput, RuntimeUnavailable  # noqa: E402
from config import Settings  # noqa: E402
from server import create_app  # noqa: E402

TABLES = ("agent_messages", "billing_records", "agents", "accounts", "auth_sessions", "oauth_states",
          "user_identities", "email_verifications", "users")


class FakeMailer:
    def __init__(self) -> None:
        self.codes: dict[str, list[str]] = {}

    async def send_verification_code(self, email: str, code: str) -> None:
        self.codes.setdefault(email, []).append(code)


class FakeRuntime:
    def __init__(self) -> None:
        self.owners: dict[str, str] = {}
        self.containers: dict[str, ContainerInfo] = {}
        self.commands: list[tuple[str, list[str]]] = []
        self.stopped: list[str] = []
        self.envs: dict[str, dict[str, str]] = {}  # container name -> environment it was (re)created with
        self.replaced: list[str] = []
        self.fail_provision = False
        self.unavailable = False

    def provision(self, spec, env):
        if self.fail_provision:
            raise RuntimeError("image pull failed")
        self.envs[spec.container_name] = env
        self.containers[spec.container_name] = ContainerInfo(
            id=f"cid-{spec.agent_id}", name=spec.container_name, state="running", agent_id=spec.agent_id)
        self.owners[spec.container_name] = spec.owner_id
        return f"cid-{spec.agent_id}"

    def replace(self, spec, env):
        if self.unavailable:
            raise RuntimeUnavailable("podman socket unreachable")
        self.envs[spec.container_name] = env
        self.replaced.append(spec.container_name)
        return f"cid-{spec.agent_id}-{len(self.replaced)}"

    def list_containers(self, owner_id):
        return [c for name, c in self.containers.items() if self.owners[name] == owner_id]

    def list_managed_containers(self):
        return list(self.containers.values())

    def ensure_running(self, container_name):
        assert container_name in self.containers

    def stop(self, container_name):
        if self.unavailable:
            raise RuntimeUnavailable("podman socket unreachable")
        self.stopped.append(container_name)
        self.containers[container_name] = ContainerInfo(
            id=self.containers[container_name].id, name=container_name, state="exited",
            agent_id=self.containers[container_name].agent_id)

    def exec_stream(self, container_name, argv):
        self.commands.append((container_name, argv))
        yield ExecOutput("stdout", "你好，")
        yield ExecOutput("stdout", "我是 Hermes")
        yield ExecExit(0)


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
                        signup_bonus_cents=1000, agent_create_fee_cents=200, max_agents_per_user=3,
                        model_config_key=bytes(range(32)))
    mailer, runtime = FakeMailer(), FakeRuntime()
    http = httpx.AsyncClient(transport=httpx.MockTransport(qq_provider))
    app = create_app(settings, runtime=runtime, http_client=http, mailer=mailer)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, mailer=mailer, runtime=runtime, database_url=database_url,
                              settings=settings, http=http)
