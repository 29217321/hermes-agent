"""End-to-end API behaviour against a real PostgreSQL, with Podman, SMTP and QQ replaced by fakes."""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from podman.errors import APIError

import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from agent_runtime import (BOOT_SCRIPT, STOP_TIMEOUT_SECONDS, ContainerSpec, ExecExit, ExecOutput, PodmanRuntime,
                           hermes_console_command, profile_name)
from podman.errors import NotFound
from secretbox import SecretBox
from agent_runtime import RuntimeUnavailable
from config import ConfigError, Settings, load_settings
from server import create_app, create_management_app

FETCH = {"X-Requested-With": "fetch"}


def register_and_verify(env, email="alice@example.com", password="correct-horse-1"):
    assert env.client.post("/api/auth/register", json={"email": email, "password": password}).status_code == 202
    response = env.client.post("/api/auth/verify-email",
                               json={"email": email, "code": env.mailer.codes[email][-1], "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_a_desktop_client_gets_the_refresh_token_in_the_body_and_the_web_page_keeps_the_cookie(env):
    c = env.client
    register_and_verify(env, "desk@example.com")
    c.cookies.clear()
    web = c.post("/api/auth/login", json={"email": "desk@example.com", "password": "correct-horse-1"})
    assert "refresh_token" not in web.json() and "mum_refresh" in web.cookies
    c.cookies.clear()

    desk = c.post("/api/auth/login", json={"email": "desk@example.com", "password": "correct-horse-1", "client": "desktop"})
    body = desk.json()
    assert desk.status_code == 200 and "mum_refresh" not in desk.cookies
    assert body["refresh_token"] and body["refresh_expires_in"] == 30 * 86400 and body["user"]["email"] == "desk@example.com"
    # No cookie, so no anti-CSRF header is needed; the refresh token itself stays valid.
    renewed = c.post("/api/auth/refresh", json={"refresh_token": body["refresh_token"]})
    assert renewed.status_code == 200 and "refresh_token" not in renewed.json()
    bearer = {"Authorization": f"Bearer {renewed.json()['access_token']}"}
    assert c.get("/api/account", headers=bearer).status_code == 200
    assert c.post("/api/auth/refresh", json={"refresh_token": "forged"}).status_code == 401
    # The cookie path still needs the header.
    assert c.post("/api/auth/refresh").status_code == 403

    assert c.post("/api/auth/logout", json={"refresh_token": body["refresh_token"]}).status_code == 204
    assert c.post("/api/auth/refresh", json={"refresh_token": body["refresh_token"]}).status_code == 401
    assert c.get("/api/account", headers=bearer).status_code == 401  # the session's access tokens end too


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
    agent_id, profile = created.json()["id"], created.json()["profile"]
    assert created.json()["name"] == "代码 助手" and profile == profile_name(agent_id)

    assert c.get(f"/api/agents/{agent_id}", headers=auth).json()["status"] == "running"
    listing = c.get("/api/agents", headers=auth).json()
    assert listing["runtime_available"] is True
    assert [(a["id"], a["container_state"]) for a in listing["items"]] == [(agent_id, "running")]
    container = created.json()["container_name"]
    assert list(env.runtime.profiles[container]) == [profile]

    stream = c.post(f"/api/agents/{agent_id}/messages", json={"text": "-h 帮我看看"}, headers=auth)
    assert stream.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in stream.text.splitlines()]
    assert [e["type"] for e in events] == ["start", "output", "output", "done"]
    assert events[-1]["exit_code"] == 0
    container_name, argv = env.runtime.commands[-1]
    assert container_name == container
    assert argv == hermes_console_command(profile, "-h 帮我看看") and argv[-1] == "--query=-h 帮我看看"
    assert argv[:3] == ["hermes", "-p", profile]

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


def test_a_users_agents_are_profiles_in_one_container_and_other_users_get_their_own(env):
    c, auth = env.client, register_and_verify(env)
    first, second = (c.post("/api/agents", json={"name": n}, headers=auth).json() for n in ("a", "b"))
    assert first["container_name"] == second["container_name"]
    container = first["container_name"]
    spec = env.runtime.specs[container]
    assert spec.data_dir.endswith(f"/users/{spec.owner_id}/containers/{spec.container_id}/hermes-home")
    assert sorted(env.runtime.profiles[container]) == sorted([first["profile"], second["profile"]])
    assert first["profile"] != second["profile"]

    other = register_and_verify(env, "bob@example.com")
    theirs = c.post("/api/agents", json={"name": "a"}, headers=other).json()
    assert theirs["container_name"] != container
    assert list(env.runtime.profiles[theirs["container_name"]]) == [theirs["profile"]]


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
    with psycopg.connect(env.database_url) as conn:  # and so did the container record
        assert conn.execute("SELECT count(*) FROM user_containers c JOIN users u ON u.id = c.user_id "
                            "WHERE u.email = 'poor@example.com'").fetchone()[0] == 0


def test_pausing_stops_the_container_only_when_none_of_the_users_agents_runs(env):
    c, auth = env.client, register_and_verify(env)
    one, two = (c.post("/api/agents", json={"name": n}, headers=auth).json() for n in ("one", "two"))
    container = one["container_name"]
    url = f"/api/agents/{one['id']}"
    c.post(f"{url}/messages", json={"text": "hi"}, headers=auth)

    other = register_and_verify(env, "mallory@example.com")
    assert c.post(f"{url}/pause", headers=other).status_code == 404

    paused = c.post(f"{url}/pause", headers=auth)
    assert paused.status_code == 200 and paused.json()["status"] == "paused" and paused.json()["paused_at"]
    assert env.runtime.paused == []  # "two" still runs in the same container
    assert env.runtime.parked == {(container, one["profile"])}  # ... but no longer serves "one" (nor its cron)
    assert c.post(f"{url}/pause", headers=auth).status_code == 200  # idempotent
    refused = c.post(f"{url}/messages", json={"text": "hi"}, headers=auth)
    assert refused.json()["detail"]["code"] == "agent_paused"
    assert c.put(f"{url}/model", json={"selected_model_id": None}, headers=auth).json()["detail"]["code"] == "agent_paused"

    c.post(f"/api/agents/{two['id']}/pause", headers=auth)
    assert env.runtime.paused == [container]
    listed = {a["id"]: (a["status"], a["container_state"]) for a in c.get("/api/agents", headers=auth).json()["items"]}
    assert listed[one["id"]] == ("paused", "exited")
    env.runtime.profiles[container].pop(one["profile"])  # e.g. a save that could not reach the container

    resumed = c.post(f"{url}/resume", headers=auth)
    assert resumed.status_code == 200 and resumed.json()["status"] == "running" and resumed.json()["paused_at"] is None
    assert env.runtime.containers[container].state == "running"
    assert one["profile"] in env.runtime.profiles[container]  # the saved settings are written again
    assert (container, one["profile"]) not in env.runtime.parked
    assert len(c.get(f"{url}/messages", headers=auth).json()) == 2  # transcript kept across the pause
    assert c.post(f"{url}/messages", json={"text": "again"}, headers=auth).status_code == 200
    assert c.get(f"/api/agents/{two['id']}", headers=auth).json()["status"] == "paused"


def test_paused_agents_hold_their_slot_until_deleted(env):
    c, auth = env.client, register_and_verify(env)
    ids = [c.post("/api/agents", json={"name": n}, headers=auth).json()["id"] for n in ("a", "b", "c")]
    c.post(f"/api/agents/{ids[0]}/pause", headers=auth)
    assert c.post("/api/agents", json={"name": "d"}, headers=auth).json()["detail"]["code"] == "agent_limit"
    assert c.request("DELETE", f"/api/agents/{ids[0]}", json={"confirm_name": "a"}, headers=auth).status_code == 204
    assert c.post("/api/agents", json={"name": "d"}, headers=auth).status_code == 202


def test_deleting_an_agent_removes_its_profile_and_the_last_one_the_container_after_a_second_confirmation(env):
    c, auth = env.client, register_and_verify(env)
    agent = c.post("/api/agents", json={"name": "研究助手"}, headers=auth).json()
    sibling = c.post("/api/agents", json={"name": "b"}, headers=auth).json()
    container = agent["container_name"]
    url = f"/api/agents/{agent['id']}"
    c.post(f"{url}/messages", json={"text": "hi"}, headers=auth)

    other = register_and_verify(env, "mallory@example.com")
    assert c.request("DELETE", url, json={"confirm_name": "研究助手"}, headers=other).status_code == 404
    wrong = c.request("DELETE", url, json={"confirm_name": "研究"}, headers=auth)
    assert wrong.status_code == 400 and wrong.json()["detail"]["code"] == "confirm_name_mismatch"
    assert c.request("DELETE", url, headers=auth).status_code == 422  # no confirmation at all

    env.runtime.unavailable = True
    assert c.request("DELETE", url, json={"confirm_name": "研究助手"}, headers=auth).status_code == 503
    assert c.get(url, headers=auth).json()["status"] == "running"  # rolled back, nothing lost
    env.runtime.unavailable = False

    assert c.request("DELETE", url, json={"confirm_name": "研究助手"}, headers=auth).status_code == 204
    assert env.runtime.deleted_profiles == [(container, agent["profile"])] and env.runtime.removed == []
    assert list(env.runtime.profiles[container]) == [sibling["profile"]]
    assert c.get(url, headers=auth).status_code == 404
    with psycopg.connect(env.database_url) as conn:
        assert conn.execute("SELECT count(*) FROM agent_messages").fetchone()[0] == 0
        # The creation charge stays in the ledger, detached from the deleted agent.
        assert conn.execute("SELECT count(*) FROM billing_records WHERE kind = 'agent_create' "
                            "AND agent_id IS NULL").fetchone()[0] == 1

    # The last agent takes the container and its whole data directory with it.
    spec = env.runtime.specs[container]
    env.runtime.unavailable = True
    assert c.request("DELETE", f"/api/agents/{sibling['id']}", json={"confirm_name": "b"}, headers=auth).status_code == 503
    with psycopg.connect(env.database_url) as conn:
        assert conn.execute("SELECT container_name FROM user_containers").fetchall() == [(container,)]
    env.runtime.unavailable = False
    assert c.request("DELETE", f"/api/agents/{sibling['id']}", json={"confirm_name": "b"}, headers=auth).status_code == 204
    assert [s.data_dir for s in env.runtime.removed] == [spec.data_dir]
    with psycopg.connect(env.database_url) as conn:
        assert conn.execute("SELECT count(*) FROM user_containers").fetchone()[0] == 0
    fresh = c.post("/api/agents", json={"name": "new"}, headers=auth).json()
    assert fresh["container_name"] != container  # a new container, not the removed one's name


def test_the_service_does_not_start_on_tables_that_do_not_match_the_schema(env):
    with psycopg.connect(env.database_url) as conn:
        conn.execute("ALTER TABLE agents RENAME COLUMN profile TO container_name")
        conn.commit()
    try:
        with pytest.raises(RuntimeError, match="run ./init.sh"):
            with TestClient(create_app(env.settings, runtime=env.runtime, http_client=env.http, mailer=env.mailer),
                            backend_options={"loop_factory": asyncio.SelectorEventLoop}):
                pass
    finally:
        with psycopg.connect(env.database_url) as conn:
            conn.execute("ALTER TABLE agents RENAME COLUMN container_name TO profile")
            conn.commit()


def test_pause_is_rolled_back_when_podman_is_unreachable(env):
    c, auth = env.client, register_and_verify(env)
    agent_id = c.post("/api/agents", json={"name": "a"}, headers=auth).json()["id"]
    env.runtime.unavailable = True
    assert c.post(f"/api/agents/{agent_id}/pause", headers=auth).status_code == 503
    agent = c.get(f"/api/agents/{agent_id}", headers=auth).json()
    assert (agent["status"], agent["paused_at"]) == ("running", None)


def test_interrupted_deletes_of_a_users_last_two_agents_remove_the_container(env):
    c, auth = env.client, register_and_verify(env)
    agents = [c.post("/api/agents", json={"name": n}, headers=auth).json() for n in ("a", "b")]
    with psycopg.connect(env.database_url) as conn:
        conn.execute("UPDATE agents SET status = 'deleting'")
        conn.commit()
    with TestClient(create_app(env.settings, runtime=env.runtime, http_client=env.http, mailer=env.mailer)):
        deadline = time.monotonic() + 5
        while not env.runtime.removed and time.monotonic() < deadline:
            time.sleep(0.02)
    assert [s.container_name for s in env.runtime.removed] == [agents[0]["container_name"]]
    with psycopg.connect(env.database_url) as conn:
        assert conn.execute("SELECT count(*) FROM agents").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM user_containers").fetchone()[0] == 0


def test_restart_revives_no_idle_container_and_finishes_interrupted_deletes(env):
    """Podman 4.x (Ubuntu 24.04) keeps restart=always, so podman-restart.service revives stopped containers
    at boot; the next server start must stop those of users with no running agent and leave the rest alone."""
    c, auth = env.client, register_and_verify(env)
    keep, gone = (c.post("/api/agents", json={"name": n}, headers=auth).json() for n in ("keep", "gone"))
    idle_auth = register_and_verify(env, "idle@example.com")
    idle = c.post("/api/agents", json={"name": "idle"}, headers=idle_auth).json()
    c.post(f"/api/agents/{idle['id']}/pause", headers=idle_auth)
    env.runtime._set_state(idle["container_name"], "running")
    env.runtime.paused.clear()
    with psycopg.connect(env.database_url) as conn:  # a delete cut short by a server stop
        conn.execute("UPDATE agents SET status = 'deleting' WHERE id = %s", (gone["id"],))
        conn.commit()

    with TestClient(create_app(env.settings, runtime=env.runtime, http_client=env.http, mailer=env.mailer)):
        deadline = time.monotonic() + 5  # both passes run in the background after start-up
        while (not env.runtime.paused or not env.runtime.deleted_profiles) and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.1)

    assert env.runtime.paused == [idle["container_name"]]
    assert env.runtime.containers[keep["container_name"]].state == "running"
    assert env.runtime.deleted_profiles == [(keep["container_name"], gone["profile"])]
    assert c.get(f"/api/agents/{gone['id']}", headers=auth).status_code == 404
    assert c.get(f"/api/agents/{keep['id']}", headers=auth).json()["status"] == "running"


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


def test_attachment_policy_and_expiry(env, admin_client):
    import attachments

    c, auth = env.client, register_and_verify(env)
    admin_login(c)
    config = {**DEFAULTS, "storage": {"agent_mb": 1, "user_mb": 1}}
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=config).status_code == 200
    agent = c.post("/api/agents", json={"name": "first"}, headers=auth).json()
    second = c.post("/api/agents", json={"name": "second"}, headers=auth).json()
    url = f"/api/agents/{agent['id']}/attachments"
    other = f"/api/agents/{second['id']}/attachments"
    rejected = c.post(url, files={"file": ("test.png", b"image")}, headers=auth)
    assert rejected.json()["detail"]["code"] == "no_vision"
    body = {"file": ("note.txt", b"x" * (1024 * 1024))}
    result = c.post(url, files=body, headers=auth)
    assert result.status_code == 201
    key = result.json()["id"]
    assert c.delete(other + "/" + key, headers=auth).status_code == 404
    assert c.post(other, files={"file": ("test.txt", b"x")}, headers=auth).status_code == 413
    with psycopg.connect(env.database_url) as conn:
        conn.execute("UPDATE agent_attachments SET expires_at=now()-interval '1 minute' WHERE id=%s", (key,))
    assert c.get(url + "/" + key, headers=auth).status_code == 404
    c.portal.call(attachments.remove_expired, c.app.state.pool, env.runtime)
    assert not env.runtime.files
    assert c.post(other, files={"file": ("test.txt", b"x")}, headers=auth).status_code == 201


def test_attachment_limits_follow_published_categories(env, admin_client):
    import attachments

    c, auth = env.client, register_and_verify(env)
    admin_login(c)
    config = {**DEFAULTS, "models": [{**FIRST, "supports_vision": True}]}
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=config).status_code == 200
    agent = c.post("/api/agents", json={"name": "media"}, headers=auth).json()
    url = f"/api/agents/{agent['id']}/attachments"
    defaults = {"images_mb": 10, "files_mb": 10, "audio_mb": 20, "video_mb": 100}
    changed = {"images_mb": 1, "files_mb": 2, "audio_mb": 3, "video_mb": 4}
    for expected in (defaults, changed):
        if expected == changed:
            result = c.put(ADMIN + "defaults", headers=ADMIN_HEADERS,
                           json={**config, "config_version": 1, "storage": changed})
            assert result.status_code == 200
        limits = c.get(url, headers=auth).json()["limits"]
        assert limits == c.get(ADMIN + "defaults").json()["defaults"]["storage"]
        current = {"policy": {"storage": limits}, "status": "running", "capabilities": {"supports_vision": True}}
        for name, key in [("a.JPG", "images_mb"), ("a.pdf", "files_mb"), ("a.m4a", "audio_mb"), ("a.MP4", "video_mb")]:
            assert limits[key] == expected[key]
            boundary = expected[key] * 1024**2
            attachments.check_file(current, name, boundary - 1, False)
            with pytest.raises(attachments.HTTPException) as rejected:
                attachments.check_file(current, name, boundary, False)
            assert rejected.value.status_code == 413
    sample = b"0000ftyp" + bytes(3 * 1024**2)
    assert c.post(url, files={"file": ("clip.mp4", sample)}, headers=auth).status_code == 201
    assert c.post(url, files={"file": ("song.m4a", sample)}, headers=auth).status_code == 413


