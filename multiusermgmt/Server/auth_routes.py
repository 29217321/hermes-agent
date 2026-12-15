"""Email registration, verification, password login, token refresh and logout."""

from __future__ import annotations

import hmac
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

import psycopg
from fastapi import APIRouter, BackgroundTasks, Body, Cookie, Request, Response
from fastapi.responses import JSONResponse
from psycopg import AsyncConnection
from starlette.concurrency import run_in_threadpool

from billing import grant_signup_bonus, open_account
from config import Settings
from deps import MailerDep, PoolDep, SettingsDep, api_error
from schemas import LoginIn, RefreshIn, RegisterIn, ResendCodeIn, TokenOut, VerifyEmailIn
from security import (DUMMY_PASSWORD_HASH, create_access_token, hash_password, new_verification_code,
                      token_digest, verification_code_digest, verify_password)
from sessions import REFRESH_COOKIE, clear_refresh_cookie, issue_session, set_refresh_cookie, token_body
from sso import enabled_providers

router = APIRouter(prefix="/api/auth", tags=["auth"])

MAX_FAILED_LOGINS = 5
LOCKOUT = timedelta(minutes=15)
MAX_CODE_ATTEMPTS = 5

RefreshCookie = Annotated[str | None, Cookie(alias=REFRESH_COOKIE)]


def _now() -> datetime:
    return datetime.now(UTC)


def _require_fetch_header(request: Request) -> None:
    """Cookie-authenticated endpoints also need a header a cross-site form cannot send."""
    if request.headers.get("x-requested-with") != "fetch":
        raise api_error(403, "csrf_rejected", "请求来源不受信任")


