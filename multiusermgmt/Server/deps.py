"""Shared request dependencies: app state accessors and the signed-in user."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Annotated

import httpx
import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg_pool import AsyncConnectionPool

from agent_runtime import AgentRuntime
from config import Settings
from mailer import Mailer
from placement import HostHealth
from secretbox import SecretBox
from security import decode_access_token
from terminal_sessions import TerminalManager


def api_error(status_code: int, code: str, message: str, *, headers: dict[str, str] | None = None) -> HTTPException:
    """Every API error body is ``{"detail": {"code": ..., "message": ...}}``; ``message`` is shown to the user."""
    return HTTPException(status_code=status_code, detail={"code": code, "message": message}, headers=headers)


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_pool(request: Request) -> AsyncConnectionPool:
    return request.app.state.pool


def get_runtime(request: Request) -> AgentRuntime:
    return request.app.state.runtime


def get_http(request: Request) -> httpx.AsyncClient:
    return request.app.state.http


def get_mailer(request: Request) -> Mailer:
    return request.app.state.mailer


def get_secret_box(request: Request) -> SecretBox:
    return request.app.state.secret_box


def get_host_health(request: Request) -> HostHealth:
    return request.app.state.host_health


def get_terminals(request: Request) -> TerminalManager:
    return request.app.state.terminals


SettingsDep = Annotated[Settings, Depends(get_settings)]
PoolDep = Annotated[AsyncConnectionPool, Depends(get_pool)]
RuntimeDep = Annotated[AgentRuntime, Depends(get_runtime)]
HttpDep = Annotated[httpx.AsyncClient, Depends(get_http)]
MailerDep = Annotated[Mailer, Depends(get_mailer)]
SecretBoxDep = Annotated[SecretBox, Depends(get_secret_box)]
HostHealthDep = Annotated[HostHealth, Depends(get_host_health)]
TerminalsDep = Annotated[TerminalManager, Depends(get_terminals)]


@dataclass(frozen=True)
class CurrentUser:
    id: uuid.UUID
    session_id: uuid.UUID
    email: str | None
    display_name: str


_bearer = HTTPBearer(auto_error=False)


async def get_current_user(
    settings: SettingsDep,
    pool: PoolDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> CurrentUser:
    """A valid access token whose session is still open and whose user is active."""
    unauthorized = api_error(401, "unauthorized", "登录已失效，请重新登录", headers={"WWW-Authenticate": "Bearer"})
    if credentials is None:
        raise unauthorized
    try:
        user_id, session_id = decode_access_token(settings.jwt_secret, credentials.credentials)
    except (jwt.PyJWTError, ValueError):
        raise unauthorized from None
    async with pool.connection() as conn:
        cur = await conn.execute(
            """SELECT u.id, u.email, u.display_name
                 FROM auth_sessions s JOIN users u ON u.id = s.user_id
                WHERE s.id = %s AND s.user_id = %s AND s.revoked_at IS NULL
                  AND s.expires_at > now() AND u.status = 'active'""",
            (session_id, user_id),
        )
        row = await cur.fetchone()
    if row is None:
        raise unauthorized
    return CurrentUser(row["id"], session_id, row["email"], row["display_name"])


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]