def test_console_attachments(env, admin_client, monkeypatch):
    import wave

    from PIL import Image

    c, auth = env.client, register_and_verify(env)
    admin_login(c)
    config = {**DEFAULTS, "models": [{**FIRST, "supports_vision": True}, SECOND], "storage": {"count": 3}}
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=config).status_code == 200
    agent = c.post("/api/agents", json={"name": "a"}, headers=auth).json()
    base = f"/api/agents/{agent['id']}"
    url = base + "/attachments"
    profile = env.runtime.profiles[agent["container_name"]][agent["profile"]]
    assert "model.supports_vision=true" in profile["MUM_CONFIG_SET"]
    image = io.BytesIO()
    Image.new("RGB", (2, 2)).save(image, "PNG")

    def upload(name, data):
        return c.post(url, files={"file": (name, data)}, headers=auth)

    assert upload("bad.png", b"text").status_code == 422
    assert upload("bad.mp4", b"not a media file").status_code == 422
    sound = io.BytesIO()
    with wave.open(sound, "wb") as wav:
        wav.setparams((1, 1, 8000, 0, "NONE", ""))
        wav.writeframes(b"\x80" * 800)
    audio = upload("voice.WAV", sound.getvalue()).json()
    assert audio["mime_type"] == "audio/wav"
    assert c.get(url + "/" + audio["id"], headers=auth).content == sound.getvalue()
    assert upload("bad.webp", b"text").json()["detail"]["code"] == "bad_filename"
    assert upload("large.txt", b"x" * (20 * 1024**2)).status_code == 413
    assert upload("../test.txt", b"text").status_code == 422
    files = [upload("picture.png", image.getvalue()), upload("second.png", image.getvalue()),
             upload("note.txt", b"visible in relay")]
    assert [r.status_code for r in files] == [201] * 3
    ids = [r.json()["id"] for r in files]
    assert c.get(url, headers=auth).json()["limits"]["count"] == 3
    other = register_and_verify(env, "other@example.com")
    assert c.get(url + "/" + ids[0], headers=other).status_code == 404
    assert c.get(url + "/" + ids[0], headers=auth).content == image.getvalue()
    ticket = c.post(base + "/console/ticket", headers=auth).json()["ticket"]
    with c.websocket_connect(base + "/console/terminal?ticket=" + ticket, headers={"origin": "https://testserver"}) as ws:
        _read_until(ws, lambda out, ev: {"type": "readonly", "active": False} in ev)
        for selected, expected in [(ids * 2, "rejected"), ([audio["id"]], "submitted"),
                                   (ids, "submitted"), (ids, "rejected")]:
            ws.send_json({"type": "attachments", "attachment_ids": selected})
            _, events = _read_until(ws, lambda out, ev: ev)
            assert events[0]["type"] == expected, events

    async def send(request, **kwargs):
        parts = json.loads(request.content)["messages"][0]["content"]
        if "voice.WAV" in parts[0]["text"]:
            assert any("voice.WAV" in p.get("text", "") and "/attachments/" in p["text"] for p in parts)
        else:
            assert sum(p["type"] == "image_url" for p in parts) == 2
            assert any("visible in relay" in p.get("text", "") for p in parts)
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=b"data: [DONE]\n\n")

    monkeypatch.setattr(env.http, "send", send)
    received = env.runtime.terminals[0].received
    wait_until(lambda: received.endswith(b"\x1b[201~\r"))
    media, submitted = [turn.removeprefix("\x1b[200~") for turn in received.decode().split("\x1b[201~\r") if turn]
    assert "voice.WAV" in media
    assert "visible in relay" not in submitted and "note.txt" in submitted
    body = {"model": profile["MUM_MODEL_NAME"], "stream": True,
            "messages": [{"role": "user", "content": submitted}]}
    headers = {"Authorization": "Bearer " + env.runtime.relay_tokens[agent["profile"]][0]}
    assert c.post("/api/relay/v1/chat/completions", headers=headers,
                  json={**body, "messages": [{"role": "user", "content": media}]}).status_code == 200
    assert c.post("/api/relay/v1/chat/completions", headers=headers, json=body).status_code == 200
    assert c.post(base + "/console/new-session", headers=auth).status_code == 200
    assert c.post("/api/relay/v1/chat/completions", headers=headers, json=body).status_code == 422
    assert c.delete(url + "/" + ids[0], headers=auth).status_code == 204
    assert len(env.runtime.files) == 3
    assert c.get(url + "/exports", headers=auth).json() == ["report.txt", "图表/plot.svg"]
    direct = url + "/exports/download"
    assert c.get(direct, params={"name": "../config.yaml"}, headers=auth).status_code == 422
    assert c.get(direct, params={"name": "report.txt"}, headers=other).status_code == 404
    response = c.get(direct, params={"name": "图表/plot.svg"}, headers=auth)
    assert response.content == b"report" and "plot.svg" in response.headers["Content-Disposition"]
    assert len(env.runtime.files) == 3
    assert c.post(url + "?export=../config.yaml", headers=auth).status_code == 422
    result = c.post(url + "?export=report.txt", headers=auth).json()
    assert result["status"] == "generated"
    assert c.get(url + "/" + result["id"], headers=auth).content == b"report"


def test_catalog_and_relay_keep_upstream_credentials_out_of_profiles(env, admin_client, monkeypatch, caplog):
    c, auth = env.client, register_and_verify(env)
    admin_login(c)
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=DEFAULTS).status_code == 200
    assert c.post("/api/agents", json={"name": "a", "model_config": MODEL}, headers=auth).status_code == 422
    catalog = c.get("/api/models", headers=auth)
    assert len(catalog.json()["models"]) == 2 and "base_url" not in catalog.text
    agent = c.post("/api/agents", json={"name": "a"}, headers=auth).json()
    profile = env.runtime.profiles[agent["container_name"]][agent["profile"]]
    assert "model.context_length=" not in profile["MUM_CONFIG_SET"]
    assert "context_length" not in catalog.json()["models"][0]
    for data in (catalog.text, str(agent), str(profile), str(env.runtime.policies)):
        assert MODEL["api_token"] not in data and "llm.example.com" not in data
    with psycopg.connect(env.database_url) as conn:
        stored = conn.execute("SELECT token_ciphertext FROM platform_models").fetchone()
    assert MODEL["api_token"].encode() not in bytes(stored[0])

    async def send(request, **kwargs):
        assert str(request.url) == "https://llm.example.com/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer " + MODEL["api_token"]
        assert "cookie" not in request.headers and not kwargs["follow_redirects"]
        data = json.loads(request.content)
        assert data["model"] == MODEL["model"]
        if data.get("stream"):
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=b"data: [DONE]\n\n")
        if data["messages"]:
            return httpx.Response(400, json={"error": {"code": "context_length_exceeded", "message": MODEL["api_token"]}})
        return httpx.Response(400, json={"error": {"param": MODEL["api_token"],
                                                  "message": "unsupported reasoning_effort: private-text"}})

    monkeypatch.setattr(env.http, "send", send)
    url = "/api/relay/v1/chat/completions"
    headers = {"Authorization": "Bearer " + env.runtime.relay_tokens[agent["profile"]][0]}
    body = {"model": profile["MUM_MODEL_NAME"], "messages": [], "stream": True}
    assert c.post(url, json=body, headers=auth).status_code == 401
    assert c.post(url, json={**body, "model": "other"}, headers=headers).status_code == 403
    assert c.post(url, json=body, headers=headers).text == "data: [DONE]\n\n"
    failed = c.post(url, json={**body, "stream": False}, headers=headers)
    assert failed.status_code == 400 and failed.json()["detail"]["code"] == "model_request_rejected"
    assert "field_hint=reasoning_effort" in caplog.text
    assert MODEL["api_token"] not in failed.text and "private-text" not in failed.text
    overflow = c.post(url, json={**body, "stream": False, "messages": [{"role": "user", "content": "private-text"}]},
                      headers=headers)
    assert overflow.status_code == 400 and overflow.json()["detail"]["code"] == "context_length_exceeded"
    assert "upstream_status=400 context_overflow=True" in caplog.text
    assert MODEL["api_token"] not in overflow.text + caplog.text and "private-text" not in caplog.text

    async def denied(*args, **kwargs):
        return httpx.Response(403, json={"error": {"code": "access_denied", "id": "private-text",
                                                   "message": "IP access denied by API-Key restrictions."}})

    monkeypatch.setattr(env.http, "send", denied)
    rejected = c.post(url, json=body, headers=headers)
    assert rejected.status_code == 502 and "upstream_ip_denied=True" in caplog.text
    assert "private-text" not in caplog.text + rejected.text
    assert "API-Key restrictions" not in caplog.text + rejected.text
    c.post(f"/api/agents/{agent['id']}/pause", headers=auth)
    assert c.post(url, json=body, headers=headers).status_code == 401
    assert c.post(f"/api/agents/{agent['id']}/resume", headers=auth).status_code == 200
    assert c.post(url, json=body, headers=headers).status_code == 401


def test_relay_retries_only_rejected_effort_and_keeps_stream_and_tools(env, admin_client, monkeypatch):
    c, auth = env.client, register_and_verify(env)
    admin_login(c)
    defaults = {**DEFAULTS, "models": [{**FIRST, "supports_reasoning": True}]}
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=defaults).status_code == 200
    agent = c.post("/api/agents", json={"name": "reasoning"}, headers=auth).json()
    profile = env.runtime.profiles[agent["container_name"]][agent["profile"]]
    headers = {"Authorization": "Bearer " + env.runtime.relay_tokens[agent["profile"]][0]}
    body = {"model": profile["MUM_MODEL_NAME"], "messages": [{"role": "user", "content": "test"}],
            "stream": True, "tools": [{"type": "function"}], "reasoning_effort": "medium"}
    calls = []
    error = {"message": "unsupported reasoning_effort"}

    async def send(request, **kwargs):
        calls.append(json.loads(request.content))
        if "reasoning_effort" in calls[-1] or error.get("param") == "reasoning_effort":
            return httpx.Response(400, json={"error": error})
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=b"data: [DONE]\n\n")

    monkeypatch.setattr(env.http, "send", send)
    url = "/api/relay/v1/chat/completions"
    assert c.post(url, json=body, headers=headers).text == "data: [DONE]\n\n"
    assert len(calls) == 2 and calls[1] == {k: v for k, v in calls[0].items() if k != "reasoning_effort"}
    calls.clear()
    error.update(param="reasoning_effort")
    assert c.post(url, json=body, headers=headers).status_code == 400
    assert len(calls) == 2
    calls.clear()
    error.update(param="messages", message="private-text")
    response = c.post(url, json=body, headers=headers)
    assert response.status_code == 400 and len(calls) == 1
    assert "messages" in response.text and "private-text" not in response.text
    for rejection in ({"message": "model unavailable with reasoning_effort enabled"},
                      {"code": "context_length_exceeded", "param": "reasoning_effort"}):
        calls.clear()
        error = rejection
        assert c.post(url, json=body, headers=headers).status_code == 400
        assert len(calls) == 1


def test_relay_rotation_retries_preserves_overlap_and_checks_deployment(env, admin_client, monkeypatch):
    from agents_routes import renew_relay_tokens
    from config import HostConfig
    from security import token_digest

    c, auth = env.client, register_and_verify(env)
    admin_login(c)
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=DEFAULTS).status_code == 200
    agent = c.post("/api/agents", json={"name": "rotate"}, headers=auth).json()
    name = agent["profile"]
    profile = env.runtime.profiles[agent["container_name"]][name]
    old, expiry = env.runtime.relay_tokens[name]
    assert old not in str(profile) and 1700 < expiry - time.time() <= 1800

    async def send(request, **kwargs):
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(env.http, "send", send)

    def call(token):
        return c.post("/api/relay/v1/chat/completions",
                      headers={"Authorization": "Bearer " + token, "X-Forwarded-For": "10.79.17.6"},
                      json={"model": profile["MUM_MODEL_NAME"], "messages": []}).status_code

    def rotate():
        c.portal.call(renew_relay_tokens, c.app.state.pool, env.runtime)

    with psycopg.connect(env.database_url, autocommit=True) as conn:
        conn.execute("UPDATE agent_relay_tokens SET expires_at=now()+interval '4 minutes'")
        env.runtime.unavailable = True
        rotate()
        env.runtime.unavailable = False
        assert call(old) == 200
        rotate()
        new = env.runtime.relay_tokens[name][0]
        assert new != old and call(new) == call(old) == 200
        rotate()
        assert env.runtime.relay_tokens[name][0] == new
        conn.execute("""UPDATE agent_relay_tokens SET issued_at=now()-interval '31 minutes',
                        expires_at=now()-interval '1 minute' WHERE digest=%s""", (token_digest(old),))
        assert call(old) == 401
        conn.execute("UPDATE user_containers SET host='slave'")
        assert call(new) == 403
        slave = HostConfig("slave", "ssh://user@10.79.17.6/run/podman.sock", 3)
        c.app.state.settings = dataclasses.replace(env.settings, agent_hosts=(*env.settings.hosts(), slave))
        rotate()
        remote = env.runtime.relay_tokens[name][0]
        assert remote != new and call(remote) == 403
        async def from_slave():
            transport = httpx.ASGITransport(app=c.app, client=("10.79.17.6", 4000))
            async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as peer:
                return await peer.post("/api/relay/v1/chat/completions", headers={"Authorization": "Bearer " + remote},
                                       json={"model": profile["MUM_MODEL_NAME"], "messages": []})

        assert c.portal.call(from_slave).status_code == 200


def test_secret_box_ties_a_ciphertext_to_its_agent_and_key():
    box = SecretBox(bytes(range(32)))
    blob = box.encrypt("sk-token", "agent-a")
    assert box.decrypt(blob, "agent-a") == "sk-token"
    with pytest.raises(ValueError):
        box.decrypt(blob, "agent-b")
    with pytest.raises(ValueError):
        SecretBox(bytes(32)).decrypt(blob, "agent-a")


def _run_profile_script(tmp_path, profile="agent-0123456789ab", script=None, **env):
    """PROFILE_SCRIPT under /bin/sh with a stub ``hermes`` that records its arguments and, for
    ``profile create``, makes the profile directory with Hermes' SOUL.md. Returns (calls, exit code)."""
    from agent_runtime import PROFILE_SCRIPT

    log = tmp_path / "hermes.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "hermes"
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n'
                    'if [ "$3 $4" = "config unset" ] && [ -n "$UNSET_ERROR" ]; then echo "$UNSET_ERROR" >&2; exit 1; fi\n'
                    'if [ "$1 $2" = "profile create" ]; then mkdir -p "$HERMES_HOME/profiles/$3"; '
                    'echo hermes-default > "$HERMES_HOME/profiles/$3/SOUL.md"; fi\n'
                    'if [ "$1 $2" = "profile delete" ]; then rm -rf "$HERMES_HOME/profiles/$3"; fi\n')
    stub.chmod(0o755)
    done = subprocess.run(["sh", "-c", script or PROFILE_SCRIPT], cwd=tmp_path, capture_output=True, text=True,
                          env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "HERMES_HOME": str(tmp_path),
                               "MUM_PROFILE": profile, **env})
    lines = log.read_text().splitlines() if log.exists() else []
    log.unlink(missing_ok=True)
    return lines, done.returncode


def test_profile_script_creates_the_profile_and_writes_and_reverts_the_model(tmp_path):
    p = "agent-0123456789ab"
    tricky = "m $(touch pwned) `touch pwned`"
    calls, code = _run_profile_script(tmp_path, MUM_MODEL_NAME=tricky)
    assert code == 0 and calls == [
        f"profile create {p} --no-alias --no-credentials",
        f"-p {p} config set sessions.auto_prune false",
        f"-p {p} config set terminal.cwd {tmp_path}/profiles/{p}/exports",
        f"-p {p} config set model.default {tricky}"]
    home = tmp_path / "profiles" / p
    assert (home / "exports").is_dir()
    assert (home / ".multiusermgmt-model").exists() and not (tmp_path / "pwned").exists()

    calls, _ = _run_profile_script(tmp_path)  # model removed: exactly what was set is unset; no re-create
    assert calls == [f"-p {p} config unset model.default"]
    assert _run_profile_script(tmp_path) == ([], 0)  # a configuration the user wrote by hand is left alone


def test_profile_unset_failure_keeps_marker_for_retry(tmp_path):
    _run_profile_script(tmp_path, MUM_CONFIG_SET="timezone=UTC")
    assert _run_profile_script(tmp_path, UNSET_ERROR="write failed")[1] == 2
    calls, code = _run_profile_script(tmp_path, UNSET_ERROR="Config key not set: timezone")
    assert code == 0 and calls == ["-p agent-0123456789ab config unset timezone"]
    assert _run_profile_script(tmp_path) == ([], 0)


def test_profile_script_applies_managed_settings_and_soul_and_restores_hermes_soul(tmp_path):
    p = "agent-0123456789ab"
    home = tmp_path / "profiles" / p
    tricky = "x $(touch pwned) `touch pwned`"
    calls, code = _run_profile_script(tmp_path, MUM_CONFIG_SET="agent.max_turns=40\ndisplay.personality=concise",
                                      MUM_SOUL=f"你是小唐。\n{tricky}")
    assert code == 0 and calls[1:] == [f"-p {p} config set sessions.auto_prune false",
                                       f"-p {p} config set terminal.cwd {tmp_path}/profiles/{p}/exports",
                                       f"-p {p} config set agent.max_turns 40",
                                       f"-p {p} config set display.personality concise"]
    assert (home / "SOUL.md").read_text(encoding="utf-8") == f"你是小唐。\n{tricky}\n"
    assert not (tmp_path / "pwned").exists()

    # personality dropped: unset; max_turns kept; Hermes' own SOUL.md comes back.
    calls, _ = _run_profile_script(tmp_path, MUM_CONFIG_SET="agent.max_turns=40")
    assert calls == [f"-p {p} config unset display.personality", f"-p {p} config set agent.max_turns 40"]
    assert (home / "SOUL.md").read_text() == "hermes-default\n"
    assert _run_profile_script(tmp_path) == ([f"-p {p} config unset agent.max_turns"], 0)



def test_delete_profile_script_removes_only_that_profile(tmp_path):
    from agent_runtime import DELETE_PROFILE_SCRIPT

    _run_profile_script(tmp_path, profile="agent-aaaaaaaaaaaa")
    _run_profile_script(tmp_path, profile="agent-bbbbbbbbbbbb")
    calls, code = _run_profile_script(tmp_path, profile="agent-aaaaaaaaaaaa", script=DELETE_PROFILE_SCRIPT)
    assert code == 0 and calls == ["profile delete agent-aaaaaaaaaaaa --yes"]
    assert sorted(path.name for path in (tmp_path / "profiles").iterdir()) == ["agent-bbbbbbbbbbbb"]
    assert _run_profile_script(tmp_path, profile="agent-aaaaaaaaaaaa", script=DELETE_PROFILE_SCRIPT) == ([], 0)