async def create_verification(conn: AsyncConnection, settings: Settings, user_id: uuid.UUID,
                              password_hash: str, display_name: str | None, email: str | None = None) -> str | None:
    """A new code, or None while the previous one is inside the resend cooldown.

    ``email`` is set only when a signed-in user binds an address (registration codes leave it NULL).
    """
    cutoff = _now() - timedelta(seconds=settings.verification_resend_seconds)
    cur = await conn.execute(
        "SELECT 1 FROM email_verifications WHERE user_id = %s AND consumed_at IS NULL AND created_at > %s LIMIT 1",
        (user_id, cutoff),
    )
    if await cur.fetchone() is not None:
        return None
    code = new_verification_code()
    await conn.execute(
        """INSERT INTO email_verifications (user_id, code_hash, password_hash, display_name, email, expires_at)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (user_id, verification_code_digest(settings.jwt_secret, user_id, code), password_hash, display_name, email,
         _now() + timedelta(minutes=settings.verification_code_ttl_minutes)),
    )
    return code


@router.get("/providers")
async def providers(settings: SettingsDep) -> dict[str, bool]:
    """Which sign-in methods the login page should offer."""
    return {"email": True, **enabled_providers(settings)}


@router.post("/register", status_code=202)
async def register(payload: RegisterIn, background: BackgroundTasks, settings: SettingsDep,
                   pool: PoolDep, mailer: MailerDep) -> dict:
    email = payload.email.lower()
    display_name = (payload.display_name or "").strip() or email.split("@", 1)[0][:64]
    password_hash = await run_in_threadpool(hash_password, payload.password)
    try:
        async with pool.connection() as conn, conn.transaction():
            cur = await conn.execute("SELECT id, status FROM users WHERE email = %s FOR UPDATE", (email,))
            row = await cur.fetchone()
            if row is not None and row["status"] != "pending":
                raise api_error(409, "email_taken", "该邮箱已注册，请直接登录")
            if row is None:
                cur = await conn.execute(
                    "INSERT INTO users (email, display_name) VALUES (%s, %s) RETURNING id", (email, display_name))
                user_id = (await cur.fetchone())["id"]
                await open_account(conn, settings, user_id)
            else:
                user_id = row["id"]
            code = await create_verification(conn, settings, user_id, password_hash, display_name)
    except psycopg.errors.UniqueViolation:
        raise api_error(409, "email_taken", "该邮箱已注册，请直接登录") from None
    if code is not None:
        background.add_task(mailer.send_verification_code, email, code)
    return {"email": email, "verification_required": True,
            "resend_after_seconds": settings.verification_resend_seconds}


@router.post("/resend-code", status_code=202)
async def resend_code(payload: ResendCodeIn, background: BackgroundTasks, settings: SettingsDep,
                      pool: PoolDep, mailer: MailerDep) -> dict:
    """Same answer whether or not the address exists, so this cannot probe for accounts."""
    email = payload.email.lower()
    code = None
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute("SELECT id FROM users WHERE email = %s AND status = 'pending' FOR UPDATE", (email,))
        user = await cur.fetchone()
        if user is not None:
            cur = await conn.execute(
                """SELECT password_hash, display_name FROM email_verifications
                    WHERE user_id = %s ORDER BY created_at DESC LIMIT 1""", (user["id"],))
            latest = await cur.fetchone()
            if latest is not None:
                code = await create_verification(conn, settings, user["id"], latest["password_hash"],
                                                  latest["display_name"])
    if code is not None:
        background.add_task(mailer.send_verification_code, email, code)
    return {"resend_after_seconds": settings.verification_resend_seconds}


@router.post("/verify-email", response_model=TokenOut, response_model_exclude_unset=True)
async def verify_email(payload: VerifyEmailIn, request: Request, response: Response,
                       settings: SettingsDep, pool: PoolDep) -> TokenOut:
    email = payload.email.lower()
    failure = api_error(400, "invalid_code", "验证码或密码不正确，或验证码已过期")
    result = None
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute("SELECT id, status FROM users WHERE email = %s FOR UPDATE", (email,))
        user = await cur.fetchone()
        if user is not None and user["status"] != "pending":
            failure = api_error(409, "already_verified", "该邮箱已完成验证，请直接登录")
        elif user is not None:
            cur = await conn.execute(
                """SELECT id, code_hash, password_hash, display_name FROM email_verifications
                    WHERE user_id = %s AND consumed_at IS NULL AND expires_at > now() AND attempts < %s
                    ORDER BY created_at DESC""", (user["id"], MAX_CODE_ATTEMPTS))
            candidates = await cur.fetchall()
            digest = verification_code_digest(settings.jwt_secret, user["id"], payload.code)
            match = next((c for c in candidates if hmac.compare_digest(c["code_hash"], digest)), None)
            if match is not None and await run_in_threadpool(verify_password, payload.password, match["password_hash"]):
                cur = await conn.execute(
                    """UPDATE users SET status = 'active', password_hash = %s,
                              display_name = coalesce(%s, display_name), email_verified_at = now(), updated_at = now()
                        WHERE id = %s RETURNING id, email, display_name""",
                    (match["password_hash"], match["display_name"], user["id"]))
                activated = await cur.fetchone()
                await conn.execute(
                    "UPDATE email_verifications SET consumed_at = now() WHERE user_id = %s AND consumed_at IS NULL",
                    (user["id"],))
                await grant_signup_bonus(conn, settings, user["id"])
                access, refresh = await issue_session(conn, settings, request, user["id"], "password")
                result = (token_body(settings, access, activated), refresh)
            elif candidates:
                # Committed with the transaction: wrong guesses must count even though the request fails.
                await conn.execute("UPDATE email_verifications SET attempts = attempts + 1 WHERE id = ANY(%s)",
                                   ([c["id"] for c in candidates],))
    if result is None:
        raise failure
    set_refresh_cookie(response, settings, result[1])
    return TokenOut.model_validate(result[0])


@router.post("/login", response_model=TokenOut, response_model_exclude_unset=True)
async def login(payload: LoginIn, request: Request, response: Response,
                settings: SettingsDep, pool: PoolDep) -> TokenOut:
    email = payload.email.lower()
    failure = api_error(401, "invalid_credentials", "邮箱或密码不正确")
    result = None
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            """SELECT id, email, display_name, status, password_hash, failed_login_count, locked_until
                 FROM users WHERE email = %s FOR UPDATE""", (email,))
        user = await cur.fetchone()
        if user is None:
            await run_in_threadpool(verify_password, payload.password, DUMMY_PASSWORD_HASH)
        elif user["locked_until"] is not None and user["locked_until"] > _now():
            failure = api_error(429, "account_locked", "登录失败次数过多，请 15 分钟后再试")
        elif user["status"] == "pending":
            failure = api_error(403, "email_not_verified", "邮箱尚未验证，请先输入邮件中的验证码")
        elif user["status"] == "disabled":
            failure = api_error(403, "account_disabled", "该账户已被停用")
        elif not await run_in_threadpool(verify_password, payload.password, user["password_hash"]):
            failed = user["failed_login_count"] + 1
            locked_until = _now() + LOCKOUT if failed >= MAX_FAILED_LOGINS else None
            await conn.execute(
                "UPDATE users SET failed_login_count = %s, locked_until = %s, updated_at = now() WHERE id = %s",
                (0 if locked_until else failed, locked_until, user["id"]))
        else:
            await conn.execute(
                "UPDATE users SET failed_login_count = 0, locked_until = NULL, updated_at = now() WHERE id = %s",
                (user["id"],))
            access, refresh = await issue_session(conn, settings, request, user["id"], "password")
            result = (token_body(settings, access, user), refresh)
    if result is None:
        raise failure
    if payload.client == "desktop":
        return TokenOut.model_validate({**result[0], "refresh_token": result[1],
                                        "refresh_expires_in": settings.refresh_token_ttl_days * 86400})
    set_refresh_cookie(response, settings, result[1])
    return TokenOut.model_validate(result[0])


def _refresh_token(request: Request, body: RefreshIn | None, cookie: str | None) -> str | None:
    """A desktop client's token from the body, else the web page's cookie. Only the cookie, which the
    browser attaches by itself, needs the anti-CSRF header."""
    if body is not None:
        return body.refresh_token
    _require_fetch_header(request)
    return cookie


@router.post("/refresh", response_model=TokenOut, response_model_exclude_unset=True)
async def refresh(request: Request, settings: SettingsDep, pool: PoolDep, refresh_token: RefreshCookie = None,
                  body: Annotated[RefreshIn | None, Body()] = None):
    """A new access token for the session of the refresh token: the HttpOnly cookie (web page: reload, expiry,
    SSO return) or ``{"refresh_token"}`` in the body (desktop client). The refresh token itself stays valid."""
    refresh_token = _refresh_token(request, body, refresh_token)
    row = None
    if refresh_token:
        async with pool.connection() as conn:
            cur = await conn.execute(
                """UPDATE auth_sessions s SET last_used_at = now()
                     FROM users u
                    WHERE u.id = s.user_id AND s.refresh_token_hash = %s AND s.revoked_at IS NULL
                      AND s.expires_at > now() AND u.status = 'active'
                RETURNING s.id AS session_id, u.id, u.email, u.display_name""",
                (token_digest(refresh_token),))
            row = await cur.fetchone()
    if row is None:
        failure = JSONResponse(status_code=401, content={"detail": {"code": "no_session", "message": "请先登录"}})
        clear_refresh_cookie(failure, settings)
        return failure
    access = create_access_token(settings.jwt_secret, row["id"], row["session_id"], settings.access_token_ttl_minutes)
    return TokenOut.model_validate(token_body(settings, access, row))


@router.post("/logout", status_code=204)
async def logout(request: Request, settings: SettingsDep, pool: PoolDep, refresh_token: RefreshCookie = None,
                 body: Annotated[RefreshIn | None, Body()] = None) -> Response:
    """Ends the session of the refresh token (cookie or desktop body); its access tokens stop working."""
    refresh_token = _refresh_token(request, body, refresh_token)
    if refresh_token:
        async with pool.connection() as conn:
            await conn.execute(
                "UPDATE auth_sessions SET revoked_at = now() WHERE refresh_token_hash = %s AND revoked_at IS NULL",
                (token_digest(refresh_token),))
    response = Response(status_code=204)
    clear_refresh_cookie(response, settings)
    return response
