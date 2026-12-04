"""End-to-end API behaviour against a real PostgreSQL, with Podman, SMTP and QQ replaced by fakes."""

from __future__ import annotations

import io
import json
import time
from urllib.parse import parse_qs, urlsplit

import psycopg
import pytest
from fastapi.testclient import TestClient
from podman.errors import APIError

import os
import subprocess

from agent_runtime import (BOOT_SCRIPT, STOP_TIMEOUT_SECONDS, AgentSpec, ExecExit, ExecOutput, PodmanRuntime,
                           hermes_console_command)
from podman.errors import NotFound
from secretbox import SecretBox
from agent_runtime import ContainerInfo
from config import ConfigError, Settings, load_settings
from server import create_app

FETCH = {"X-Requested-With": "fetch"}


def register_and_verify(env, email="alice@example.com", password="correct-horse-1"):
    assert env.client.post("/api/auth/register", json={"email": email, "password": password}).status_code == 202
    response = env.client.post("/api/auth/verify-email",
                               json={"email": email, "code": env.mailer.codes[email][-1], "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_email_registration_login_refresh_and_logout(env):
    c = env.client
    c.post("/api/auth/register", json={"email": "Bob@Example.com", "password": "s3cret-pass"})
    assert c.post("/api/auth/login", json={"email": "bob@example.com", "password": "s3cret-pass"}).json()[
        "detail"]["code"] == "email_not_verified"

    code = env.mailer.codes["bob@example.com"][-1]
    wrong = c.post("/api/auth/verify-email", json={"email": "bob@example.com", "code": code, "password": "nope"})
    assert wrong.status_code == 400
    assert c.post("/api/auth/verify-email",
                  json={"email": "bob@example.com", "code": code, "password": "s3cret-pass"}).status_code == 200

    c.cookies.clear()
    login = c.post("/api/auth/login", json={"email": "bob@example.com", "password": "s3cret-pass"})
    assert login.status_code == 200 and login.json()["user"]["email"] == "bob@example.com"
    account = c.get("/api/account", headers={"Authorization": f"Bearer {login.json()['access_token']}"}).json()
    assert (account["email"], account["email_verified"], account["balance_cents"]) == ("bob@example.com", True, 1000)

    assert c.post("/api/auth/refresh").status_code == 403  # no CSRF header
    refreshed = c.post("/api/auth/refresh", headers=FETCH)
    assert refreshed.status_code == 200 and refreshed.json()["user"]["id"] == account["user_id"]

    assert c.post("/api/auth/logout", headers=FETCH).status_code == 204
    assert c.post("/api/auth/refresh", headers=FETCH).status_code == 401
    old = {"Authorization": f"Bearer {refreshed.json()['access_token']}"}
    assert c.get("/api/account", headers=old).status_code == 401  # session revoked, token refused


def test_reregistering_a_pending_email_cannot_choose_its_password(env):
    c, email = env.client, "victim@example.com"
    c.post("/api/auth/register", json={"email": email, "password": "victim-pass-1"})
    victim_code = env.mailer.codes[email][-1]
    c.post("/api/auth/register", json={"email": email, "password": "attacker-pass"})
    attacker_code = env.mailer.codes[email][-1]

    assert c.post("/api/auth/verify-email",
                  json={"email": email, "code": attacker_code, "password": "victim-pass-1"}).status_code == 400
    assert c.post("/api/auth/verify-email",
                  json={"email": email, "code": victim_code, "password": "victim-pass-1"}).status_code == 200
    assert c.post("/api/auth/login", json={"email": email, "password": "attacker-pass"}).status_code == 401


def test_repeated_wrong_passwords_lock_the_account(env):
    register_and_verify(env)
    for _ in range(5):
        env.client.post("/api/auth/login", json={"email": "alice@example.com", "password": "wrong"})
    locked = env.client.post("/api/auth/login", json={"email": "alice@example.com", "password": "correct-horse-1"})
    assert locked.status_code == 429


def test_agent_create_list_console_and_billing(env):
    c, auth = env.client, register_and_verify(env)
    created = c.post("/api/agents", json={"name": "  代码   助手 "}, headers=auth)
    assert created.status_code == 202 and created.json()["status"] == "creating"
    agent_id = created.json()["id"]
    assert created.json()["name"] == "代码 助手"

    assert c.get(f"/api/agents/{agent_id}", headers=auth).json()["status"] == "running"
    listing = c.get("/api/agents", headers=auth).json()
    assert listing["runtime_available"] is True
    assert [(a["id"], a["container_state"]) for a in listing["items"]] == [(agent_id, "running")]

    stream = c.post(f"/api/agents/{agent_id}/messages", json={"text": "-h 帮我看看"}, headers=auth)
    assert stream.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in stream.text.splitlines()]
    assert [e["type"] for e in events] == ["start", "output", "output", "done"]
    assert events[-1]["exit_code"] == 0
    container_name, argv = env.runtime.commands[-1]
    assert container_name == created.json()["container_name"]
    assert argv == hermes_console_command("-h 帮我看看") and argv[-1] == "--query=-h 帮我看看"

    history = c.get(f"/api/agents/{agent_id}/messages", headers=auth).json()
    assert [(m["role"], m["content"], m["exit_code"]) for m in history] == [
        ("user", "-h 帮我看看", None), ("agent", "你好，我是 Hermes", 0)]
    assert c.get(f"/api/agents/{agent_id}", headers=auth).json()["busy"] is False

    account = c.get("/api/account", headers=auth).json()
    billing = c.get("/api/account/billing", headers=auth).json()
    assert account["balance_cents"] == 800
    assert [(r["kind"], r["amount_cents"], r["balance_after_cents"]) for r in billing["items"]] == [
        ("agent_create", -200, 800), ("signup_bonus", 1000, 1000)]

    other = register_and_verify(env, "mallory@example.com")
    assert c.get(f"/api/agents/{agent_id}", headers=other).status_code == 404
    assert c.post(f"/api/agents/{agent_id}/messages", json={"text": "hi"}, headers=other).status_code == 404
    assert c.get("/api/agents", headers=other).json()["items"] == []


def test_failed_provisioning_is_refunded(env):
    c, auth = env.client, register_and_verify(env)
    env.runtime.fail_provision = True
    agent_id = c.post("/api/agents", json={"name": "broken"}, headers=auth).json()["id"]
    agent = c.get(f"/api/agents/{agent_id}", headers=auth).json()
    assert agent["status"] == "failed" and "image pull failed" not in agent["error"]
    assert c.get("/api/account", headers=auth).json()["balance_cents"] == 1000
    kinds = [r["kind"] for r in c.get("/api/account/billing", headers=auth).json()["items"]]
    assert kinds == ["refund", "agent_create", "signup_bonus"]
    assert c.post(f"/api/agents/{agent_id}/messages", json={"text": "hi"}, headers=auth).status_code == 409


def test_agent_limit_and_insufficient_balance(env):
    c, auth = env.client, register_and_verify(env)
    for name in ("a", "b", "c"):
        assert c.post("/api/agents", json={"name": name}, headers=auth).status_code == 202
    assert c.post("/api/agents", json={"name": "d"}, headers=auth).json()["detail"]["code"] == "agent_limit"

    poor = register_and_verify(env, "poor@example.com")
    with psycopg.connect(env.database_url, autocommit=True) as conn:
        conn.execute("UPDATE accounts a SET balance_cents = 100 FROM users u "
                     "WHERE u.id = a.user_id AND u.email = 'poor@example.com'")
    refused = c.post("/api/agents", json={"name": "x"}, headers=poor)
    assert refused.status_code == 402
    assert c.get("/api/agents", headers=poor).json()["items"] == []  # the agent row rolled back with the charge


def test_terminating_an_agent_stops_its_container_and_frees_a_slot(env):
    c, auth = env.client, register_and_verify(env)
    ids = [c.post("/api/agents", json={"name": n}, headers=auth).json()["id"] for n in ("a", "b", "c")]
    c.post(f"/api/agents/{ids[0]}/messages", json={"text": "hi"}, headers=auth)
    container = c.get(f"/api/agents/{ids[0]}", headers=auth).json()["container_name"]

    other = register_and_verify(env, "mallory@example.com")
    assert c.post(f"/api/agents/{ids[0]}/stop", headers=other).status_code == 404

    stopped = c.post(f"/api/agents/{ids[0]}/stop", headers=auth)
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "stopped" and stopped.json()["stopped_at"]
    assert env.runtime.stopped == [container]
    assert c.post(f"/api/agents/{ids[0]}/stop", headers=auth).status_code == 200  # idempotent
    assert env.runtime.stopped == [container]

    refused = c.post(f"/api/agents/{ids[0]}/messages", json={"text": "hi"}, headers=auth)
    assert refused.json()["detail"]["code"] == "agent_stopped"
    assert len(c.get(f"/api/agents/{ids[0]}/messages", headers=auth).json()) == 2  # transcript kept
    listed = {a["id"]: (a["status"], a["container_state"]) for a in c.get("/api/agents", headers=auth).json()["items"]}
    assert listed[ids[0]] == ("stopped", "exited")
    assert c.post("/api/agents", json={"name": "d"}, headers=auth).status_code == 202


def test_terminate_is_rolled_back_when_podman_is_unreachable(env):
    c, auth = env.client, register_and_verify(env)
    agent_id = c.post("/api/agents", json={"name": "a"}, headers=auth).json()["id"]
    env.runtime.unavailable = True
    assert c.post(f"/api/agents/{agent_id}/stop", headers=auth).status_code == 503
    agent = c.get(f"/api/agents/{agent_id}", headers=auth).json()
    assert (agent["status"], agent["stopped_at"]) == ("running", None)


def test_restart_revives_nothing_a_user_terminated(env):
    """Podman 4.x (Ubuntu 24.04) keeps restart=always, so podman-restart.service revives stopped containers
    at boot; the next server start must stop them again and leave running agents alone."""
    c, auth = env.client, register_and_verify(env)
    keep, ended = (c.post("/api/agents", json={"name": n}, headers=auth).json() for n in ("keep", "ended"))
    c.post(f"/api/agents/{ended['id']}/stop", headers=auth)
    revived = env.runtime.containers[ended["container_name"]]
    env.runtime.containers[ended["container_name"]] = ContainerInfo(revived.id, revived.name, "running", revived.agent_id)
    env.runtime.stopped.clear()

    with TestClient(create_app(env.settings, runtime=env.runtime, http_client=env.http, mailer=env.mailer)):
        deadline = time.monotonic() + 5  # the re-stop pass runs in the background after start-up
        while not env.runtime.stopped and time.monotonic() < deadline:
            time.sleep(0.05)

    assert env.runtime.stopped == [ended["container_name"]]
    assert env.runtime.containers[keep["container_name"]].state == "running"


BASE_ENV = {"DATABASE_URL": "postgresql://x", "JWT_SECRET": "t" * 48,
            "MODEL_CONFIG_KEY": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="}


@pytest.mark.parametrize("image", ["hermes-agent:latest", "nousresearch/hermes-agent"])
def test_unqualified_image_names_are_rejected(image):
    with pytest.raises(ConfigError, match="registry"):
        load_settings({**BASE_ENV, "HERMES_AGENT_IMAGE": image})
    assert load_settings({**BASE_ENV, "HERMES_AGENT_IMAGE": "localhost/hermes-agent:latest"}).agent_image


@pytest.mark.parametrize("key", [None, "too-short", "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHg=="])
def test_model_config_key_must_be_32_bytes(key):
    env = {k: v for k, v in BASE_ENV.items() if k != "MODEL_CONFIG_KEY"}
    if key is not None:
        env["MODEL_CONFIG_KEY"] = key
    with pytest.raises(ConfigError, match="MODEL_CONFIG_KEY"):
        load_settings(env)
    assert load_settings(BASE_ENV).model_config_key == bytes(range(32))


MODEL = {"base_url": "https://llm.example.com/v1/", "model": "qwen-max", "api_token": "sk-secret-123456789"}


def model_env_for(base_url, model, token=None):
    env = {"MUM_MODEL_BASE_URL": base_url, "MUM_MODEL_NAME": model, "CUSTOM_BASE_URL": base_url,
           "OPENAI_BASE_URL": base_url}
    return {**env, "OPENAI_API_KEY": token} if token else env


def test_model_config_given_at_creation_reaches_the_container_and_the_token_stays_secret(env):
    c, auth = env.client, register_and_verify(env)
    created = c.post("/api/agents", json={"name": "a", "model_config": MODEL}, headers=auth)
    assert created.status_code == 202 and MODEL["api_token"] not in created.text
    assert created.json()["model"] == {"base_url": "https://llm.example.com/v1", "model": "qwen-max",
                                       "token_set": True, "token_hint": "…6789",
                                       "updated_at": created.json()["model"]["updated_at"]}
    agent_id, container = created.json()["id"], created.json()["container_name"]
    assert env.runtime.envs[container] == model_env_for("https://llm.example.com/v1", "qwen-max", MODEL["api_token"])

    for path in (f"/api/agents/{agent_id}/model-config", f"/api/agents/{agent_id}", "/api/agents"):
        response = c.get(path, headers=auth)
        assert response.status_code == 200 and MODEL["api_token"] not in response.text
    assert c.get(f"/api/agents/{agent_id}/model-config", headers=auth).json()["configured"] is True
    with psycopg.connect(env.database_url) as conn:
        stored = conn.execute("SELECT api_token_ciphertext, api_token_hint FROM agent_model_configs").fetchone()
    assert MODEL["api_token"].encode() not in bytes(stored[0]) and stored[1] == "…6789"


def test_changing_the_model_config_replaces_the_container(env):
    c, auth = env.client, register_and_verify(env)
    agent = c.post("/api/agents", json={"name": "a"}, headers=auth).json()
    url, name = f"/api/agents/{agent['id']}/model-config", agent["container_name"]
    assert env.runtime.envs[name] == {}
    assert c.get(url, headers=auth).json() == {"configured": False, "config": None, "applied": True,
                                              "apply_error": None}

    saved = c.put(url, json=MODEL, headers=auth).json()
    assert saved["applied"] is True and saved["config"]["model"] == "qwen-max"
    assert env.runtime.envs[name] == model_env_for("https://llm.example.com/v1", "qwen-max", MODEL["api_token"])
    assert c.get(f"/api/agents/{agent['id']}", headers=auth).json()["container_id"] == f"cid-{agent['id']}-1"

    # No token in the update: the stored one is kept.
    c.put(url, json={"base_url": "http://10.0.0.5:8000/v1", "model": "llama-3"}, headers=auth)
    assert env.runtime.envs[name] == model_env_for("http://10.0.0.5:8000/v1", "llama-3", MODEL["api_token"])

    other = register_and_verify(env, "mallory@example.com")
    assert c.put(url, json=MODEL, headers=other).status_code == 404
    assert c.get(url, headers=other).status_code == 404
    for bad in ({**MODEL, "base_url": "ftp://x"}, {**MODEL, "base_url": "https://u:p@x/v1"}, {**MODEL, "model": " "}):
        assert c.put(url, json=bad, headers=auth).status_code == 422

    cleared = c.delete(url, headers=auth).json()
    assert cleared["configured"] is False and env.runtime.envs[name] == {}
    assert env.runtime.replaced == [name, name, name]


def test_model_config_is_saved_even_when_the_container_cannot_restart(env):
    c, auth = env.client, register_and_verify(env)
    agent = c.post("/api/agents", json={"name": "a"}, headers=auth).json()
    url = f"/api/agents/{agent['id']}/model-config"
    env.runtime.unavailable = True
    saved = c.put(url, json=MODEL, headers=auth).json()
    assert saved["applied"] is False and saved["apply_error"] and saved["configured"] is True
    assert c.get(f"/api/agents/{agent['id']}", headers=auth).json()["busy"] is False

    env.runtime.unavailable = False
    c.post(f"/api/agents/{agent['id']}/stop", headers=auth)
    assert c.put(url, json=MODEL, headers=auth).json()["detail"]["code"] == "agent_stopped"


def test_secret_box_ties_a_ciphertext_to_its_agent_and_key():
    box = SecretBox(bytes(range(32)))
    blob = box.encrypt("sk-token", "agent-a")
    assert box.decrypt(blob, "agent-a") == "sk-token"
    with pytest.raises(ValueError):
        box.decrypt(blob, "agent-b")
    with pytest.raises(ValueError):
        SecretBox(bytes(32)).decrypt(blob, "agent-a")


def _run_boot_script(tmp_path, **env):
    """BOOT_SCRIPT under /bin/sh with a stub ``hermes`` that records its arguments."""
    log = tmp_path / "hermes.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "hermes"
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n')
    stub.chmod(0o755)
    subprocess.run(["sh", "-c", BOOT_SCRIPT], check=True, cwd=tmp_path,
                   env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "HERMES_HOME": str(tmp_path), **env})
    lines = log.read_text().splitlines()
    log.unlink()
    return lines


def test_boot_script_writes_the_model_into_hermes_config_and_reverts_it(tmp_path):
    marker = tmp_path / ".multiusermgmt-model"
    assert _run_boot_script(tmp_path) == ["gateway run"]

    tricky = "m $(touch pwned) `touch pwned`"
    assert _run_boot_script(tmp_path, MUM_MODEL_BASE_URL="https://x/v1", MUM_MODEL_NAME=tricky) == [
        "config set model.provider custom", "config set model.base_url https://x/v1",
        f"config set model.default {tricky}", "gateway run"]
    assert marker.exists() and not (tmp_path / "pwned").exists()

    assert _run_boot_script(tmp_path) == [
        "config set model.provider auto", "config unset model.base_url", "config unset model.default", "gateway run"]
    assert not marker.exists()
    assert _run_boot_script(tmp_path) == ["gateway run"]  # a configuration the user wrote by hand is left alone


def test_podman_replace_creates_the_new_container_before_touching_the_old_one():
    calls = []
    spec = AgentSpec("agent-1", "owner-1", "hermes-x", "hermes-x-data", "docker.io/nousresearch/hermes-agent:latest")

    class Old:
        def stop(self, **kwargs):
            calls.append("old.stop")

        def remove(self, **kwargs):
            calls.append("old.remove")

    class New:
        id = "new-id"

        def rename(self, name):
            calls.append(f"new.rename:{name}")

        def start(self):
            calls.append("new.start")

        def remove(self, **kwargs):
            calls.append("new.remove")

    class FakeClient:
        fail_create = False

        class containers:
            @staticmethod
            def get(name):
                if name == "hermes-x":
                    return Old()
                raise NotFound("no such container")

            @staticmethod
            def create(image, **kwargs):
                calls.append(f"create:{kwargs['name']}")
                assert kwargs["environment"] == {"MUM_MODEL_NAME": "m"}
                assert kwargs["command"] == ["sh", "-c", BOOT_SCRIPT]
                assert kwargs["volumes"] == {"hermes-x-data": {"bind": "/opt/data", "mode": "rw"}}
                if FakeClient.fail_create:
                    raise APIError("create failed")
                return New()

        def close(self):
            pass

    runtime = PodmanRuntime(Settings(database_url="unused", jwt_secret="t" * 48), client_factory=FakeClient)
    assert runtime.replace(spec, {"MUM_MODEL_NAME": "m"}) == "new-id"
    assert calls == ["create:hermes-x-next", "old.stop", "old.remove", "new.rename:hermes-x", "new.start"]

    calls.clear()
    FakeClient.fail_create = True
    with pytest.raises(Exception):
        runtime.replace(spec, {"MUM_MODEL_NAME": "m"})
    assert calls == ["create:hermes-x-next"]  # the running agent was not touched


@pytest.mark.parametrize("refuses_update", [False, True])
def test_podman_stop_disables_restart_before_stopping(refuses_update):
    calls = []

    class FakeContainer:
        def update(self, **kwargs):
            calls.append(("update", kwargs))
            if refuses_update:  # a Podman that cannot change the restart policy of an existing container
                raise APIError("restart policy update not supported")

        def stop(self, **kwargs):
            calls.append(("stop", kwargs))

    class FakeClient:
        class containers:
            @staticmethod
            def get(name):
                assert name == "hermes-x"
                return FakeContainer()

        def close(self):
            pass

    PodmanRuntime(Settings(database_url="unused", jwt_secret="t" * 48), client_factory=FakeClient).stop("hermes-x")
    assert calls == [("update", {"restart_policy": "no"}),
                     ("stop", {"timeout": STOP_TIMEOUT_SECONDS, "ignore": True})]


def test_qq_sign_in_creates_one_user_and_rejects_forged_state(env):
    c = env.client
    start = c.get("/api/auth/sso/qq/start", follow_redirects=False)
    location = urlsplit(start.headers["location"])
    assert location.netloc == "graph.qq.com"
    query = parse_qs(location.query)
    assert query["redirect_uri"] == ["http://testserver/api/auth/sso/qq/callback"]

    forged = c.get("/api/auth/sso/qq/callback", params={"code": "good-code", "state": "0" * 48},
                   follow_redirects=False)
    assert forged.headers["location"] == "/#/login?sso_error=state_invalid"

    # A failed callback clears the browser's state cookie, so the user starts over.
    restart = c.get("/api/auth/sso/qq/start", follow_redirects=False)
    state = parse_qs(urlsplit(restart.headers["location"]).query)["state"][0]
    done = c.get("/api/auth/sso/qq/callback", params={"code": "good-code", "state": state}, follow_redirects=False)
    assert done.headers["location"] == "/#/app/agents"
    token = c.post("/api/auth/refresh", headers=FETCH).json()["access_token"]
    account = c.get("/api/account", headers={"Authorization": f"Bearer {token}"}).json()
    assert account["email"] is None and account["display_name"] == "小企鹅" and account["balance_cents"] == 1000
    assert [i["provider"] for i in account["identities"]] == ["qq"]

    replay = c.get("/api/auth/sso/qq/callback", params={"code": "good-code", "state": state}, follow_redirects=False)
    assert replay.headers["location"] == "/#/login?sso_error=state_invalid"  # state is single-use

    c.cookies.clear()
    again = c.get("/api/auth/sso/qq/start", follow_redirects=False)
    state2 = parse_qs(urlsplit(again.headers["location"]).query)["state"][0]
    c.get("/api/auth/sso/qq/callback", params={"code": "good-code", "state": state2}, follow_redirects=False)
    token2 = c.post("/api/auth/refresh", headers=FETCH).json()["access_token"]
    assert c.get("/api/account", headers={"Authorization": f"Bearer {token2}"}).json()["user_id"] == account["user_id"]


def test_unconfigured_wechat_returns_to_login(env):
    assert env.client.get("/api/auth/providers").json() == {"email": True, "wechat": False, "qq": True}
    response = env.client.get("/api/auth/sso/wechat/start", follow_redirects=False)
    assert response.headers["location"] == "/#/login?sso_error=sso_disabled"


class _FakeResponse:
    def __init__(self, payload=None, raw=b""):
        self._payload, self.raw = payload, io.BytesIO(raw)

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload

    def close(self):
        pass


def _frame(stream_id: int, payload: bytes) -> bytes:
    return bytes([stream_id, 0, 0, 0]) + len(payload).to_bytes(4, "big") + payload


def test_podman_exec_stream_demultiplexes_output_and_reports_exit_code():
    ni = "你".encode()
    frames = _frame(1, b"hello " + ni[:1]) + _frame(2, b"warn") + _frame(1, ni[1:] + "好".encode())
    calls = []

    class FakeApi:
        def post(self, path, data=None, stream=False, timeout=None):
            calls.append((path, json.loads(data)))
            return _FakeResponse({"Id": "exec-1"}) if path.endswith("/exec") else _FakeResponse(raw=frames)

        def get(self, path):
            assert path == "/exec/exec-1/json"
            return _FakeResponse({"ExitCode": 3})

    class FakeClient:
        api = FakeApi()

        def close(self):
            pass

    runtime = PodmanRuntime(Settings(database_url="unused", jwt_secret="t" * 48), client_factory=FakeClient)
    argv = hermes_console_command("hi")
    events = list(runtime.exec_stream("hermes-x", argv))

    assert calls[0] == ("/containers/hermes-x/exec", {"AttachStdout": True, "AttachStderr": True,
                                                      "AttachStdin": False, "Tty": False, "Cmd": argv})
    stdout = "".join(e.text for e in events if isinstance(e, ExecOutput) and e.stream == "stdout")
    assert stdout == "hello 你好"
    assert ExecOutput("stderr", "warn") in events
    assert events[-1] == ExecExit(3)