def test_connectors_script_writes_private_files_and_removes_them(tmp_path):
    from agent_runtime import CONNECTORS_SCRIPT

    p = "agent-0123456789ab"
    home = tmp_path / "profiles" / p
    home.mkdir(parents=True)
    (home / "baidu_netdisk_token.json").write_text("{}")
    tricky = '{"x": "$(touch pwned) `touch pwned`"}'
    _, code = _run_profile_script(tmp_path, profile=p, script=CONNECTORS_SCRIPT, MUM_CONNECTORS=tricky,
                                  MUM_SKILL="# skill", MUM_RESET="baidu_netdisk_token.json\n../escape")
    assert code == 0 and (home / "connectors.json").read_text() == tricky + "\n"
    assert (home / "skills/tanggou/tanggou-connectors/SKILL.md").read_text() == "# skill\n"
    assert not (home / "baidu_netdisk_token.json").exists() and not (tmp_path / "pwned").exists()
    if os.name == "posix":
        assert oct((home / "connectors.json").stat().st_mode & 0o777) == "0o600"
    _, code = _run_profile_script(tmp_path, profile=p, script=CONNECTORS_SCRIPT, MUM_CONNECTORS="", MUM_SKILL="")
    assert code == 0 and not (home / "connectors.json").exists() and not (home / "skills/tanggou/tanggou-connectors").exists()


def test_connectors_are_validated_encrypted_and_reach_the_profile_without_secrets_in_the_skill(env):
    c, auth = env.client, register_and_verify(env)
    agent = c.post("/api/agents", json={"name": "a"}, headers=auth).json()
    url = f"/api/agents/{agent['id']}/connectors"
    assert [k["kind"] for k in c.get("/api/agents/connectors-schema", headers=auth).json()] == [
        "local_pc", "baidu_netdisk", "qq_mail"]

    bad = c.put(f"{url}/qq_mail", json={"config": {"email": "me@gmail.com"}, "secrets": {"auth_code": "x"}}, headers=auth)
    assert bad.status_code == 422 and bad.json()["detail"]["fields"] == ["email"]
    assert c.put(f"{url}/qq_mail", json={"config": {"email": "123@qq.com"}}, headers=auth).json()["detail"][
        "fields"] == ["auth_code"]
    saved = c.put(f"{url}/qq_mail", json={"config": {"email": "123@qq.com", "allow_send": True},
                                          "secrets": {"auth_code": "abcdabcdabcdabcd"}}, headers=auth)
    assert saved.status_code == 200 and saved.json()["applied"], saved.text
    item = next(i for i in saved.json()["items"] if i["kind"] == "qq_mail")
    assert item["secrets_set"] == ["auth_code"] and "abcd" not in saved.text
    data, skill, _ = env.runtime.connector_files[(agent["container_name"], agent["profile"])]
    assert json.loads(data)["qq_mail"]["auth_code"] == "abcdabcdabcdabcd"
    assert "abcd" not in skill and "imap.qq.com" in skill and "connectors.json" in skill
    with psycopg.connect(env.database_url) as conn:
        assert b"abcd" not in conn.execute("SELECT secrets FROM agent_connectors").fetchone()[0]

    # Saving again without the secret keeps it; another user cannot touch these connectors.
    c.put(f"{url}/qq_mail", json={"config": {"email": "123@qq.com"}}, headers=auth)
    assert json.loads(env.runtime.connector_files[(agent["container_name"], agent["profile"])][0])["qq_mail"][
        "auth_code"] == "abcdabcdabcdabcd"
    assert c.get(url, headers=register_and_verify(env, "mallory@example.com")).status_code == 404

    # A new Baidu refresh token resets the token state the agent keeps.
    c.put(f"{url}/baidu_netdisk", json={"config": {"app_key": "AbCd1234", "app_dir": "/apps/tg"},
                                        "secrets": {"secret_key": "s", "refresh_token": "r1"}}, headers=auth)
    assert env.runtime.connector_files[(agent["container_name"], agent["profile"])][2] == ["baidu_netdisk_token.json"]
    # Disabled and deleted connectors leave the profile.
    c.put(f"{url}/baidu_netdisk", json={"enabled": False, "config": {"app_key": "AbCd1234", "app_dir": "/apps/tg"}},
          headers=auth)
    assert "baidu_netdisk" not in json.loads(env.runtime.connector_files[(agent["container_name"], agent["profile"])][0])
    c.delete(f"{url}/qq_mail", headers=auth)
    c.delete(f"{url}/baidu_netdisk", headers=auth)
    assert env.runtime.connector_files[(agent["container_name"], agent["profile"])][:2] == ("", "")


def test_park_script_parks_the_profile_and_configuring_it_serves_it_again(tmp_path):
    from agent_runtime import PARK_SCRIPT

    p = "agent-0123456789ab"
    _run_profile_script(tmp_path, profile=p)
    marker = tmp_path / "profiles" / p / "gateway.parked"
    assert _run_profile_script(tmp_path, profile=p, script=PARK_SCRIPT) == ([f"-p {p} gateway stop --yes"], 0)
    assert marker.exists()
    _run_profile_script(tmp_path, profile=p)
    assert not marker.exists()
    assert _run_profile_script(tmp_path, profile="agent-ffffffffffff", script=PARK_SCRIPT) == ([], 0)  # gone: no-op


def test_agent_settings_are_whitelisted_typed_and_reach_hermes_config_set_verbatim():
    from agent_settings import SettingsError, settings_env, validate

    values, soul = validate({"agent.disabled_toolsets": ["browser", "web", "browser"], "compression.threshold": 0.6,
                             "memory.memory_enabled": False, "agent.max_turns": 30.0, "display.personality": None},
                            "  你是小唐  \r\n")
    assert values == {"agent.disabled_toolsets": ["web", "browser"], "compression.threshold": 0.6,
                      "memory.memory_enabled": False, "agent.max_turns": 30}
    assert settings_env(values, soul) == {
        "MUM_CONFIG_SET": 'agent.max_turns=30\nagent.disabled_toolsets=["web", "browser"]\n'
                          "memory.memory_enabled=false\ncompression.threshold=0.6",
        "MUM_SOUL": "你是小唐"}
    assert settings_env({}, None) == {}
    for bad in ({"terminal.backend": "docker"}, {"agent.max_turns": 0}, {"agent.max_turns": True},
                {"agent.max_turns": 10**400}, {"compression.threshold": float("nan")}, {"agent.max_turns": 2.5},
                {"approvals.mode": "yolo"}, {"agent.disabled_toolsets": ["mcp"]}, {"timezone": "Mars/Base"},
                {"timezone": "Asia/Shanghai\n"}, {"display.personality": "concise\n"},
                {"display.personality": "a=b\nterminal.backend=local"}):
        with pytest.raises(SettingsError):
            validate(bad, None)
    with pytest.raises(SettingsError):
        validate({}, "bad \x1b[31m")


def test_agent_settings_api_writes_the_profile_and_new_sessions_reach_the_console(env):
    c, auth = env.client, register_and_verify(env)
    fields = c.get("/api/agents/settings-schema", headers=auth).json()["fields"]
    assert "agent.max_turns" in [f["key"] for f in fields]
    agent = c.post("/api/agents", json={"name": "a", "settings": {"agent.max_turns": 50}, "soul": "你是小唐"},
                   headers=auth).json()
    url, name, profile = f"/api/agents/{agent['id']}/settings", agent["container_name"], agent["profile"]
    consent = ("telemetry.shared_metrics.enabled=false\ntelemetry.shared_metrics.send=false\n"
               "telemetry.shared_metrics.offer_version=2")
    assert env.runtime.profiles[name][profile] == {"MUM_CONFIG_SET": consent + "\nagent.max_turns=50", "MUM_SOUL": "你是小唐"}

    assert c.put(url, json={"settings": {"approvals.single_query_mode": "approve"}}, headers=auth).status_code == 422
    saved = c.put(url, json={"settings": {"timezone": "UTC"}, "new_session": True},
                  headers=auth).json()
    assert (saved["settings"], saved["soul"], saved["applied"], saved["console_session"]) == (
        {"timezone": "UTC"}, None, True, 1)
    assert env.runtime.profiles[name][profile] == {"MUM_CONFIG_SET": consent + "\ntimezone=UTC"}
    c.post(f"/api/agents/{agent['id']}/messages", json={"text": "hi"}, headers=auth)
    assert env.runtime.commands[-1][1] == hermes_console_command(profile, "hi", 1)
    assert "--continue=web-console-1" in env.runtime.commands[-1][1]
    assert c.post(f"/api/agents/{agent['id']}/console/new-session", headers=auth).json()["console_session"] == 2

    rejected = c.put(url, json={"settings": {"terminal.backend": "local"}}, headers=auth)
    assert rejected.status_code == 422 and rejected.json()["detail"]["fields"] == ["terminal.backend"]
    other = register_and_verify(env, "mallory@example.com")
    assert c.get(url, headers=other).status_code == 404 and c.put(url, json={}, headers=other).status_code == 404

    cleared = c.delete(url, headers=auth).json()
    assert cleared["settings"] == {} and env.runtime.profiles[name][profile] == {"MUM_CONFIG_SET": consent}
    assert c.get(url, headers=auth).json()["updated_at"] is None



def wait_until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.02)


def test_console_rejects_invalid_sizes_and_bounds_valid_dimensions():
    from terminal_sessions import InputRejected, clamp_size

    assert clamp_size(9999, 1) == (500, 5)
    with pytest.raises(InputRejected):
        clamp_size("80", 24)


def _read_until(ws, done, limit=100):
    """Terminal output (bytes) and control messages (dicts) from the console WebSocket until ``done``."""
    output, events = bytearray(), []
    for _ in range(limit):
        message = ws.receive()
        if message.get("bytes") is not None:
            output += message["bytes"]
        elif message.get("text") is not None:
            events.append(json.loads(message["text"]))
        else:
            events.append({"type": "websocket.close", "code": message.get("code")})
        if done(bytes(output), events):
            return bytes(output), events
    raise AssertionError(f"not seen: {bytes(output)!r} {events}")


def test_console_pty_requires_rootless_and_non_root_keep_id():
    settings = Settings(database_url="unused", jwt_secret="t" * 48, podman_url="unix:///run/test.sock")
    runtime = PodmanRuntime(dataclasses.replace(settings, hermes_install=SimpleNamespace()))
    attrs = {"Config": {"User": "1000:1000"}}
    security = {"rootless": False}
    client = SimpleNamespace(info=lambda: {"host": {"security": security}},
                             containers=SimpleNamespace(get=lambda name: SimpleNamespace(attrs=attrs)))
    with pytest.raises(RuntimeUnavailable, match="rootless"):
        runtime._terminal_user(client, "agent")
    security["rootless"] = True
    assert runtime._terminal_user(client, "agent") == "1000:1000"
    for user in ("", "0", "0:0", "root", "1000:0"):
        attrs["Config"]["User"] = user
        with pytest.raises(RuntimeUnavailable, match="non-root"):
            runtime._terminal_user(client, "agent")


def test_project_quota_edits_only_the_matching_mount_once():
    from quota_setup import quota_fstab

    original = "# / ext4\nUUID=abc /  ext4 defaults,errors=remount-ro 0 1 # root\n/dev/sdb /data ext4 defaults 0 2\n"
    updated = quota_fstab(original, "/")
    assert updated == original.replace("remount-ro 0", "remount-ro,prjquota 0")
    assert quota_fstab(updated, "/") == updated
    for invalid in (original * 2, original.replace(" / ", " /other "), original.replace("defaults", "noquota")):
        with pytest.raises(ValueError):
            quota_fstab(invalid, "/")


def test_project_quota_selects_only_explicit_protected_ext4_mount(monkeypatch):
    import quota_setup

    def mount(target, device, options="rw,noexec,nosuid,nodev"):
        return {"source": f"/dev/{device}", "target": target, "maj:min": device, "fsroot": "/",
                "size": 50 * quota_setup.GIB, "avail": 40 * quota_setup.GIB, "fstype": "ext4", "options": options}

    rows = [mount("/", "sda1"), mount("/alias", "sda1"), mount("/unsafe", "sdb1", "rw"),
            mount("/mnt/first", "sdc1"), mount("/mnt/second", "sdd1")]
    monkeypatch.setattr(quota_setup.subprocess, "check_output", lambda *a, **kw: json.dumps({"filesystems": rows}))
    monkeypatch.setattr("builtins.input", lambda: "2")
    assert quota_setup.select_ext4() == ("/dev/sdd1", "/mnt/second")
    rows.pop()
    monkeypatch.setattr("builtins.input", lambda: "")
    with pytest.raises(ValueError, match="取消"):
        quota_setup.select_ext4()
    rows.pop()
    with pytest.raises(ValueError, match="没有可选"):
        quota_setup.select_ext4()


def test_project_quota_recommends_only_images_that_leave_host_reserve():
    from quota_setup import GIB, recommended_size

    assert recommended_size(83 * GIB, 5) == 50
    assert recommended_size(32 * GIB, 5) == 22
    assert recommended_size(16 * GIB, 5) == 6
    assert recommended_size(16 * GIB - 1, 5) == 0


def test_project_quota_loop_mount_is_persistent_and_preserves_root():
    from quota_setup import loop_fstab

    original = "UUID=abc / ext4 defaults 0 1"
    updated = loop_fstab(original)
    assert updated.splitlines()[0] == original
    source, target, fs, options, _, _ = updated.splitlines()[1].split()
    assert (source, target, fs) == ("/var/lib/tanggou-storage/agents.ext4", "/srv/tanggou-agents", "ext4")
    assert {"loop", "noexec", "nodev", "nosuid", "prjquota", "nofail"} <= set(options.split(","))
    assert loop_fstab(updated) == updated
    for invalid in (updated + updated, updated.replace(source, "/dev/vda3"), updated.replace(target, "/other")):
        with pytest.raises(ValueError):
            loop_fstab(invalid)


def test_project_quota_loop_detects_size_without_changing_image(tmp_path, monkeypatch):
    import quota_setup

    monkeypatch.setattr(quota_setup, "GIB", 8)
    image = tmp_path / "agents.ext4"
    assert quota_setup.image_size_gib(image) == 50
    assert not image.exists()
    image.write_bytes(b"x" * 320)
    assert quota_setup.image_size_gib(image) == 40
    assert image.read_bytes() == b"x" * 320
    image.write_bytes(b"x" * 321)
    with pytest.raises(ValueError, match="整数 GiB"):
        quota_setup.image_size_gib(image)


def test_project_quota_loop_refuses_existing_image_or_low_space(tmp_path, monkeypatch):
    from quota_setup import GIB, prepare_image

    image = tmp_path / "existing.ext4"
    image.write_bytes(b"existing data")
    with pytest.raises(ValueError, match="拒绝调整大小"):
        prepare_image(image, 50 * GIB)
    assert image.read_bytes() == b"existing data"
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=60 * GIB - 1))
    with pytest.raises(ValueError, match="空间不足"):
        prepare_image(tmp_path / "new.ext4", 50 * GIB)
    assert list(tmp_path.iterdir()) == [image]


def test_project_quota_failure_blocks_container_creation(monkeypatch):
    import isolation_client

    settings = Settings(database_url="unused", jwt_secret="t" * 48, podman_url="unix:///run/test.sock",
                        agent_data_root="/srv/data", agent_project_quota_gib=5)
    runtime = PodmanRuntime(settings, client_factory=lambda host: pytest.fail("Podman reached without quota"))
    spec = ContainerSpec(CONTAINER_UUID, OWNER_UUID, "hermes-x", settings.container_image(),
                         data_dir=f"/srv/data/users/{OWNER_UUID}/containers/{CONTAINER_UUID}/hermes-home")

    def unavailable(path, action, root, gib, *, user):
        assert (path, action, root, user, gib) == (isolation_client.SOCKET, "provision", "/srv/data", OWNER_UUID, 5)
        raise ValueError("quota unavailable")

    monkeypatch.setattr(isolation_client, "request", unavailable)
    with pytest.raises(RuntimeUnavailable, match="quota unavailable"):
        runtime.ensure_container(spec)


def test_project_quota_remote_isolation_uses_node_policy_and_checks_identity(tmp_path, monkeypatch):
    import io
    from contextlib import nullcontext
    import agent_runtime
    import isolation_client
    from config import HostConfig

    host = HostConfig("node", "ssh://user@node/run/podman.sock", data_root="/srv/node")
    runtime = PodmanRuntime(Settings(database_url="unused", jwt_secret="t" * 48, podman_url=host.podman_url,
                                     agent_hosts=(host,),
                                     agent_project_quota_gib=2))
    monkeypatch.setattr(agent_runtime, "_tunnel_dir", lambda: tmp_path)
    monkeypatch.setattr(agent_runtime.SshTunnel, "ensure", lambda tunnel: tunnel.local_socket)
    replies = iter([b'{"ok":true,"identity":"42:123"}\n', b'{"ok":true,"identity":"43:123"}\n',
                    b'{"ok":false,"error":"denied"}\n', b'{"ok":true}'])

    class Socket:
        def connect(self, path):
            assert path == str(tmp_path / "node.isolation.sock")

        def sendall(self, data):
            assert data.endswith(b"\n")
            assert json.loads(data) == dict(action="verify", root="/srv/node", gib=2, pid=42,
                                            user=OWNER_UUID, container=CONTAINER_UUID)

        def makefile(self, mode):
            return io.BytesIO(next(replies))

        def settimeout(self, seconds):
            assert seconds > 0

    transport = SimpleNamespace(AF_UNIX=object(), SOCK_STREAM=object(), socket=lambda *args: nullcontext(Socket()))
    monkeypatch.setattr(isolation_client, "socket", transport)
    target = dict(pid=42, user=OWNER_UUID, container=CONTAINER_UUID)
    assert runtime._isolation("node", "verify", **target) == "42:123"
    for error in ("does not identify", "denied", "Incomplete"):
        with pytest.raises(agent_runtime.IsolationUnavailable, match=error):
            runtime._isolation("node", "verify", **target)


def test_project_quota_invalid_candidate_leaves_fstab_untouched(tmp_path):
    from quota_setup import install

    path = tmp_path / "fstab"
    path.write_text("UUID=abc / ext4 defaults 0 1\n")
    with pytest.raises(subprocess.CalledProcessError):
        install(path, "invalid", 0o600, [sys.executable, "-c", "raise SystemExit(1)"], backup=True)
    assert path.read_text() == "UUID=abc / ext4 defaults 0 1\n"
    assert list(tmp_path.iterdir()) == [path]


