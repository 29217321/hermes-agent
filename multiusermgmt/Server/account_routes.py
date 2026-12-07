"""Account information: profile, balance, linked sign-in methods and the billing ledger.

Sign-in methods can be combined on one account: a WeChat / QQ identity can be linked to an
account (``/identities/{provider}/link`` → provider → ``sso.callback``), unlinked again as long
as another way to sign in remains, and an account created by WeChat / QQ can bind an email and
password after proving the mailbox with a code.
"""

from __future__ import annotations

import hmac
import uuid
from typing import Annotated

import psycopg
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request, Response
from psycopg_pool import AsyncConnectionPool
from starlette.concurrency import run_in_threadpool

from auth_routes import MAX_CODE_ATTEMPTS, create_verification
from config import Settings
from deps import CurrentUserDep, MailerDep, PoolDep, SettingsDep, api_error
from schemas import (AccountOut, BillingPage, BillingRecordOut, BindEmailIn, ConfirmEmailIn, IdentityOut,
                     LinkStartOut)
from security import hash_password, verification_code_digest
from sso import ProviderName, begin_authorization, build_providers

router = APIRouter(prefix="/api/account", tags=["account"])

_EMAIL_TAKEN = ("该邮箱已被另一个账户使用。如果那是你的账户，请用邮箱登录后，在“账户信息”中绑定微信或 QQ。")


@router.get("")
async def get_account(user: CurrentUserDep, pool: PoolDep) -> AccountOut:
    async with pool.connection() as conn:
        cur = await conn.execute(
            """SELECT u.id, u.email, u.email_verified_at, u.password_hash, u.display_name, u.created_at,
                      a.balance_cents, a.currency
                 FROM users u JOIN accounts a ON a.user_id = u.id WHERE u.id = %s""", (user.id,))
        row = await cur.fetchone()
        cur = await conn.execute(
            """SELECT id, provider, nickname, avatar_url, created_at, last_login_at FROM user_identities
                WHERE user_id = %s ORDER BY created_at""", (user.id,))
        identities = await cur.fetchall()
    return AccountOut(user_id=row["id"], email=row["email"], email_verified=row["email_verified_at"] is not None,
                      has_password=row["email_verified_at"] is not None and row["password_hash"] is not None,
                      display_name=row["display_name"], balance_cents=row["balance_cents"],
                      currency=row["currency"].strip(), created_at=row["created_at"],
                      identities=[IdentityOut(**identity) for identity in identities])


@router.post("/identities/{provider}/link")
async def link_identity(provider: ProviderName, request: Request, response: Response, user: CurrentUserDep,
                        settings: SettingsDep, pool: PoolDep) -> LinkStartOut:
    """Starts linking: the client navigates to ``authorize_url``; the callback returns to the account page."""
    if not build_providers(settings)[provider].enabled():
        raise api_error(409, "sso_disabled", "该登录方式尚未开通")
    url = await begin_authorization(pool, settings, provider, request.headers.get("user-agent", ""), response,
                                    link_user_id=user.id)
    return LinkStartOut(authorize_url=url)


@router.delete("/identities/{identity_id}", status_code=204)
async def unlink_identity(identity_id: int, user: CurrentUserDep, pool: PoolDep) -> None:
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            """SELECT email_verified_at IS NOT NULL AND password_hash IS NOT NULL AS has_password
                 FROM users WHERE id = %s FOR UPDATE""", (user.id,))
        has_password = (await cur.fetchone())["has_password"]
        cur = await conn.execute("SELECT id FROM user_identities WHERE user_id = %s", (user.id,))
        owned = [row["id"] for row in await cur.fetchall()]
        if identity_id not in owned:
            raise api_error(404, "identity_not_found", "该登录方式不存在")
        if not has_password and len(owned) == 1:
            raise api_error(409, "last_sign_in_method", "这是你唯一的登录方式，请先绑定邮箱或其他第三方账号再解绑")
        await conn.execute("DELETE FROM user_identities WHERE id = %s", (identity_id,))


