"""Signed-in sessions: a short-lived access JWT plus a refresh token kept in an HttpOnly cookie."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from fastapi import Request, Response
from psycopg import AsyncConnection

from config import Settings
from security import create_access_token, new_opaque_token, token_digest

REFRESH_COOKIE = "mum_refresh"
REFRESH_COOKIE_PATH = "/api/auth"


async def issue_session(conn: AsyncConnection, settings: Settings, request: Request,
                        user_id: uuid.UUID, auth_method: str) -> tuple[str, str]:
    """Open a session row; returns ``(access_token, refresh_token)``."""
    session_id = uuid.uuid4()
    refresh_token = new_opaque_token()
    expires_at = datetime.now(UTC) + timedelta(days=settings.refresh_token_ttl_days)
    await conn.execute(
        """INSERT INTO auth_sessions (id, user_id, refresh_token_hash, auth_method, user_agent, ip_address, expires_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (session_id, user_id, token_digest(refresh_token), auth_method,
         (request.headers.get("user-agent") or "")[:300], request.client.host if request.client else None, expires_at),
    )
    return create_access_token(settings.jwt_secret, user_id, session_id, settings.access_token_ttl_minutes), refresh_token


def token_body(settings: Settings, access_token: str, user: dict) -> dict:
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": settings.access_token_ttl_minutes * 60,
        "user": {"id": str(user["id"]), "email": user["email"], "display_name": user["display_name"]},
    }


def set_refresh_cookie(response: Response, settings: Settings, refresh_token: str) -> None:
    response.set_cookie(REFRESH_COOKIE, refresh_token, max_age=settings.refresh_token_ttl_days * 86400,
                        path=settings.base_path + REFRESH_COOKIE_PATH, httponly=True, secure=settings.cookie_secure,
                        samesite="strict")


def clear_refresh_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(REFRESH_COOKIE, path=settings.base_path + REFRESH_COOKIE_PATH, httponly=True,
                           secure=settings.cookie_secure, samesite="strict")