def test_console_requires_isolation_and_transfers_exclusive_input(env, admin_client, monkeypatch):
    from agent_runtime import IsolationUnavailable

    c, auth = env.client, register_and_verify(env)
    uid = c.get("/api/account", headers=auth).json()["user_id"]
    admin_login(c)
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=DEFAULTS).status_code == 200
    agent = c.post("/api/agents", json={"name": "native"}, headers=auth).json()
    base = f"/api/agents/{agent['id']}/console"

    def connect():
        ticket = c.post(base + "/ticket", headers=auth).json()["ticket"]
        return c.websocket_connect(base + "/terminal?ticket=" + ticket, headers={"origin": "https://testserver"})

    def event(ws, **fields):
        ws.send_json(fields)
        return _read_until(ws, lambda out, ev: ev)[1][0]

    def check(host, name, owner, *, verify_only=False):
        assert name == agent["container_name"] and str(owner) == uid
        if not ready:
            raise IsolationUnavailable("missing quota")
        return "verified"

    ready = False
    monkeypatch.setattr(env.runtime, "check_native_console", check)
    with connect() as denied:
        assert denied.receive()["code"] == 4403
    assert not env.runtime.terminals
    ready = True
    with connect() as first:
        _read_until(first, lambda out, ev: {"type": "readonly", "active": False} in ev)
        ready = False
        with connect() as denied:
            assert denied.receive()["code"] == 4403
        ready = True
        with connect() as second:
            _read_until(second, lambda out, ev: {"type": "readonly", "active": True} in ev)
            assert event(second, type="input", data="blocked")["type"] == "rejected"
            raw = "你好\x1b[D\r"
            first.send_json({"type": "input", "data": raw})
            wait_until(lambda: env.runtime.terminals[0].received == raw.encode())
            first.close()
            _read_until(second, lambda out, ev: {"type": "readonly", "active": False} in ev)
            second.send_json({"type": "input", "data": "/help\r"})
            wait_until(lambda: env.runtime.terminals[0].received == (raw + "/help\r").encode())
            assert len(env.runtime.terminals) == 1
    stale = connect()
    assert c.post("/api/auth/logout", headers=FETCH).status_code == 204
    with stale as ws:
        assert ws.receive()["type"] == "websocket.close"


def test_console_terminal_outlives_its_viewers_and_replays_its_output(env, admin_client):
    from agent_runtime import terminal_command
    from starlette.websockets import WebSocketDisconnect

    c, auth = env.client, register_and_verify(env)
    admin_login(c)
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=DEFAULTS).status_code == 200
    agent = c.post("/api/agents", json={"name": "a"}, headers=auth).json()
    base = f"/api/agents/{agent['id']}/console"
    container, profile = agent["container_name"], agent["profile"]
    managed = dict(env.runtime.profiles[container][profile])
    # A change made from inside the container (Hermes' terminal tool running `hermes config set`) is undone
    # before the console starts Hermes.
    env.runtime.profiles[container][profile] = {"MUM_MODEL_NAME": "changed-inside"}

    def connect(cols=120, rows=40, headers=None, theme="dark"):
        ticket = c.post(f"{base}/ticket", headers=auth).json()["ticket"]
        return c.websocket_connect(f"{base}/terminal?ticket={ticket}&cols={cols}&rows={rows}&theme={theme}",
                                   headers=headers or {"origin": "https://testserver"})

    def send(ws, **message):
        ws.send_text(json.dumps(message))

    with connect(theme="light") as ws:
        output, events = _read_until(ws, lambda out, ev: "❯ ".encode() in out)
        assert env.runtime.terminals[0].light
        assert output == env.runtime.terminals[0].banner
        assert events[0] == {"type": "attached", "restarted": True, "cols": 120, "rows": 40}
        assert env.runtime.profiles[container][profile] == managed
        assert {"type": "readonly", "active": False} in events
        send(ws, type="input", data="你好")
        _read_until(ws, lambda out, ev: b"got b'\\xe4" in out)
        send(ws, type="input", data="")
        _, events = _read_until(ws, lambda out, ev: ev)
        assert events[0]["type"] == "rejected"
        send(ws, type="input", data="\x1b[A")
        _read_until(ws, lambda out, ev: b"got b'\\x1b[A'" in out)
        send(ws, type="resize", cols=90, rows=30)
        wait_until(lambda: env.runtime.resizes[-1] == ("exec-1", 90, 30))
    program = env.runtime.terminals[0]
    assert program.argv == terminal_command(agent["profile"], 0) and program.is_alive()  # the page left, it did not

    # A second window (or a reload) attaches to the same program and sees what happened before.
    with connect() as ws:
        output, events = _read_until(ws, lambda out, ev: b"got b'\\x1b[A'" in out)
        assert events[0]["restarted"] is False and output.startswith(program.banner)
    assert len(env.runtime.terminals) == 1

    # Only from this site, with a fresh ticket of the agent's owner.
    def close_code(ws_cm):
        with ws_cm as ws, pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_bytes()
        return closed.value.code

    assert close_code(connect(headers={"origin": "https://evil.example"})) == 4403
    assert close_code(c.websocket_connect(f"{base}/terminal?ticket=nope")) == 4401
    assert c.post(f"{base}/ticket", headers=register_and_verify(env, "mallory@example.com")).status_code == 404

    with connect() as ws:
        _read_until(ws, lambda out, ev: ev)
        # "开始新话题": the program starts again on the next session title, with a clear screen.
        assert c.post(f"{base}/new-session", headers=auth).status_code == 200
        _, events = _read_until(ws, lambda out, ev: {"type": "reset"} in ev)
        wait_until(lambda: len(env.runtime.terminals) == 2)
        assert env.runtime.terminals[1].argv == terminal_command(agent["profile"], 1)
        assert not env.runtime.terminals[1].light
        send(ws, type="theme", theme="light")
        # A program that ends (a crash) is started again by the next input.
        send(ws, type="input", data="exit")
        _read_until(ws, lambda out, ev: {"type": "exited"} in ev)
        send(ws, type="input", data="\r")
        _, events = _read_until(ws, lambda out, ev: {"type": "readonly", "active": False} in ev)
        assert any(e.get("restarted") for e in events)
        wait_until(lambda: len(env.runtime.terminals) == 3)
        assert env.runtime.terminals[2].light
        # Pausing the agent ends the program and tells the window why.
        assert c.post(f"/api/agents/{agent['id']}/pause", headers=auth).status_code == 200
        _, events = _read_until(ws, lambda out, ev: ev and ev[-1]["type"] == "websocket.close")
        assert events[-2] == {"type": "closed", "reason": "智能体已暂停"} and events[-1]["code"] == 4409
    wait_until(lambda: not env.runtime.terminals[2].is_alive())


ADMIN = "https://testserver/ManagementConsole/api/"
ADMIN_HEADERS = {"Origin": "https://testserver", "X-Management": "1"}
FIRST = {**MODEL, "id": "ab18405d-0c87-41dd-be29-ff9027000031", "name": "Test", "version": "1"}
SECOND = {**FIRST, "id": "a018405d-0c87-41dd-be29-ff9027000032", "version": "2", "model": "other"}
DEFAULTS = {"models": [FIRST, SECOND], "default_model_id": FIRST["id"], "timezone": "Asia/Shanghai",
            "approvals": "manual", "config_version": 0}


@pytest.fixture
def admin_client(env, monkeypatch):
    from starlette.routing import Mount
    import management

    c = env.client
    assert c.get("/api/defaults").status_code == 404
    # Mount only in the test transport to emulate the HTTPS prefix on the same event loop.
    console = create_management_app(env.settings, runtime=env.runtime)
    c.app.router.routes.insert(0, Mount("/ManagementConsole", app=console))
    with monkeypatch.context() as setup:
        setup.setenv("DATABASE_URL", env.database_url)
        setup.setattr(management.sys, "stdin", SimpleNamespace(isatty=lambda: True))
        setup.setattr(management, "masked_input", lambda prompt: "test-password")
        setup.setattr(management.sys, "argv", ["management", "--check"])
        with pytest.raises(SystemExit) as pending:
            management.bootstrap()
        assert pending.value.code == 3
        setup.setattr(management.sys, "argv", ["management"])
        management.bootstrap()
        setup.setattr(management, "masked_input", lambda prompt: pytest.fail("unexpected password reset"))
        management.bootstrap()
    with c.portal.wrap_async_context_manager(console.router.lifespan_context(console)):
        yield c


def test_management_nodes_stage_and_apply(admin_client, monkeypatch, tmp_path):
    import nodes
    c = admin_client
    url = ADMIN + "nodes"
    assert c.get(url).status_code == 401
    admin_login(c)
    monkeypatch.setenv("AGENT_HOSTS_FILE", str(tmp_path / "hosts.json"))
    from hosts import write_hosts_file
    path = tmp_path / "hosts.json"
    local = {"name": "local", "podman_url": "unix:///run/test/podman.sock"}
    write_hosts_file(path, {"hosts": [local]})
    monkeypatch.setattr(nodes, "master_identity", lambda: ("master-box", "192.0.2.1"))
    catalog = c.get(url).json()
    assert not catalog["pending"] and catalog["saved"] == catalog["active"]
    assert catalog["saved"][0]["display_name"] == "master-box"
    assert catalog["saved"][0]["address"] == "192.0.2.1"
    calls = []
    monkeypatch.setattr(nodes, "schedule_restart", lambda: calls.append("restart"))
    def stage(args, data):
        calls.append(args)
        write_hosts_file(path, {"hosts": [{**local, **json.loads(data)}]})
    monkeypatch.setattr(nodes, "run_init", stage)
    opts = dict(max_agents=5, draining=True)
    for key in ("display_name", "public_ip", "address"):
        assert c.put(url + "/local", json={**opts, key: "192.0.2.2"}, headers=ADMIN_HEADERS).status_code == 422
    assert c.put(url + "/local", json=opts).status_code == 403
    result = c.put(url + "/local", json=opts, headers=ADMIN_HEADERS).json()
    assert result["pending"] and not result["active"][0]["draining"] and result["saved"][0]["draining"]
    assert json.loads(path.read_text())["hosts"] == [{**local, **opts}]
    assert c.delete(url + "/local", headers=ADMIN_HEADERS).status_code == 409
    assert calls == [["--configure-node", "local"]]
    assert c.post(url + "/apply", headers=ADMIN_HEADERS).status_code == 200
    assert calls[-1] == "restart"


def test_management_nodes_only_edit_scheduling_for_registered_slaves(admin_client, monkeypatch, tmp_path):
    import nodes
    from hosts import write_hosts_file

    c = admin_client
    admin_login(c)
    url = ADMIN + "nodes"
    path = tmp_path / "hosts.json"
    monkeypatch.setenv("AGENT_HOSTS_FILE", str(path))
    hosts = [{"name": "local", "podman_url": "unix:///run/test/podman.sock", "max_agents": 4}]
    for i in (2, 3):
        hosts.append({"name": f"node-{i}", "max_agents": i,
                      "podman_url": f"ssh://svc@192.0.2.{i}:2222/run/user/1000/podman/podman.sock"})
    write_hosts_file(path, {"hosts": hosts})
    calls = []
    monkeypatch.setattr(nodes, "run_init", lambda args, data: calls.append((args, json.loads(data))))
    saved = c.get(url).json()["saved"]
    assert [(h["display_name"], h["address"]) for h in saved[1:]] == [
        ("node-2", "192.0.2.2"), ("node-3", "192.0.2.3")]
    assert c.post(url, json={}, headers=ADMIN_HEADERS).status_code == 405
    assert c.delete(url + "/node-2", headers=ADMIN_HEADERS).status_code == 409
    opts = dict(max_agents=6, draining=True)
    for field in ("name", "address", "podman_url", "identity", "data_root"):
        assert c.put(url + "/node-2", json={**opts, field: "other"}, headers=ADMIN_HEADERS).status_code == 422
    assert c.put(url + "/unknown", json=opts, headers=ADMIN_HEADERS).status_code == 404
    assert c.put(url + "/node-2", json=opts, headers=ADMIN_HEADERS).status_code == 200
    assert calls == [(["--configure-node", "node-2"], opts)]


def test_inventory_uses_podman_name_and_preserves_detail_id(env, admin_client, monkeypatch):
    from datetime import UTC, datetime

    import nodes
    admin_login(admin_client)
    monkeypatch.setattr(nodes, "master_identity", lambda: ("master", "192.0.2.1"))
    monkeypatch.setattr(env.runtime, "node_stats", lambda host: {}, raising=False)
    item = SimpleNamespace(id="a" * 64, name="tanggou-user-1", state="running", owner_id=OWNER_UUID,
                           record=CONTAINER_UUID, created="2026-01-02T03:04:05Z")
    monkeypatch.setattr(env.runtime, "list_managed_containers", lambda host: [item])
    monkeypatch.setattr(env.runtime, "list_environment_data", lambda host: [], raising=False)
    response = admin_client.get(ADMIN + "nodes/local")
    assert response.json()["items"] == [{"name": "tanggou-user-1", "id": item.id, "state": "running",
                                         "owner": OWNER_UUID, "record": CONTAINER_UUID, "created": item.created}]
    register_and_verify(env)
    with psycopg.connect(env.database_url, autocommit=True) as conn:
        record, owner = conn.execute("""INSERT INTO user_containers(user_id,host,container_name,data_dir,image,container_id)
            SELECT id,'local',%s,'/data','image',%s FROM users RETURNING id,user_id""", (item.name, item.id)).fetchone()
        conn.execute("""INSERT INTO agents(user_id,name,status,profile,created_at)
                        VALUES (%s,'Writer','paused','agent-writer','2026-01-02 03:04:05+00')""", (owner,))
    monkeypatch.setattr(env.runtime, "environment_details", lambda host, identifier: {
        "record": str(record), "owner": str(owner), "name": item.name, "mounts": []}, raising=False)
    details = admin_client.get(ADMIN + "nodes/local/" + item.id).json()
    [agent] = details["agents"]
    assert agent["owner_name"] == "alice"
    assert datetime.fromisoformat(agent["created_at"]) == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_inventory_shows_disk_only_data_and_rechecks_before_removing(env, admin_client, monkeypatch):
    from agent_runtime import EnvironmentData, container_data_dir

    admin_login(admin_client)
    register_and_verify(env)
    with psycopg.connect(env.database_url, autocommit=True) as conn:
        owner = str(conn.execute("SELECT id FROM users").fetchone()[0])
        directory = container_data_dir(env.settings.data_root("local"), owner, CONTAINER_UUID)
        spec = ContainerSpec(CONTAINER_UUID, owner, f"hermes-{owner[:8]}-{CONTAINER_UUID[:8]}", "image",
                             data_dir=directory)
        data = EnvironmentData(spec, "2026-01-02T03:04:05Z", "d" * 64)
        live = []
        deleted = []
        monkeypatch.setattr(env.runtime, "node_stats", lambda host: {}, raising=False)
        monkeypatch.setattr(env.runtime, "list_managed_containers", lambda host: live)
        monkeypatch.setattr(env.runtime, "list_environment_data", lambda host: [data], raising=False)
        monkeypatch.setattr(env.runtime, "remove_environment_data", deleted.append, raising=False)
        path = ADMIN + "nodes/local"
        [entry] = admin_client.get(path).json()["items"]
        assert entry["state"] == "residual" and entry["record"] == CONTAINER_UUID
        detail = path + "/" + entry["id"]
        assert admin_client.get(detail).json()["can_delete"]
        live.append(SimpleNamespace(id="a" * 64, record=CONTAINER_UUID, name=spec.container_name,
                                    state="exited", owner_id=owner, created=data.created))
        assert [i["id"] for i in admin_client.get(path).json()["items"]] == ["a" * 64]
        assert admin_client.delete(detail, headers=ADMIN_HEADERS).status_code == 409
        live.clear()
        conn.execute("""INSERT INTO user_containers(id,user_id,container_name,data_dir,image)
                        VALUES (%s,%s,%s,%s,'image')""", (CONTAINER_UUID, owner, spec.container_name, directory))
        assert not admin_client.get(detail).json()["can_delete"]
        assert admin_client.delete(detail, headers=ADMIN_HEADERS).status_code == 409
        conn.execute("DELETE FROM user_containers WHERE id=%s", (CONTAINER_UUID,))
        assert not deleted
        assert admin_client.delete(detail, headers=ADMIN_HEADERS).status_code == 200
        assert deleted == [data] and not env.runtime.removed


@pytest.mark.parametrize("registered", [True, False])
def test_inventory_delete_rechecks_owner_and_only_removes_empty_environment(env, admin_client, monkeypatch, registered):
    from agent_runtime import AGENT_DATA_DIR, container_data_dir

    register_and_verify(env)
    identifier = "b" * 64
    path = ADMIN + "nodes/local/" + identifier
    assert admin_client.delete(path, headers=ADMIN_HEADERS).status_code == 401
    admin_login(admin_client)
    with psycopg.connect(env.database_url, autocommit=True) as conn:
        owner = str(conn.execute("SELECT id FROM users").fetchone()[0])
        name = f"hermes-{owner[:8]}-{CONTAINER_UUID[:8]}"
        directory = container_data_dir(env.settings.data_root("local"), owner, CONTAINER_UUID)
        mount = {"Type": "bind", "Destination": AGENT_DATA_DIR, "Source": directory}
        info = {"owner": owner, "record": CONTAINER_UUID, "name": name, "mounts": [mount]}
        monkeypatch.setattr(env.runtime, "environment_details", lambda host, key: info, raising=False)
        if registered:
            conn.execute("""INSERT INTO user_containers(id,user_id,host,container_name,data_dir,image,container_id)
                            VALUES (%s,%s,'local',%s,%s,'image',%s)""",
                         (CONTAINER_UUID, owner, name, directory, identifier))
        assert admin_client.get(path).json()["can_delete"]
        conn.execute("INSERT INTO agents(user_id,name,status,profile) VALUES (%s,'Writer','paused','agent-writer')",
                     (owner,))
        assert admin_client.delete(path, headers=ADMIN_HEADERS).status_code == 409
        conn.execute("DELETE FROM agents WHERE user_id=%s", (owner,))
        mount["Source"] = "/other"
        assert admin_client.delete(path, headers=ADMIN_HEADERS).status_code == 409
        mount["Source"] = directory
        assert not env.runtime.removed
        env.runtime.unavailable = True
        assert admin_client.delete(path, headers=ADMIN_HEADERS).status_code == 503
        assert conn.execute("SELECT count(*) FROM user_containers").fetchone()[0] == int(registered)
        env.runtime.unavailable = False
        assert admin_client.delete(path, headers=ADMIN_HEADERS).json() == {"deleted": identifier}
        assert env.runtime.removed[0].data_dir == directory
        assert conn.execute("SELECT count(*) FROM user_containers").fetchone()[0] == 0
        assert conn.execute("SELECT id FROM users WHERE id=%s", (owner,)).fetchone()