@router.post("/email", status_code=202)
async def bind_email(payload: BindEmailIn, background: BackgroundTasks, user: CurrentUserDep,
                     settings: SettingsDep, pool: PoolDep, mailer: MailerDep) -> dict:
    """Sends a code to the address; ``/email/verify`` then sets the email and password on this account."""
    email = payload.email.lower()
    password_hash = await run_in_threadpool(hash_password, payload.password)
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute("SELECT email FROM users WHERE id = %s FOR UPDATE", (user.id,))
        if (await cur.fetchone())["email"] is not None:
            raise api_error(409, "email_already_bound", "该账户已绑定邮箱")
        cur = await conn.execute("SELECT status FROM users WHERE email = %s", (email,))
        other = await cur.fetchone()
        if other is not None and other["status"] != "pending":
            raise api_error(409, "email_taken", _EMAIL_TAKEN)
        code = await create_verification(conn, settings, user.id, password_hash, None, email=email)
    if code is None:
        raise api_error(429, "code_cooldown", "验证码发送过于频繁，请稍后再试",
                        headers={"Retry-After": str(settings.verification_resend_seconds)})
    background.add_task(mailer.send_verification_code, email, code)
    return {"email": email, "resend_after_seconds": settings.verification_resend_seconds}


@router.post("/email/verify")
async def confirm_email(payload: ConfirmEmailIn, user: CurrentUserDep, settings: SettingsDep,
                        pool: PoolDep) -> AccountOut:
    try:
        failure = await _bind_verified_email(payload.code, user.id, settings, pool)
    except psycopg.errors.UniqueViolation:  # the address was registered by someone else meanwhile
        failure = api_error(409, "email_taken", _EMAIL_TAKEN)
    if failure is not None:
        raise failure
    return await get_account(user, pool)


async def _bind_verified_email(code: str, user_id: uuid.UUID, settings: Settings,
                               pool: AsyncConnectionPool) -> HTTPException | None:
    """Binds the address the code was sent to; returns the error instead of raising, so the
    transaction still commits the counted failed attempt."""
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute("SELECT email FROM users WHERE id = %s FOR UPDATE", (user_id,))
        if (await cur.fetchone())["email"] is not None:
            return api_error(409, "email_already_bound", "该账户已绑定邮箱")
        cur = await conn.execute(
            """SELECT id, code_hash, password_hash, email FROM email_verifications
                WHERE user_id = %s AND email IS NOT NULL AND consumed_at IS NULL AND expires_at > now()
                  AND attempts < %s
                ORDER BY created_at DESC""", (user_id, MAX_CODE_ATTEMPTS))
        candidates = await cur.fetchall()
        digest = verification_code_digest(settings.jwt_secret, user_id, code)
        match = next((c for c in candidates if hmac.compare_digest(c["code_hash"], digest)), None)
        if match is None:
            if candidates:
                await conn.execute("UPDATE email_verifications SET attempts = attempts + 1 WHERE id = ANY(%s)",
                                   ([c["id"] for c in candidates],))
            return api_error(400, "invalid_code", "验证码不正确或已过期")
        cur = await conn.execute("SELECT id, status FROM users WHERE email = %s FOR UPDATE", (match["email"],))
        other = await cur.fetchone()
        if other is not None and other["status"] != "pending":
            return api_error(409, "email_taken", _EMAIL_TAKEN)
        if other is not None:
            # An unfinished registration of this address; this user just proved the mailbox is theirs.
            await conn.execute("DELETE FROM users WHERE id = %s", (other["id"],))
        await conn.execute(
            """UPDATE users SET email = %s, password_hash = %s, email_verified_at = now(),
                      failed_login_count = 0, locked_until = NULL, updated_at = now()
                WHERE id = %s""", (match["email"], match["password_hash"], user_id))
        await conn.execute(
            "UPDATE email_verifications SET consumed_at = now() WHERE user_id = %s AND consumed_at IS NULL",
            (user_id,))
    return None


@router.get("/billing")
async def get_billing(user: CurrentUserDep, pool: PoolDep,
                      limit: Annotated[int, Query(ge=1, le=100)] = 20,
                      before_id: Annotated[int | None, Query(ge=1)] = None) -> BillingPage:
    """Newest first; pass ``next_before_id`` back as ``before_id`` for the next page."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """SELECT id, kind, amount_cents, balance_after_cents, description, agent_id, created_at
                 FROM billing_records
                WHERE user_id = %s AND (%s::bigint IS NULL OR id < %s::bigint)
                ORDER BY id DESC LIMIT %s""", (user.id, before_id, before_id, limit + 1))
        rows = await cur.fetchall()
    page = rows[:limit]
    return BillingPage(items=[BillingRecordOut(**row) for row in page],
                       next_before_id=page[-1]["id"] if len(rows) > limit else None)