def test_remove_slave_requires_empty_records_and_runtime(env, monkeypatch, tmp_path):
    import hosts
    from config import HostConfig
    path = tmp_path / "hosts.json"
    monkeypatch.setenv("AGENT_HOSTS_FILE", str(path))
    slave = HostConfig("slave", "ssh://user@192.0.2.6:2222/run/podman.sock", 2, draining=True)
    settings = dataclasses.replace(env.settings, agent_hosts=(
        dataclasses.replace(env.settings.hosts()[0], max_agents=2), slave))
    hosts.write_hosts_file(path, {"hosts": list(map(hosts.host_entry, settings.hosts()))})
    monkeypatch.setattr(hosts, "PodmanRuntime", lambda settings: env.runtime)
    with pytest.raises(ConfigError, match="节点不存在"):
        hosts.change_host(settings, "192.0.2.7", None)
    register_and_verify(env)
    with psycopg.connect(env.database_url, autocommit=True) as conn:
        conn.execute("""INSERT INTO user_containers(user_id,host,container_name,data_dir,image)
                        SELECT id,'slave','pending','/data','image' FROM users""")
        with pytest.raises(ConfigError, match="关联用户"):
            hosts.change_host(settings, "192.0.2.6", None)
        conn.execute("DELETE FROM user_containers WHERE host='slave'")
    monkeypatch.setattr(env.runtime, "list_managed_containers", lambda host: [object()])
    with pytest.raises(ConfigError, match="托管"):
        hosts.change_host(settings, "192.0.2.6", None)
    assert hosts.load_hosts_file(path) == settings.hosts()
    monkeypatch.setattr(env.runtime, "list_managed_containers", lambda host: [])
    hosts.change_host(settings, "192.0.2.6", None)
    assert hosts.load_hosts_file(path) == settings.hosts()[:1]


def test_node_details_exclude_environment_and_reject_unmanaged(env):
    from agent_runtime import LABEL_MANAGED
    item = SimpleNamespace(id="a" * 64, name="test", labels={LABEL_MANAGED: "true"},
                           attrs={"Config": {"Env": ["private"]}, "Mounts": [
                               {"Source": "/data", "Destination": "/opt/data", "RW": False, "Other": "private"}]})
    client = SimpleNamespace(containers=SimpleNamespace(get=lambda key: item), close=lambda: None)
    runtime = PodmanRuntime(env.settings, lambda host: client)
    info = runtime.environment_details("local", item.id)
    assert info["mounts"][0]["RW"] is False and "private" not in json.dumps(info)
    item.labels.clear()
    with pytest.raises(RuntimeUnavailable):
        runtime.environment_details("local", item.id)


def test_management_shutdown_leaves_user_service_running(env):
    c = env.client
    console = create_management_app(env.settings, runtime=env.runtime)
    with c.portal.wrap_async_context_manager(console.router.lifespan_context(console)):
        assert console.state.pool is not c.app.state.pool
        assert not hasattr(console.state, "terminals")
    assert console.state.pool.closed
    assert c.get("/api/health").json() == {"status": "ok"}
    register_and_verify(env)


def admin_login(c):
    result = c.post(ADMIN + "login", headers=ADMIN_HEADERS, json={"username": "Admin", "password": "test-password"})
    assert result.status_code == 200
    assert "HttpOnly" in result.headers["set-cookie"] and "Secure" in result.headers["set-cookie"]


def test_catalog_parses_native_tables_and_rejects_partial_output():
    from agent_runtime import parse_catalog
    output = """TANGGOU_TOOLS={"browser-use":["browser_exec"],"file":["write_file","patch","patch"]}
│ codex  │ coding │ builtin │ builtin │ enabled │
0 hub-installed, 1 builtin, 0 local — 1 enabled, 0 disabled"""
    assert parse_catalog(output) == ({"browser": ["browser_exec"], "file": ["patch", "write_file"]}, {"codex": "coding"})
    with pytest.raises(RuntimeUnavailable):
        parse_catalog(output.replace("TANGGOU_TOOLS=", "TANGGOU_TOOLS={"))
    with pytest.raises(RuntimeUnavailable):
        parse_catalog(output.replace("1 enabled", "2 enabled"))


def test_global_catalog_protects_essential_skills_and_rejects_unknown_items(admin_client):
    c = admin_client
    assert c.get(ADMIN + "catalog").status_code == 401
    admin_login(c)
    data = c.get(ADMIN + "catalog").json()
    assert data["skills"]["codex"] == "coding" and data["toolsets"]["web"] == ["web_search"]
    for change in ({"disabled_skills": ["hermes-agent"]}, {"disabled_skills": ["not-installed"]},
                   {"disabled_toolsets": ["unknown"]}):
        assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json={**DEFAULTS, **change}).status_code == 422


def test_admin_timezone_choices_round_trip(admin_client):
    c = admin_client
    admin_login(c)
    data = c.get(ADMIN + "defaults").json()
    assert {data["defaults"]["timezone"], "UTC", "America/New_York"} <= set(data["timezones"])
    assert "localtime" not in data["timezones"]
    config = {**DEFAULTS, "timezone": "America/New_York"}
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=config).status_code == 200
    assert c.get(ADMIN + "defaults").json()["defaults"]["timezone"] == config["timezone"]


def test_new_agents_start_with_the_platform_defaults_and_their_own_choices_win(env, admin_client):
    c = admin_client
    auth = register_and_verify(env)
    assert c.get(ADMIN + "defaults", headers=auth).status_code == 401
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=DEFAULTS).status_code == 401
    admin_login(c)
    assert c.put(ADMIN + "defaults", json=DEFAULTS).status_code == 403
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=DEFAULTS).status_code == 200
    assert MODEL["api_token"] not in c.get(ADMIN + "defaults").text

    agent = c.post("/api/agents", json={"name": "a", "settings": {"timezone": "Europe/Berlin"}}, headers=auth).json()
    assert agent["model_name"] == "Test 1" and agent["selected_model_id"] is None
    url = f"/api/agents/{agent['id']}/model"
    assert c.put(url, json=MODEL, headers=auth).status_code == 422
    assert c.put(url, json={"selected_model_id": FIRST["id"]}, headers=auth).json()["applied"]
    second = c.post("/api/agents", json={"name": "b"}, headers=auth).json()
    updated = {**DEFAULTS, "config_version": 1, "default_model_id": SECOND["id"], "max_turns": 25,
               "disabled_toolsets": ["web", "stt"], "disabled_skills": ["codex"],
               "approvals": "smart", "memory_mb": 3072}
    result = c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=updated)
    assert result.json() == {"applied": 2, "failed": 0, "failed_hosts": []}
    profiles = env.runtime.profiles[agent["container_name"]]
    assert profiles[second["profile"]]["MUM_MODEL_NAME"] != profiles[agent["profile"]]["MUM_MODEL_NAME"]
    config = profiles[agent["profile"]]["MUM_CONFIG_SET"]
    assert "timezone=Europe/Berlin" in config and "agent.max_turns=25" in config and "web" in config
    assert 'skills.disabled=["codex"]' in config and '"stt"' in config
    assert c.get(ADMIN + "defaults").json()["defaults"]["disabled_skills"] == ["codex"]
    assert json.loads(env.runtime.policies["local"][0])["approvals"]["mode"] == "smart"
    assert c.put(url, json={"selected_model_id": None}, headers=auth).json()["applied"]
    assert profiles[second["profile"]]["MUM_MODEL_NAME"] == profiles[agent["profile"]]["MUM_MODEL_NAME"]
    assert c.put(url.replace("/model", "/settings"), headers=auth,
                 json={"settings": {"agent.max_turns": 26}}).status_code == 422
    assert c.post(ADMIN + "runtime/apply?config_version=1", headers=ADMIN_HEADERS).status_code == 409
    assert c.post(ADMIN + "runtime/apply?config_version=2", headers=ADMIN_HEADERS).json() == {"applied": 1, "failed": 0}
    assert env.runtime.resources.memory_mb == 3072
    cleared = {**updated, "config_version": 2, "disabled_skills": []}
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=cleared).status_code == 200
    assert "skills.disabled=" not in profiles[agent["profile"]]["MUM_CONFIG_SET"]


def test_global_policy_reaches_empty_hosts_and_retries_without_a_new_version(env, admin_client):
    from config import HostConfig

    c = admin_client
    admin_login(c)
    state = c.app.router.routes[0].app.state
    state.settings = dataclasses.replace(env.settings, agent_hosts=(
        *env.settings.hosts(), HostConfig("slave", "ssh://user@node/run/podman.sock")))
    env.runtime.down.add("slave")
    response = c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=DEFAULTS)
    assert response.json() == {"applied": 0, "failed": 0, "failed_hosts": ["slave"]}
    assert set(env.runtime.policies) == {"local"}
    env.runtime.down.clear()
    assert c.post(ADMIN + "sync/retry", headers=ADMIN_HEADERS).json()["failed_hosts"] == []
    assert env.runtime.policies["slave"] == env.runtime.policies["local"]
    assert "TANGGOU_POLICY_VERSION=1" in env.runtime.policies["slave"][1]


def test_config_sync_versions_retry_and_resume(env, admin_client):
    c = admin_client
    auth = register_and_verify(env)
    url = ADMIN + "sync"
    assert c.get(url, headers=auth).status_code == 401
    assert c.post(url + "/retry", headers=ADMIN_HEADERS).status_code == 401
    admin_login(c)
    assert c.get(url).json() == {"version": 0, "counts": {"pending": 0, "failed": 0, "applied": 0}, "items": []}
    c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=DEFAULTS)
    first, second = [c.post("/api/agents", json={"name": n}, headers=auth).json() for n in ("a", "b")]
    assert all(item["applied_config_version"] == 1 for item in c.get(url).json()["items"])
    base = f"/api/agents/{second['id']}"
    assert c.post(base + "/pause", headers=auth).status_code == 200
    env.runtime.profile_error = "private diagnostic sk-should-not-leak"
    updated = {**DEFAULTS, "timezone": "UTC", "config_version": 1}
    assert c.put(ADMIN + "defaults", json=updated, headers=ADMIN_HEADERS).json() == {
        "applied": 0, "failed": 1, "failed_hosts": []}
    result = c.get(url)
    assert "sk-should-not-leak" not in result.text
    report = result.json()
    assert report["version"] == 2 and report["counts"] == {"applied": 0, "failed": 1, "pending": 1}
    failed, pending = report["items"]
    assert failed["id"] == first["id"] and failed["applied_config_version"] == 1
    assert failed["config_sync_error"] and failed["config_sync_at"]
    assert pending["id"] == second["id"] and pending["applied_config_version"] == 1
    env.runtime.profile_error = None
    assert c.post(url + "/retry", headers=ADMIN_HEADERS).json() == {"applied": 1, "failed": 0, "failed_hosts": []}
    assert c.post(url + "/retry", headers=ADMIN_HEADERS).json() == {"applied": 0, "failed": 0, "failed_hosts": []}
    assert c.post(base + "/resume", headers=auth).status_code == 200
    report = c.get(url).json()
    assert report["version"] == 2 and report["counts"] == {"applied": 2, "failed": 0, "pending": 0}
    for item in report["items"]:
        assert item["applied_config_version"] == 2 and item["config_sync_error"] is None
        assert "timezone=UTC" in env.runtime.profiles[first["container_name"]][item["profile"]]["MUM_CONFIG_SET"]


@pytest.mark.parametrize("model", ["", "other"])
def test_prompt_model_without_context_window(monkeypatch, model):
    import policy_setup

    answers = iter(["", "", model, MODEL["base_url"], "", "", "y", "n", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.setattr(policy_setup, "masked_input", lambda prompt: MODEL["api_token"])
    entry = policy_setup.prompt_model()
    assert entry["model"] == (model or "qwen4-max") and "context_length" not in entry
    assert entry["supports_vision"] and not entry["supports_tools"] and entry["supports_reasoning"]


def test_installer_catalog_edits_preserve_identity_credentials_and_runtime_policy(env, monkeypatch, capsys):
    import policy_setup
    from policy import Policy, publish

    box = env.client.app.state.secret_box
    publish(env.database_url, box, Policy.model_validate({**DEFAULTS, "max_turns": 77}))
    monkeypatch.setattr(policy_setup, "load_settings", lambda: env.settings)
    monkeypatch.setattr(policy_setup, "PodmanRuntime", lambda settings: env.runtime)
    monkeypatch.setattr(policy_setup.sys, "stdin", SimpleNamespace(isatty=lambda: True))

    def run(answers, keys):
        inputs, secrets = iter(answers), iter(keys)
        monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))
        monkeypatch.setattr(policy_setup, "masked_input", lambda prompt: next(secrets))
        policy_setup.setup(False)
        with psycopg.connect(env.database_url) as conn:
            version, default, policy = conn.execute(
                "SELECT config_version, default_model_id, policy FROM platform_defaults").fetchone()
            models = conn.execute("SELECT id, model, token_ciphertext FROM platform_models ORDER BY position").fetchall()
        assert policy["max_turns"] == 77
        assert f"TANGGOU_POLICY_VERSION={version}" in env.runtime.policies["local"][1]
        return version, str(default), models

    version, default, before = run(["4", ""], [])
    assert version == 1 and default == FIRST["id"]
    version, _, edited = run(["2", "1", "", "", "renamed", ""] + [""] * 5, [""])
    assert version == 2 and edited[0] == (before[0][0], "renamed", before[0][2])
    version, _, added = run(["1", "Extra", "v3", "third", MODEL["base_url"]] + [""] * 5, ["new-key"])
    assert version == 3 and added[:2] == edited and len(added) == 3
    version, default, final = run(["3", "3"], [])
    assert version == 4 and default == str(added[2][0]) and final == added
    version, _, changed = run(["2", "1", "", "", "", "https://other.example/v1"] + [""] * 5, ["", "replacement"])
    assert version == 5 and box.decrypt(changed[0][2], f"model:{before[0][0]}") == "replacement"
    output = capsys.readouterr().out
    assert all(key not in output for key in (MODEL["api_token"], "new-key", "replacement"))


def test_policy_installation_publish_and_disabled_models(env, admin_client, monkeypatch, tmp_path, capsys):
    import policy_setup
    from policy import Policy

    monkeypatch.setenv("DATABASE_URL", env.database_url)
    monkeypatch.setattr(policy_setup.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    cert, key = self_signed("testserver")
    pem, private = tmp_path / "server.crt", tmp_path / "server.key"
    pem.write_bytes(cert)
    private.write_bytes(key)
    settings = dataclasses.replace(env.settings, tls_cert_file=pem, tls_key_file=private)
    monkeypatch.setattr(policy_setup, "load_settings", lambda: settings)
    monkeypatch.setattr(policy_setup, "PodmanRuntime", lambda settings: env.runtime)
    monkeypatch.setattr(policy_setup, "prompt_policy", lambda: Policy.model_validate(DEFAULTS))
    with pytest.raises(SystemExit) as pending:
        policy_setup.setup(True)
    assert pending.value.code == 3
    policy_setup.setup(False)
    output = capsys.readouterr().out
    assert f"local:{settings.data_root('local')}/managed/relay.crt" in output
    assert "/etc/hermes/managed/relay.crt" in output and "testserver" in output
    assert "PRIVATE KEY" not in output
    config, dotenv = env.runtime.policies.pop("local")
    assert "TANGGOU_POLICY_VERSION=1" in dotenv and "testserver/api/relay/v1" in config
    with pytest.raises(SystemExit, match="local"):
        policy_setup.setup(True)
    assert not env.runtime.policies
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    policy_setup.setup(False)
    policy_setup.setup(True)
    c, auth = admin_client, register_and_verify(env)
    admin_login(c)
    data = c.get(ADMIN + "defaults").json()["defaults"]
    assert data.pop("updated_at") and data["config_version"] == 1
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=DEFAULTS).status_code == 422
    selected = {"name": "explicit", "selected_model_id": SECOND["id"]}
    agent = c.post("/api/agents", json=selected, headers=auth).json()
    assert agent["model_name"] == "Test 2"
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json={**data, "models": data["models"][:1]}).status_code == 422
    data["models"][1]["enabled"] = False
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=data).json() == {
        "applied": 1, "failed": 0, "failed_hosts": []}
    assert len(c.get("/api/models", headers=auth).json()["models"]) == 1
    assert c.post("/api/agents", json=selected, headers=auth).status_code == 422
    assert "MUM_MODEL_TOKEN" not in env.runtime.profiles[agent["container_name"]][agent["profile"]]


def test_admin_validation_publish_failure_and_logout(env, admin_client):
    c = admin_client
    auth = register_and_verify(env)
    c.post("/api/agents", json={"name": "a"}, headers=auth)
    assert c.post(ADMIN + "login", headers=ADMIN_HEADERS,
                  json={"username": "Admin", "password": "wrong"}).status_code == 401
    admin_login(c)
    for bad in ({"timezone": "Mars/Base"}, {"approvals": "always"}, {"endpoint": {**MODEL, "base_url": "bad"}}):
        result = c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json={**DEFAULTS, **bad})
        assert result.status_code == 422 and MODEL["api_token"] not in result.text
    env.runtime.unavailable = True
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=DEFAULTS).json() == {
        "applied": 0, "failed": 1, "failed_hosts": ["local"]}
    assert c.get(ADMIN + "defaults").json()["defaults"]["models"][0]["key_set"]
    changed = {**DEFAULTS, "config_version": 1,
               "models": [{**FIRST, "base_url": "https://other.example/v1", "api_token": ""}]}
    assert c.put(ADMIN + "defaults", headers=ADMIN_HEADERS, json=changed).status_code == 422
    assert c.post(ADMIN + "logout", headers=ADMIN_HEADERS).status_code == 200
    assert c.get(ADMIN + "defaults").status_code == 401


def test_the_console_refuses_an_agent_without_any_model(env):
    from starlette.websockets import WebSocketDisconnect

    c, auth = env.client, register_and_verify(env)
    agent = c.post("/api/agents", json={"name": "a"}, headers=auth).json()
    base = f"/api/agents/{agent['id']}/console"
    ticket = c.post(f"{base}/ticket", headers=auth).json()["ticket"]
    with c.websocket_connect(f"{base}/terminal?ticket={ticket}", headers={"origin": "https://testserver"}) as ws, \
            pytest.raises(WebSocketDisconnect) as closed:
        ws.receive_bytes()
    assert closed.value.code == 4412 and env.runtime.terminals == []


def test_ensure_container_creates_a_missing_container_once_and_only_starts_an_existing_one():
    from agent_runtime import RuntimePolicy

    calls = []
    spec = ContainerSpec(CONTAINER_UUID, OWNER_UUID, "hermes-x", "docker.io/nousresearch/hermes-agent:latest",
                         policy=RuntimePolicy(cpus=1.5, memory_mb=3072, pids=128),
                         data_dir=f"/srv/data/users/{OWNER_UUID}/containers/{CONTAINER_UUID}/hermes-home")

    class Container:
        id = "cid-1"
        status = "exited"

        def update(self, **kwargs):
            calls.append(("update", kwargs))

        def start(self):
            calls.append("start")

    class FakeClient:
        exists = False

        class images:
            @staticmethod
            def pull(image, policy):
                calls.append("pull")

        class containers:
            @staticmethod
            def get(name):
                if FakeClient.exists:
                    return Container()
                raise NotFound("no such container")

            @staticmethod
            def create(image, **kwargs):
                calls.append(("create", kwargs["name"]))
                assert kwargs["command"] == ["sh", "-c", BOOT_SCRIPT]
                assert kwargs["cpu_quota"] / kwargs["cpu_period"] == 1.5
                assert kwargs["mem_limit"] == 3 * 1024**3 and kwargs["pids_limit"] == 128
                check_data_mounts(kwargs, spec.data_dir)
                assert kwargs["labels"]["io.hermes.multiusermgmt.owner"] == OWNER_UUID
                FakeClient.exists = True
                return Container()

        def close(self):
            pass

    runtime = PodmanRuntime(Settings(database_url="unused", jwt_secret="t" * 48, agent_data_root="/srv/data",
                                     podman_url="ssh://test@node/run/test.sock"),
                            client_factory=lambda host: FakeClient())
    runtime._run_helper = lambda client, image, root, script, env, **kw: calls.append(("helper", env["CONTAINER_REL"]))
    assert runtime.ensure_container(spec) == "cid-1"
    assert calls == ["pull", ("helper", f"users/{OWNER_UUID}/containers/{CONTAINER_UUID}"), ("create", "hermes-x"),
                     "start"]
    calls.clear()
    assert runtime.ensure_container(spec) == "cid-1"  # it exists now: only made to run
    assert calls == [("update", {"restart_policy": "always"}), "start"]
    runtime.apply_resources(spec)
    assert calls[-1] == ("update", {"cpu": {"period": 100000, "quota": 150000},
                                    "memory": {"limit": 3 * 1024**3}, "pids": {"limit": 128}})


def check_data_mounts(kwargs, data_dir):
    from podman.domain.containers_create import CreateMixin

    payload = CreateMixin._render_payload(kwargs)
    binds = {m["destination"]: (m["source"], set(m["options"])) for m in payload["mounts"]}
    flags = {"noexec", "nosuid", "nodev"}
    assert binds["/opt/data"] == (data_dir, flags | {"rw"})
    assert binds["/etc/tanggou-relay"] == (data_dir.rsplit("/", 1)[0] + "/relay", flags | {"ro"})
    assert kwargs["environment"]["HERMES_MANAGED_DIR"] == "/etc/hermes/managed"
    assert binds["/etc/hermes/managed"] == (data_dir.rsplit("/users/", 1)[0] + "/managed", flags | {"ro"})
    if kwargs.get("userns_mode") == "keep-id":
        assert binds["/etc/tanggou-gate"] == (f"/var/lib/tanggou-gates/{OWNER_UUID}", flags | {"ro"})
        assert payload["netns"]["nsmode"] == "slirp4netns"


def test_boot_script_turns_on_profile_multiplexing_before_the_gateway(tmp_path):
    log = tmp_path / "hermes.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "hermes").write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n')
    (bin_dir / "hermes").chmod(0o755)
    env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "HERMES_MANAGED_DIR": str(tmp_path)}
    assert subprocess.run(["sh", "-c", BOOT_SCRIPT], env=env).returncode != 0
    (tmp_path / "config.yaml").write_text("{}")
    (tmp_path / ".env").write_text("TANGGOU_POLICY_VERSION=1")
    subprocess.run(["sh", "-c", BOOT_SCRIPT], check=True, env=env)
    assert log.read_text().splitlines() == ["config set gateway.multiplex_profiles true", "gateway run"]


@pytest.mark.parametrize("refuses_update", [False, True])
def test_podman_pause_disables_restart_and_resume_restores_it(refuses_update):
    calls = []

    class FakeContainer:
        status = "exited"

        def start(self):
            calls.append(("start", {}))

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

    runtime = PodmanRuntime(Settings(database_url="unused", jwt_secret="t" * 48), client_factory=lambda host: FakeClient())
    runtime.pause("local", "hermes-x")
    assert calls == [("update", {"restart_policy": "no"}),
                     ("stop", {"timeout": STOP_TIMEOUT_SECONDS, "ignore": True})]
    calls.clear()
    runtime.resume("local", "hermes-x")
    assert calls == [("update", {"restart_policy": "always"}), ("start", {})]


def test_qq_sign_in_creates_one_user_and_rejects_forged_state(env):
    c = env.client
    start = c.get("/api/auth/sso/qq/start", follow_redirects=False)
    location = urlsplit(start.headers["location"])
    assert location.netloc == "graph.qq.com"
    query = parse_qs(location.query)
    assert query["redirect_uri"] == ["https://testserver/api/auth/sso/qq/callback"]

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


def test_unconfigured_provider_returns_to_login(env):
    settings = dataclasses.replace(env.settings, wechat_app_id="", wechat_mp_app_id="")
    with TestClient(create_app(settings, runtime=env.runtime, http_client=env.http, mailer=env.mailer)) as c:
        assert c.get("/api/auth/providers").json() == {"email": True, "wechat": False, "qq": True}
        response = c.get("/api/auth/sso/wechat/start", follow_redirects=False)
        assert response.headers["location"] == "/#/login?sso_error=sso_disabled"


def sso_login(c, provider, user_agent="Mozilla/5.0 (Windows NT 10.0)"):
    """Runs start → provider → callback in one browser; returns (authorize URL, callback response)."""
    start = c.get(f"/api/auth/sso/{provider}/start", headers={"User-Agent": user_agent}, follow_redirects=False)
    authorize = urlsplit(start.headers["location"])
    state = parse_qs(authorize.query)["state"][0]
    done = c.get(f"/api/auth/sso/{provider}/callback", params={"code": "good-code", "state": state},
                 follow_redirects=False)
    return authorize, done


def bearer(c):
    response = c.post("/api/auth/refresh", headers=FETCH)
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_wechat_qr_and_in_app_sign_in_reach_one_account_through_the_unionid(env):
    c = env.client
    qr, done = sso_login(c, "wechat")
    assert (qr.netloc, qr.path) == ("open.weixin.qq.com", "/connect/qrconnect")
    assert parse_qs(qr.query)["appid"] == ["wx-web"] and parse_qs(qr.query)["scope"] == ["snsapi_login"]
    assert done.headers["location"] == "/#/app/agents"
    account = c.get("/api/account", headers=bearer(c)).json()
    assert account["display_name"] == "微信小明" and account["balance_cents"] == 1000
    assert account["has_password"] is False

    c.cookies.clear()
    in_app, done = sso_login(c, "wechat", user_agent="Mozilla/5.0 (iPhone) MicroMessenger/8.0.50")
    assert in_app.path == "/connect/oauth2/authorize" and parse_qs(in_app.query)["appid"] == ["wx-mp"]
    assert parse_qs(in_app.query)["scope"] == ["snsapi_userinfo"]
    assert done.headers["location"] == "/#/app/agents"
    again = c.get("/api/account", headers=bearer(c)).json()
    assert again["user_id"] == account["user_id"] and len(again["identities"]) == 1


def test_wechat_refusing_the_code_returns_to_login(env):
    c = env.client
    start = c.get("/api/auth/sso/wechat/start", follow_redirects=False)
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    done = c.get("/api/auth/sso/wechat/callback", params={"code": "stale", "state": state}, follow_redirects=False)
    assert done.headers["location"] == "/#/login?sso_error=provider_token_failed"
    assert "mum_refresh" not in c.cookies


def test_an_account_keeps_its_wechat_identity_when_the_unionid_first_appears(env):
    c = env.client
    env.wechat_people["unionid"] = None  # website app not yet bound to the Open Platform
    sso_login(c, "wechat")
    before = c.get("/api/account", headers=bearer(c)).json()["user_id"]
    env.wechat_people["unionid"] = "WX-UNION"
    c.cookies.clear()
    sso_login(c, "wechat")
    assert c.get("/api/account", headers=bearer(c)).json()["user_id"] == before
    with psycopg.connect(env.database_url) as conn:
        assert conn.execute("SELECT subject FROM user_identities").fetchall() == [("union:WX-UNION",)]


def test_linking_qq_to_an_email_account_and_unlinking_it(env):
    c = env.client
    alice = register_and_verify(env)
    linking = c.post("/api/account/identities/qq/link", headers=alice)
    assert linking.status_code == 200, linking.text
    state = parse_qs(urlsplit(linking.json()["authorize_url"]).query)["state"][0]
    done = c.get("/api/auth/sso/qq/callback", params={"code": "good-code", "state": state}, follow_redirects=False)
    assert done.headers["location"] == "/#/app/account?linked=qq"
    account = c.get("/api/account", headers=alice).json()
    assert [i["provider"] for i in account["identities"]] == ["qq"] and account["has_password"]

    # QQ now signs in to Alice's account instead of creating a new one.
    c.cookies.clear()
    sso_login(c, "qq")
    assert c.get("/api/account", headers=bearer(c)).json()["user_id"] == account["user_id"]

    # The same QQ cannot be linked to a second account.
    c.cookies.clear()
    bob = register_and_verify(env, email="bob@example.com")
    state = parse_qs(urlsplit(c.post("/api/account/identities/qq/link", headers=bob).json()["authorize_url"]).query)
    done = c.get("/api/auth/sso/qq/callback", params={"code": "good-code", "state": state["state"][0]},
                 follow_redirects=False)
    assert done.headers["location"] == "/#/app/account?sso_error=identity_in_use"
    assert c.get("/api/account", headers=bob).json()["identities"] == []

    identity_id = account["identities"][0]["id"]
    assert c.delete(f"/api/account/identities/{identity_id}", headers=bob).status_code == 404
    assert c.delete(f"/api/account/identities/{identity_id}", headers=alice).status_code == 204
    assert c.get("/api/account", headers=alice).json()["identities"] == []


def test_a_link_state_cannot_be_used_to_sign_in_to_its_owner(env):
    """A link URL leaked to someone else must not log them in to the linking account."""
    c = env.client
    alice = register_and_verify(env)
    state = parse_qs(urlsplit(c.post("/api/account/identities/qq/link", headers=alice).json()["authorize_url"]).query)
    c.cookies.clear()  # another browser: it has neither Alice's session nor her state cookie
    done = c.get("/api/auth/sso/qq/callback", params={"code": "good-code", "state": state["state"][0]},
                 follow_redirects=False)
    assert done.headers["location"] == "/#/login?sso_error=state_invalid"
    assert "mum_refresh" not in c.cookies


def test_the_only_sign_in_method_cannot_be_unlinked(env):
    c = env.client
    sso_login(c, "qq")
    headers = bearer(c)
    [identity] = c.get("/api/account", headers=headers).json()["identities"]
    response = c.delete(f"/api/account/identities/{identity['id']}", headers=headers)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "last_sign_in_method"


def test_a_qq_account_binds_an_email_and_then_signs_in_with_it(env):
    c = env.client
    register_and_verify(env, email="taken@example.com")
    c.cookies.clear()
    sso_login(c, "qq")
    headers = bearer(c)
    taken = c.post("/api/account/email", json={"email": "taken@example.com", "password": "new-pass-123"},
                   headers=headers)
    assert taken.status_code == 409 and taken.json()["detail"]["code"] == "email_taken"

    # An unfinished registration does not block the address; proving the mailbox wins.
    c.post("/api/auth/register", json={"email": "Q@Example.com", "password": "someone-else-1"})
    assert c.post("/api/account/email", json={"email": "Q@Example.com", "password": "new-pass-123"},
                  headers=headers).status_code == 202
    wrong = c.post("/api/account/email/verify", json={"code": "000000"}, headers=headers)
    assert wrong.status_code == 400
    code = env.mailer.codes["q@example.com"][-1]
    bound = c.post("/api/account/email/verify", json={"code": code}, headers=headers)
    assert bound.status_code == 200, bound.text
    assert bound.json()["email"] == "q@example.com" and bound.json()["has_password"]
    assert c.post("/api/account/email/verify", json={"code": code}, headers=headers).status_code == 409

    login = c.post("/api/auth/login", json={"email": "q@example.com", "password": "new-pass-123"})
    assert login.status_code == 200
    assert login.json()["user"]["id"] == c.get("/api/account", headers=headers).json()["user_id"]
    # With a password in place, QQ can now be unlinked.
    [identity] = c.get("/api/account", headers=headers).json()["identities"]
    assert c.delete(f"/api/account/identities/{identity['id']}", headers=headers).status_code == 204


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

    runtime = PodmanRuntime(Settings(database_url="unused", jwt_secret="t" * 48), client_factory=lambda host: FakeClient())
    argv = hermes_console_command("agent-0123456789ab", "hi")
    events = list(runtime.exec_stream("local", "hermes-x", argv))

    assert calls[0] == ("/containers/hermes-x/exec", {"AttachStdout": True, "AttachStderr": True,
                                                      "AttachStdin": False, "Tty": False, "Cmd": argv})
    stdout = "".join(e.text for e in events if isinstance(e, ExecOutput) and e.stream == "stdout")
    assert stdout == "hello 你好"
    assert ExecOutput("stderr", "warn") in events
    assert events[-1] == ExecExit(3)


TLS_ENV = {"DATABASE_URL": "postgresql://unused", "JWT_SECRET": "t" * 48,
           "MODEL_CONFIG_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="}


def test_tls_settings_default_to_443_with_a_port_80_listener_and_validate_their_inputs(tmp_path):
    acme = load_settings({**TLS_ENV, "TLS_MODE": "acme", "PUBLIC_BASE_URL": "https://Agents.Example.com"})
    assert (acme.port, acme.http_port, acme.acme_domains, acme.cookie_secure) == (443, 80, ("agents.example.com",), True)
    assert load_settings(TLS_ENV).port == 8080 and load_settings(TLS_ENV).http_port == 0
    with pytest.raises(ConfigError, match="https://"):
        load_settings({**TLS_ENV, "TLS_MODE": "acme", "PUBLIC_BASE_URL": "http://agents.example.com"})
    with pytest.raises(ConfigError, match="HTTP_PORT"):
        load_settings({**TLS_ENV, "TLS_MODE": "acme", "PUBLIC_BASE_URL": "https://a.example", "HTTP_PORT": "0"})
    with pytest.raises(ConfigError, match="does not exist"):
        load_settings({**TLS_ENV, "TLS_MODE": "files", "PUBLIC_BASE_URL": "https://a.example",
                       "TLS_CERT_FILE": str(tmp_path / "missing.pem"), "TLS_KEY_FILE": str(tmp_path / "k.pem")})
    # Without TLS_CERT_FILE: certbot's files for the PUBLIC_BASE_URL host, as BackendService serves them.
    with pytest.raises(ConfigError, match="/etc/letsencrypt/live/a.example/fullchain.pem"):
        load_settings({**TLS_ENV, "TLS_MODE": "files", "PUBLIC_BASE_URL": "https://a.example/AgentService"})


def self_signed(name):
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.UTC)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=90)).sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()))


def test_relay_trust_is_scoped_to_the_model_endpoint_and_excludes_the_private_key(tmp_path):
    from policy import managed_files, relay_certificate

    cert, key = self_signed("testserver")
    pem = tmp_path / "bundle.pem"
    pem.write_bytes(cert + key)
    settings = Settings(database_url="unused", jwt_secret="t" * 48, tls_cert_file=pem, podman_url="unix:///test")
    public = relay_certificate(settings)
    assert public.encode() == cert.strip()
    values = {"approvals": "manual", "models": [], "config_version": 1}
    config, _ = managed_files(values, "https://testserver/AgentService", public)
    route = json.loads(config)["providers"]["tanggou-relay"]
    assert route["base_url"] == "https://testserver/AgentService/api/relay/v1"
    assert route["ssl_verify"] and route["ssl_ca_cert"] == "/etc/hermes/managed/relay.crt"
    plain = json.loads(managed_files(values, "https://testserver", "")[0])
    assert "ssl_ca_cert" not in plain["providers"]["tanggou-relay"]


def served_name(context):
    """The common name a client sees in a handshake with ``context``."""
    import ssl

    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.check_hostname, client_ctx.verify_mode = False, ssl.CERT_NONE
    c_in, c_out, s_in, s_out = ssl.MemoryBIO(), ssl.MemoryBIO(), ssl.MemoryBIO(), ssl.MemoryBIO()
    client, server = client_ctx.wrap_bio(c_in, c_out), context.wrap_bio(s_in, s_out, server_side=True)
    for _ in range(10):
        for side in (client, server):
            try:
                side.do_handshake()
            except ssl.SSLWantReadError:
                pass
        s_in.write(c_out.read())
        c_in.write(s_out.read())
    from cryptography import x509
    return x509.load_der_x509_certificate(client.getpeercert(binary_form=True)).subject.rfc4514_string()


def test_a_half_renewed_certificate_keeps_the_old_one_served_until_the_pair_matches(tmp_path):
    import asyncio
    import ssl

    import tls

    certfile, keyfile = tmp_path / "fullchain.pem", tmp_path / "privkey.pem"
    old_cert, old_key = self_signed("old.example")
    new_cert, new_key = self_signed("new.example")
    certfile.write_bytes(old_cert)
    keyfile.write_bytes(old_key)
    context = tls.tls_context(certfile, keyfile)
    refresh = tls.files_reloader(context, certfile, keyfile)

    certfile.write_bytes(new_cert)  # certbot has swapped the certificate, not yet the key
    os.utime(certfile, ns=(time.time_ns() + 10**9,) * 2)
    with pytest.raises(ssl.SSLError):
        asyncio.run(refresh())
    assert served_name(context) == "CN=old.example"

    keyfile.write_bytes(new_key)
    os.utime(keyfile, ns=(time.time_ns() + 10**9,) * 2)
    asyncio.run(refresh())
    assert served_name(context) == "CN=new.example"


def test_behind_a_path_prefix_cookies_and_redirects_carry_the_prefix(env):
    # BackendService forwards https://<host>/AgentService/<path> to this service as /<path>.
    settings = dataclasses.replace(env.settings, public_base_url="http://testserver/AgentService")
    with TestClient(create_app(settings, runtime=env.runtime, http_client=env.http, mailer=env.mailer)) as c:
        c.post("/api/auth/register", json={"email": "p@example.com", "password": "correct-horse-1"})
        verified = c.post("/api/auth/verify-email", json={"email": "p@example.com", "password": "correct-horse-1",
                                                          "code": env.mailer.codes["p@example.com"][-1]})
        assert "Path=/AgentService/api/auth" in verified.headers["set-cookie"]

        start = c.get("/api/auth/sso/qq/start", follow_redirects=False)
        assert "Path=/AgentService/api/auth/sso" in start.headers["set-cookie"]
        assert parse_qs(urlsplit(start.headers["location"]).query)["redirect_uri"] == [
            "http://testserver/AgentService/api/auth/sso/qq/callback"]
        forged = c.get("/api/auth/sso/qq/callback", params={"code": "good-code", "state": "0" * 48},
                       follow_redirects=False)
        assert forged.headers["location"] == "/AgentService/#/login?sso_error=state_invalid"


def test_port_80_answers_acme_challenges_and_redirects_only_to_the_public_origin():
    import tls

    settings = Settings(database_url="unused", jwt_secret="t" * 48, public_base_url="https://agents.example.com")
    challenges = {"tok123": "tok123.thumbprint"}
    # No ``with``: uvicorn runs this app with lifespan="off".
    c = TestClient(tls.http_listener_app(settings, challenges), base_url="http://evil.example")
    answer = c.get("/.well-known/acme-challenge/tok123")
    assert (answer.status_code, answer.text) == (200, "tok123.thumbprint")
    redirect = c.get("/app?x=1", follow_redirects=False)
    assert redirect.status_code == 308
    assert redirect.headers["location"] == "https://agents.example.com/app?x=1"
    assert c.get("/.well-known/acme-challenge/unknown", follow_redirects=False).status_code == 308


def two_host_app(env, **overrides):
    from config import HostConfig

    hosts = (HostConfig("node-a", "unix:///run/a.sock", max_agents=1),
             HostConfig("node-b", "unix:///run/b.sock", max_agents=2), *overrides.pop("extra_hosts", ()))
    settings = dataclasses.replace(env.settings, agent_hosts=hosts, max_agents_per_user=10,
                                   signup_bonus_cents=5000, **overrides)
    return create_app(settings, runtime=env.runtime, http_client=env.http, mailer=env.mailer)


def create(c, headers, name):
    return c.post("/api/agents", json={"name": name}, headers=headers)


def wait_running(c, headers, agent):
    deadline = time.monotonic() + 5
    while c.get(f"/api/agents/{agent['id']}", headers=headers).json()["status"] != "running":
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_user_containers_are_placed_on_the_least_loaded_host_and_nothing_is_charged_when_all_are_full(env):
    with TestClient(two_host_app(env), backend_options={"loop_factory": asyncio.SelectorEventLoop}) as c:
        env.client = c
        users = [register_and_verify(env, f"u{n}@example.com") for n in range(4)]
        placed = []
        for headers in users[:3]:
            response = create(c, headers, "one")
            assert response.status_code == 202, response.text
            placed.append(env.runtime.hosts[response.json()["container_name"]])
        assert placed == ["node-a", "node-b", "node-b"]  # a tie goes to the first host in the file

        # A user's next agent joins the user's container: it needs no new room.
        second = create(c, users[0], "two")
        assert second.status_code == 202 and env.runtime.hosts[second.json()["container_name"]] == "node-a"

        balance = c.get("/api/account", headers=users[3]).json()["balance_cents"]
        full = create(c, users[3], "one")
        assert full.status_code == 503 and full.json()["detail"]["code"] == "no_capacity"
        assert c.get("/api/account", headers=users[3]).json()["balance_cents"] == balance
        assert c.get("/api/agents", headers=users[3]).json()["items"] == []

        # A user whose agents are all paused frees the host's capacity (not their data), so a resume needs room.
        mine = c.get("/api/agents", headers=users[0]).json()["items"]
        for agent in mine:
            assert c.post(f"/api/agents/{agent['id']}/pause", headers=users[0]).status_code == 200
        assert env.runtime.hosts[create(c, users[3], "one").json()["container_name"]] == "node-a"
        full_host = c.post(f"/api/agents/{mine[0]['id']}/resume", headers=users[0])
        assert full_host.status_code == 503 and full_host.json()["detail"]["code"] == "no_capacity"
        assert c.get(f"/api/agents/{mine[0]['id']}", headers=users[0]).json()["status"] == "paused"


def test_draining_and_unreachable_hosts_receive_no_new_containers(env):
    from config import HostConfig

    app = two_host_app(env, extra_hosts=(HostConfig("node-c", "unix:///run/c.sock", max_agents=5, draining=True),))
    with TestClient(app, backend_options={"loop_factory": asyncio.SelectorEventLoop}) as c:
        env.client = c
        x, y, z = (register_and_verify(env, f"{n}@example.com") for n in "xyz")
        app.state.host_health.record("node-a", False)
        assert env.runtime.hosts[create(c, x, "a").json()["container_name"]] == "node-b"
        assert env.runtime.hosts[create(c, y, "a").json()["container_name"]] == "node-b"
        assert create(c, z, "a").json()["detail"]["code"] == "no_capacity"  # node-c is draining
        app.state.host_health.record("node-a", True)
        assert env.runtime.hosts[create(c, z, "a").json()["container_name"]] == "node-a"


def test_an_unreachable_host_only_affects_its_own_users(env):
    with TestClient(two_host_app(env), backend_options={"loop_factory": asyncio.SelectorEventLoop}) as c:
        env.client = c
        on_a_user, on_b_user = register_and_verify(env, "a@example.com"), register_and_verify(env, "b@example.com")
        on_a, on_b = create(c, on_a_user, "on-a").json(), create(c, on_b_user, "on-b").json()
        wait_running(c, on_a_user, on_a)
        wait_running(c, on_b_user, on_b)
        assert (env.runtime.hosts[on_a["container_name"]], env.runtime.hosts[on_b["container_name"]]) == (
            "node-a", "node-b")
        env.runtime.down.add("node-a")

        listing = c.get("/api/agents", headers=on_a_user).json()
        assert listing["runtime_available"] is False and listing["items"][0]["container_state"] is None
        listing = c.get("/api/agents", headers=on_b_user).json()
        assert listing["runtime_available"] is True and listing["items"][0]["container_state"] == "running"

        with c.stream("POST", f"/api/agents/{on_a['id']}/messages", json={"text": "hi"}, headers=on_a_user) as r:
            events = [json.loads(line) for line in r.iter_lines() if line]
        assert events[-1]["type"] == "error"
        with c.stream("POST", f"/api/agents/{on_b['id']}/messages", json={"text": "hi"}, headers=on_b_user) as r:
            events = [json.loads(line) for line in r.iter_lines() if line]
        assert events[-1] == {"type": "done", "exit_code": 0}


@pytest.mark.parametrize("hosts, error", [
    ([{"name": "a", "podman_url": "unix:///a.sock"}, {"name": "b", "podman_url": "unix:///b.sock", "max_agents": 3}],
     "max_agents is required"),
    ([{"name": "a", "podman_url": "tcp://10.0.0.2:8080", "max_agents": 3}], "unix:///"),
    ([{"name": "a", "podman_url": "ssh://10.0.0.2/run/podman.sock", "max_agents": 3}], "ssh://user@host"),
    ([{"name": "a", "podman_url": "unix:///a", "max_agents": 1}, {"name": "a", "podman_url": "unix:///b", "max_agents": 1}],
     "unique"),
    ([{"name": "Bad Name", "podman_url": "unix:///a"}], "lowercase"),
])
def test_hosts_file_is_validated(tmp_path, hosts, error):
    path = tmp_path / "hosts.json"
    path.write_text(json.dumps({"hosts": hosts}))
    with pytest.raises(ConfigError, match=error):
        load_settings({**TLS_ENV, "AGENT_HOSTS_FILE": str(path)})


FAKE_SSH = '''#!{python}
"""Stands in for OpenSSH: logs its argv, then forwards -L local:remote Unix sockets."""
import os, socket, sys, threading
args = sys.argv[1:]
if os.environ.get("FAKE_SSH_FAIL"):
    sys.stderr.write("Host key verification failed.\\n")
    sys.exit(255)
with open(os.environ["FAKE_SSH_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")
import select
servers = {}
for i, arg in enumerate(args):
    if arg == "-L":
        local, remote = args[i+1].split(":", 1)
        server = socket.socket(socket.AF_UNIX)
        server.bind(local)
        server.listen()
        servers[server] = remote

def pipe(src, dst):
    try:
        while data := src.recv(65536):
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass

while True:
    server = select.select(list(servers), [], [])[0][0]
    conn, _ = server.accept()
    upstream = socket.socket(socket.AF_UNIX)
    upstream.connect(servers[server])
    threading.Thread(target=pipe, args=(conn, upstream), daemon=True).start()
    threading.Thread(target=pipe, args=(upstream, conn), daemon=True).start()
'''


@pytest.fixture
def remote_podman(tmp_path, monkeypatch):
    """A fake remote Podman API on a Unix socket, reachable only through a fake ``ssh`` on PATH."""
    import http.server
    import socketserver
    import sys
    import tempfile
    import threading

    sockets = Path(tempfile.mkdtemp(dir="/tmp"))  # Unix socket paths must stay short
    remote = sockets / "podman.sock"

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"OK"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):  # podman-py pings with HEAD /_ping
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def address_string(self):
            return "remote"

        def log_message(self, *args):
            pass

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    server = Server(str(remote), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(FAKE_SSH.replace("{python}", sys.executable))
    ssh.chmod(0o755)
    log = tmp_path / "ssh.log"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SSH_LOG", str(log))
    key = tmp_path / "id_ed25519"
    key.write_text("not a real key")
    yield SimpleNamespace(remote=remote, log=log, key=key)
    server.shutdown()
    server.server_close()
    shutil.rmtree(sockets, ignore_errors=True)


def test_remote_hosts_are_reached_through_a_restartable_ssh_tunnel(remote_podman, monkeypatch):
    from config import HostConfig

    host = HostConfig("node-2", f"ssh://hermes@10.0.0.12:2222{remote_podman.remote}", max_agents=5,
                      identity=str(remote_podman.key))
    runtime = PodmanRuntime(Settings(database_url="unused", jwt_secret="t" * 48, agent_hosts=(host,)))
    try:
        runtime.ping("node-2")
        [argv] = remote_podman.log.read_text().splitlines()
        assert "StrictHostKeyChecking=yes" in argv and "BatchMode=yes" in argv
        assert "node-2.isolation.sock:/run/tanggou-isolation.sock" in argv
        assert f"-i {remote_podman.key}" in argv and "-p 2222" in argv and argv.endswith("hermes@10.0.0.12")

        runtime.ping("node-2")  # reuses the open tunnel
        assert len(remote_podman.log.read_text().splitlines()) == 1

        tunnel = runtime._tunnels["node-2"]
        tunnel._proc.kill()
        tunnel._proc.wait()
        runtime.ping("node-2")  # a dead tunnel is reopened on the next call
        assert len(remote_podman.log.read_text().splitlines()) == 2
    finally:
        runtime.close()
    assert not tunnel.local_socket.exists()

    monkeypatch.setenv("FAKE_SSH_FAIL", "1")
    failing = PodmanRuntime(Settings(database_url="unused", jwt_secret="t" * 48, agent_hosts=(host,)))
    started = time.monotonic()
    with pytest.raises(RuntimeUnavailable, match="Host key verification failed"):
        failing.ping("node-2")
    assert time.monotonic() - started < 5
    with pytest.raises(RuntimeUnavailable, match="not configured"):
        failing.ping("node-9")
    failing.close()


def fake_host_install(tmp_path, facts_text=None):
    """A Hermes install laid out like the installer's: checkout, installs/<key>/facts.json, tools/python."""
    import host_install

    home = tmp_path / "hermes-home"
    root = home / "hermes-agent"
    root.mkdir(parents=True)
    (root / "hermes_bootstrap.py").write_text("")
    install = host_install.HostInstall(root, home)
    python = install.tools_dir / "python-3.14" / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\nprintf "%s|" "$MUM_HERMES_BOOT_PY" "$@" > "$ARGS_LOG"\n')
    python.chmod(0o755)
    venv = install.state_dir / "environments" / "gen1" / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(python)
    install.state_dir.joinpath("facts.json").write_text(
        facts_text or json.dumps({"packages": {"venv": {"environment": str(venv), "extras": ["all"]}}, "schema": 1},
                                 indent=2))
    return install, venv


def test_host_install_is_mounted_read_only_and_hermes_runs_as_the_service_user(tmp_path, monkeypatch):
    import host_install

    install, _ = fake_host_install(tmp_path)
    install.check()
    settings = Settings(database_url="unused", jwt_secret="t" * 48, hermes_install=install,
                        podman_url="unix:///run/test.sock")
    created = {}

    class FakeClient:
        class containers:
            @staticmethod
            def create(image, **kwargs):
                created.update(kwargs, image=image)
                raise APIError("stop here")

            @staticmethod
            def get(name):
                raise NotFound(name)

        class images:
            @staticmethod
            def pull(*args, **kwargs):
                pass

        class volumes:
            @staticmethod
            def create(*args, **kwargs):
                pass

            @staticmethod
            def get(name):
                raise NotFound(name)

        def close(self):
            pass

    from agent_runtime import container_data_dir

    settings = dataclasses.replace(settings, agent_data_root=str(tmp_path / "data"))
    data_dir = container_data_dir(settings.agent_data_root, OWNER_UUID, CONTAINER_UUID)
    spec = ContainerSpec(CONTAINER_UUID, OWNER_UUID, "hermes-x", settings.container_image(), data_dir=data_dir)
    runtime = PodmanRuntime(settings, client_factory=lambda host: FakeClient())
    monkeypatch.setattr(runtime, "_isolation", lambda *args, **kw: "")
    runtime._run_helper = lambda *args, **kwargs: ""
    with pytest.raises(RuntimeUnavailable):
        runtime.ensure_container(spec)
    assert created["image"] == "docker.io/library/ubuntu:24.04"
    assert created["userns_mode"] == "keep-id" and created["cap_drop"] == ["ALL"] and created["init"] is True
    assert created["no_new_privileges"] and created["read_only"] and created["read_write_tmpfs"]
    check_data_mounts(created, data_dir)
    assert {(m["source"], m["target"], m["read_only"]) for m in created["mounts"]} == {
        (str(p.resolve()), str(p.resolve()), True) for p in (install.root, install.state_dir, install.tools_dir)}
    assert str(install.home.resolve()) not in {m["source"] for m in created["mounts"]}  # the owner's .env stays out
    env = created["environment"]
    assert env["HERMES_HOME"] == env["HOME"] == "/opt/data"
    assert "OPENROUTER_API_KEY" not in env
    assert created["command"] == ["sh", "-c", BOOT_SCRIPT]


@pytest.mark.parametrize("compact", [False, True])
def test_container_launcher_starts_hermes_on_the_committed_environment(tmp_path, compact):
    import host_install

    install, venv = fake_host_install(tmp_path)
    if compact:
        install.state_dir.joinpath("facts.json").write_text(json.dumps(
            {"schema": 1, "packages": {"venv": {"extras": ["all"], "environment": str(venv)}}}))
    data = tmp_path / "data"
    data.mkdir()
    log = tmp_path / "args.log"
    env = {**install.container_env(), "HOME": str(data), "ARGS_LOG": str(log)}
    # As the console runs it: argv straight to the launcher.
    subprocess.run(["sh", "-c", host_install.LAUNCHER, "hermes", "chat", "--query=-x $(touch pwned)"],
                   env=env, cwd=data, check=True)
    assert log.read_text() == f"{host_install.BOOT_PY}|-I|-c|{host_install.BOOT_PY}|chat|--query=-x $(touch pwned)|"
    assert not (data / "pwned").exists()
    gate = tmp_path / "ready"
    gate.write_text(f"{Path('/proc/1/stat').read_text().split()[21]}:{Path('/proc/1/ns/net').stat().st_ino}")
    subprocess.run(["sh", "-c", BOOT_SCRIPT.replace("/etc/tanggou-gate/ready", str(gate))],
                   env=env, cwd=data, check=True, timeout=10)
    assert log.read_text().endswith("|gateway|run|")
    assert not list(data.iterdir())


def test_container_launcher_explains_a_missing_environment(tmp_path):
    import host_install

    install, _ = fake_host_install(tmp_path, facts_text="{}")
    result = subprocess.run(["sh", "-c", host_install.LAUNCHER, "hermes", "chat"], env=install.container_env(),
                            capture_output=True, text=True, check=False)
    assert result.returncode == 127 and "hermes pm repair" in result.stderr


def test_host_install_settings_are_checked_at_start_up(tmp_path):
    install, venv = fake_host_install(tmp_path)
    settings = load_settings({**TLS_ENV, "HERMES_INSTALL_DIR": str(install.root)})
    assert settings.hermes_install.home == install.home and settings.container_image() == "docker.io/library/ubuntu:24.04"
    with pytest.raises(ConfigError, match="not a Hermes source install"):
        load_settings({**TLS_ENV, "HERMES_INSTALL_DIR": str(tmp_path)})
    # An environment on an interpreter outside the mounts would not start in the container.
    (venv / "bin" / "python").unlink()
    (venv / "bin" / "python").symlink_to(sys.executable)
    with pytest.raises(ConfigError, match="outside"):
        load_settings({**TLS_ENV, "HERMES_INSTALL_DIR": str(install.root)})


AGENT_UUID = "6f0b8a9e-0d3c-4c8e-9d6c-2f1e7b9a1c11"
CONTAINER_UUID = "2b3c4d5e-6f70-4812-9a3b-4c5d6e7f8091"
OWNER_UUID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def test_user_data_directory_layout_and_profile_names():
    from agent_runtime import container_data_dir, data_root_of

    path = container_data_dir("/srv/mum-data/", OWNER_UUID, CONTAINER_UUID)
    assert path == f"/srv/mum-data/users/{OWNER_UUID}/containers/{CONTAINER_UUID}/hermes-home"
    spec = ContainerSpec(CONTAINER_UUID, OWNER_UUID, "hermes-x", "img", data_dir=path)
    assert data_root_of(spec) == "/srv/mum-data"
    with pytest.raises(ValueError):
        container_data_dir("/srv", "../../etc", CONTAINER_UUID)  # ids must be UUIDs: no path tricks
    assert profile_name(AGENT_UUID) == "agent-6f0b8a9e0d3c"  # a valid Hermes profile id
    with pytest.raises(ValueError):
        profile_name("../x")


def _run_helper_script(script, root, **env):
    subprocess.run(["sh", "-c", script], check=True, env={"PATH": os.environ["PATH"], "HELPER_ROOT": str(root), **env})


def test_relay_key_cmd_selects_profile_and_reports_remaining_lifetime(tmp_path, monkeypatch):
    import policy
    from agent_runtime import PUBLISH_TOKEN_SCRIPT

    monkeypatch.setattr(policy, "RELAY_DIR", '"$HELPER_ROOT"')
    config, _ = policy.managed_files({"approvals": "manual", "models": [], "config_version": 1},
                                     "https://testserver", "")
    command = json.loads(config)["providers"]["tanggou-relay"]["key_cmd"]
    env = {"PATH": os.environ["PATH"], "HELPER_ROOT": str(tmp_path)}

    def read(profile):
        return subprocess.run(["sh", "-c", command], capture_output=True,
                              env={**env, "HERMES_HOME": "/opt/data/profiles/" + profile})

    first, second = "agent-111111111111", "agent-222222222222"
    for profile, value in [(first, "one"), (second, "two"), (first, "new")]:
        _run_helper_script(PUBLISH_TOKEN_SCRIPT, tmp_path, EXPIRES=str(int(time.time()) + 500),
                           TOKEN=value, PROFILE=profile)
        result = json.loads(read(profile).stdout)
        assert result["access_token"] == value and 480 < result["expires_in"] <= 500
    _run_helper_script(PUBLISH_TOKEN_SCRIPT, tmp_path, EXPIRES="1", TOKEN="expired", PROFILE=first)
    expired = read(first)
    assert expired.returncode != 0 and not expired.stdout
    assert json.loads(read(second).stdout)["access_token"] == "two"


def test_shared_policy_updates_in_place_and_stale_profiles_are_rejected(tmp_path):
    from agent_runtime import CHECK_POLICY_SCRIPT, PUBLISH_SCRIPT

    managed = tmp_path / "managed"
    managed.mkdir()
    inode = managed.stat().st_ino
    for version, mode in enumerate(("manual", "smart"), 1):
        files = {"MANAGED_YAML": json.dumps({"approvals": {"mode": mode}}),
                 "MANAGED_ENV": f"TANGGOU_POLICY_VERSION={version}"}
        _run_helper_script(PUBLISH_SCRIPT, tmp_path, **files)
        _run_helper_script(CHECK_POLICY_SCRIPT, tmp_path, **files)
        assert managed.stat().st_ino == inode
        assert json.loads((managed / "config.yaml").read_text())["approvals"]["mode"] == mode
    assert _run_profile_script(tmp_path, HERMES_MANAGED_DIR=str(managed), MUM_POLICY_VERSION="1") == ([], 1)
    assert _run_profile_script(tmp_path, HERMES_MANAGED_DIR=str(managed), MUM_POLICY_VERSION="2")[1] == 0


def test_data_helper_scripts_create_and_remove_one_users_directory(tmp_path):
    from agent_runtime import PREPARE_SCRIPT, REMOVE_SCRIPT, container_relative_dir

    rel = container_relative_dir(OWNER_UUID, CONTAINER_UUID)
    manifest = json.dumps({"container_id": CONTAINER_UUID, "container": "?? $(touch pwned)"}, ensure_ascii=False)
    common = {"CONTAINER_REL": rel, "OWNER_ID": OWNER_UUID}
    # Without HOME_UID (host-install mode); with it, the container's root chowns hermes-home to the image's user.
    _run_helper_script(PREPARE_SCRIPT, tmp_path, CONTAINER_MANIFEST=manifest, **common)
    user_dir = tmp_path / rel
    assert (user_dir / "hermes-home").is_dir()
    assert not (user_dir / "managed").exists()
    assert json.loads((user_dir / "container.json").read_text()) == json.loads(manifest)
    assert oct((user_dir / "hermes-home").stat().st_mode & 0o777) == "0o700"
    assert not (tmp_path / "pwned").exists()
    _run_helper_script(PREPARE_SCRIPT, tmp_path, CONTAINER_MANIFEST=manifest, **common)  # idempotent
    other = tmp_path / container_relative_dir(OWNER_UUID, "11111111-2222-4333-8444-555555555555") / "hermes-home"
    other.mkdir(parents=True)
    (user_dir / "hermes-home" / "state.db").write_text("x")

    _run_helper_script(REMOVE_SCRIPT, tmp_path, **common)
    assert not user_dir.exists() and other.is_dir()  # only this container's directory goes
    other.rmdir()
    other.parent.rmdir()
    _run_helper_script(REMOVE_SCRIPT, tmp_path, **common)  # idempotent; empties users/<id>
    assert not (tmp_path / "users" / OWNER_UUID).exists()


def test_listing_a_users_containers_sends_podman_every_label_filter():
    from podman.api import prepare_filters
    from podman.domain.containers import Container

    sent = []

    class FakeClient:
        class containers:
            @staticmethod
            def list(all, filters):
                sent.append(json.loads(prepare_filters(filters)))  # what reaches the Podman API
                # podman-py's own model, with what the libpod list endpoint returns (State is a string there).
                return [Container(attrs={"Id": "c1", "Names": ["hermes-x"], "State": "running",
                                         "Created": "2026-01-02T03:04:05Z",
                                         "Labels": {"io.hermes.multiusermgmt.owner": OWNER_UUID,
                                                    "io.hermes.multiusermgmt.container": CONTAINER_UUID}})]

        def close(self):
            pass

    settings = Settings(database_url="unused", jwt_secret="t" * 48, podman_url="unix:///tmp/test-podman.sock")
    runtime = PodmanRuntime(settings, client_factory=lambda host: FakeClient())
    [item] = runtime.list_containers("local", OWNER_UUID)
    assert (item.name, item.state) == ("hermes-x", "running")
    assert (item.owner_id, item.record, item.created) == (OWNER_UUID, CONTAINER_UUID, "2026-01-02T03:04:05Z")
    assert sent == [{"label": ["io.hermes.multiusermgmt.managed=true", f"io.hermes.multiusermgmt.owner={OWNER_UUID}"]}]


def test_ensure_and_remove_container_use_the_host_directory_through_a_helper_container(tmp_path):
    from agent_runtime import PREPARE_SCRIPT, REMOVE_SCRIPT, container_data_dir

    root = tmp_path / "data"
    events = []

    class Helper:
        def __init__(self, kwargs):
            self.kwargs = kwargs

        def start(self):
            events.append(("helper", self.kwargs["command"][0], self.kwargs["mounts"][0]["source"],
                           self.kwargs["environment"].get("HOME_UID")))

        def wait(self):
            return 0

        def logs(self, **kwargs):
            return iter([b""])

        def remove(self, force):
            events.append(("helper.remove",))

    class UserContainer:
        id = "cid"
        status = "created"

        def start(self):
            events.append(("container.start",))

    class FakeClient:
        class images:
            @staticmethod
            def pull(image, policy):
                pass

        class containers:
            @staticmethod
            def create(image, **kwargs):
                if "entrypoint" in kwargs:
                    assert kwargs["network_mode"] == "none" and kwargs["user"] == "0"
                    return Helper(kwargs)
                check_data_mounts(kwargs, data_dir)
                events.append(("container.create",))
                return UserContainer()

            @staticmethod
            def get(name):
                raise NotFound(name)

        def close(self):
            pass

    settings = Settings(database_url="unused", jwt_secret="t" * 48, agent_data_root=str(root))
    data_dir = container_data_dir(str(root), OWNER_UUID, CONTAINER_UUID)
    spec = ContainerSpec(CONTAINER_UUID, OWNER_UUID, "hermes-x", "img", data_dir=data_dir)
    runtime = PodmanRuntime(settings, client_factory=lambda host: FakeClient())
    assert runtime.ensure_container(spec) == "cid"
    assert root.is_dir() and oct(root.stat().st_mode & 0o777) == "0o700"  # the local root is created here
    assert events[0] == ("helper", PREPARE_SCRIPT, str(root), "10000")  # image mode: owned by the image's hermes
    assert events[2] == ("container.create",)
    assert events[3] == ("container.start",)

    events.clear()
    runtime.remove_container(spec)
    assert events == [("helper", REMOVE_SCRIPT, str(root), None), ("helper.remove",)]


def _probe_client(events, *, root_ok=True, hermes_output="Hermes Agent v0.23.5 (2026.9.24)\nUp to date", rootless=True):
    class Helper:
        def __init__(self, kwargs):
            self.kwargs = kwargs

        def start(self):
            events.append(self.kwargs)

        def wait(self):
            if self.kwargs["mounts"] and self.kwargs["mounts"][-1].get("target") == "/agent-data":
                return 0 if root_ok else 1
            return 0

        def logs(self, **kwargs):
            if self.kwargs.get("userns_mode") == "keep-id":
                return iter([hermes_output.encode()])
            return iter([b"" if root_ok else b"statfs: no such file or directory"])

        def remove(self, force):
            pass

    class FakeClient:
        @staticmethod
        def info():
            return {"version": {"Version": "4.9.3"}, "host": {"security": {"rootless": rootless}, "memTotal": 16 * 1024**3,
                                                              "cpus": 8, "cgroupManager": "systemd"}}

        class images:
            @staticmethod
            def pull(image, policy):
                events.append(("pull", image))

        class containers:
            @staticmethod
            def create(image, **kwargs):
                return Helper(kwargs)

        def close(self):
            pass

    return FakeClient


def test_probe_checks_podman_the_data_root_and_the_hermes_install_on_the_target_host(tmp_path, monkeypatch):
    from agent_runtime import PROBE_HERMES_SCRIPT
    from config import HostConfig

    install, _ = fake_host_install(tmp_path)
    node = HostConfig("node-2", "ssh://z@10.0.0.12/run/user/1001/podman/podman.sock", max_agents=4,
                      data_root="/srv/node2-data")
    settings = Settings(database_url="unused", jwt_secret="t" * 48, hermes_install=install, agent_hosts=(node,))
    events = []
    monkeypatch.setattr(PodmanRuntime, "_isolation", lambda *args, **kw: "")
    facts = PodmanRuntime(settings, client_factory=lambda host: _probe_client(events)()).probe("node-2")
    assert facts["podman"] == "4.9.3" and facts["mem_total"] == 16 * 1024**3 and facts["data_root"] == "/srv/node2-data"
    assert facts["hermes"] == "Hermes Agent v0.23.5 (2026.9.24)"
    root_check, hermes_check = events[1], events[2]
    assert root_check["mounts"] == [{"type": "bind", "source": "/srv/node2-data", "target": "/agent-data", "read_only": False}]
    assert hermes_check["userns_mode"] == "keep-id" and hermes_check["command"] == [PROBE_HERMES_SCRIPT]
    assert {m["source"] for m in hermes_check["mounts"]} == {m["source"] for m in install.mounts()}

    private = dataclasses.replace(settings, public_base_url="https://10.0.0.10/AgentService")
    with pytest.raises(RuntimeUnavailable, match="内网中继策略"):
        PodmanRuntime(private, client_factory=lambda host: _probe_client([])()).probe("node-2")

    with pytest.raises(RuntimeUnavailable, match="data root /srv/node2-data is missing"):
        PodmanRuntime(settings, client_factory=lambda host: _probe_client([], root_ok=False)()).probe("node-2")
    from podman.errors import ImageNotFound

    class NoImage(_probe_client([])):
        class images:
            @staticmethod
            def pull(image, policy):
                raise ImageNotFound("localhost/hermes-agent-base:24.04: image not known")

    local_image = dataclasses.replace(settings, agent_base_image="localhost/hermes-agent-base:24.04")
    with pytest.raises(RuntimeUnavailable, match="build it there: ./init.sh --role slave"):
        PodmanRuntime(local_image, client_factory=lambda host: NoImage()).probe("node-2")
    with pytest.raises(RuntimeUnavailable, match="not rootless"):
        PodmanRuntime(settings, client_factory=lambda host: _probe_client([], rootless=False)()).probe("node-2")


def test_probe_hermes_script_asks_only_for_the_version(tmp_path):
    from agent_runtime import PROBE_HERMES_SCRIPT

    install, _ = fake_host_install(tmp_path)
    log = tmp_path / "args.log"
    subprocess.run(["sh", "-c", PROBE_HERMES_SCRIPT], check=True,
                   env={**install.container_env(), "ARGS_LOG": str(log), "PATH": "/usr/bin:/bin"})
    assert log.read_text().endswith("|--version|")  # never an interactive `hermes` without arguments


def test_max_agents_suggestion_reserves_memory_for_the_host():
    import hosts

    assert hosts.parse_size("2g") == 2 * 1024**3 and hosts.parse_size("512M") == 512 * 1024**2
    assert hosts.parse_size("1.5g") == int(1.5 * 1024**3)
    assert hosts.suggest_max_agents(16 * 1024**3, "2g") == 7
    assert hosts.suggest_max_agents(2 * 1024**3, "2g") == 1  # always at least one


def test_add_host_creates_the_hosts_file_with_this_machine_first(tmp_path, monkeypatch, capsys, env):
    import hosts
    from config import ConfigError

    hosts_file = tmp_path / "hosts.json"
    monkeypatch.setenv("AGENT_HOSTS_FILE", str(hosts_file))
    probed = []

    def fake_probe(settings, host):
        probed.append(host.name)
        return {"podman": "4.9.3", "cgroup_manager": "systemd", "cpus": 4, "mem_total": 8 * 1024**3,
                "image": "img", "data_root": host.data_root or settings.agent_data_root, "hermes": None}

    monkeypatch.setattr(hosts, "probe_host", fake_probe)
    monkeypatch.setattr(hosts, "PodmanRuntime", lambda settings: env.runtime)
    from policy import Policy, publish
    publish(env.database_url, env.client.app.state.secret_box, Policy.model_validate(DEFAULTS))
    settings = Settings(database_url=env.database_url, jwt_secret="t" * 48, podman_url="unix:///run/user/1000/podman/podman.sock")
    url = "ssh://zhengc@10.0.0.12/run/user/1001/podman/podman.sock"
    assert hosts.add_host(settings, "node-2", url, max_agents=None, data_root="/home/zhengc/multiusermgmt_data",
                          identity=None, local_max_agents=None) == 0
    assert "TANGGOU_POLICY_VERSION=1" in env.runtime.policies["node-2"][1]
    document = json.loads(hosts_file.read_text())
    assert document == {"hosts": [
        {"name": "local", "podman_url": "unix:///run/user/1000/podman/podman.sock", "max_agents": 3},
        {"name": "node-2", "podman_url": url, "max_agents": 3, "data_root": "/home/zhengc/multiusermgmt_data"}]}
    assert probed == ["local", "node-2"]
    assert hosts.load_hosts_file(hosts_file)[1].data_root == "/home/zhengc/multiusermgmt_data"

    document["hosts"][1]["draining"] = True
    hosts.write_hosts_file(hosts_file, document)
    probed.clear()
    updated_url = url.replace("12/run", "12:2222/run")
    assert hosts.add_host(settings, "renamed", updated_url, max_agents=2, data_root=None,
                          identity=None, local_max_agents=None) == 0
    document["hosts"][1].update(podman_url=updated_url, max_agents=2)
    assert json.loads(hosts_file.read_text()) == document
    assert hosts.add_host(settings, "node-2", updated_url, max_agents=None, data_root="/srv/agents",
                          identity=None, local_max_agents=None) == 0
    document["hosts"][1]["data_root"] = "/srv/agents"
    assert json.loads(hosts_file.read_text()) == document
    assert probed == ["node-2", "node-2"]
    probed.clear()
    with pytest.raises(ConfigError, match="已被其他主机使用"):
        hosts.add_host(settings, "node-2", url.replace("12", "13"), max_agents=2, data_root=None, identity=None,
                       local_max_agents=None)
    with pytest.raises(ConfigError, match="absolute"):
        hosts.add_host(settings, "node-3", url.replace("12", "13"), max_agents=2, data_root="relative/dir",
                       identity=None, local_max_agents=None)
    with pytest.raises(ConfigError, match="ssh://user@host"):
        hosts.add_host(settings, "node-3", "ssh://10.0.0.13/x.sock", max_agents=2, data_root=None, identity=None,
                       local_max_agents=None)
    assert probed == []  # invalid entries never reach the network
    assert json.loads(hosts_file.read_text()) == document


def test_probe_hosts_fails_on_an_unreachable_slave_or_a_different_hermes_version(monkeypatch, capsys):
    import hosts
    from config import HostConfig

    versions = {"local": "Hermes Agent v0.23.5", "node-2": "Hermes Agent v0.23.5", "node-3": "Hermes Agent v0.22.0"}

    def fake_probe(settings, host):
        if host.name == "node-4":
            raise RuntimeUnavailable("cannot reach node-4")
        return {"podman": "4.9.3", "hermes": versions[host.name]}

    monkeypatch.setattr(hosts, "probe_host", fake_probe)
    url = "ssh://zhengc@10.0.0.{}/run/user/1000/podman/podman.sock"
    local = HostConfig("local", "unix:///run/user/1000/podman/podman.sock", max_agents=2)
    settings = Settings(database_url="unused", jwt_secret="t" * 48, podman_url=local.podman_url, agent_hosts=(
        local, HostConfig("node-2", url.format(12), max_agents=2)))
    assert hosts.probe_hosts(settings) == 0

    settings = dataclasses.replace(settings, agent_hosts=(
        *settings.agent_hosts, HostConfig("node-3", url.format(13), max_agents=2),
        HostConfig("node-4", url.format(14), max_agents=2)))
    capsys.readouterr()
    assert hosts.probe_hosts(settings) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[:2] == ["ok local: Podman 4.9.3，镜像已存在，数据目录可写, Hermes Agent v0.23.5",
                       "ok node-2: Podman 4.9.3，镜像已存在，数据目录可写, Hermes Agent v0.23.5"]
    assert out[2] == "FAILED node-3: Hermes Agent v0.22.0 与主机 local 的版本（Hermes Agent v0.23.5）不一致"
    assert out[3] == "FAILED node-4: cannot reach node-4"
