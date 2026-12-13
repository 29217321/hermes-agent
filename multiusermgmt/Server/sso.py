"""WeChat and QQ sign-in (OAuth 2.0 authorization-code flow).

``/api/auth/sso/{provider}/start`` sends the browser to the provider with a single-use ``state``
that is stored hashed in the database and echoed in a short-lived cookie (login-CSRF protection).
``/callback`` exchanges the code for the provider's access token, reads the user's openid /
unionid and profile, finds or creates the local user, opens a session, and redirects to the
client with the refresh cookie set. The provider's access token is used only during the callback
and is not stored: the platform identifies users by openid / unionid and issues its own session.

A signed-in user can also link a provider to their account (``account_routes.link_identity``):
the state row then carries ``link_user_id`` and the callback attaches the identity to that user
instead of signing in.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Protocol
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Cookie, Request, Response
from fastapi.responses import RedirectResponse
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from billing import grant_signup_bonus, open_account
from config import Settings
from deps import HttpDep, PoolDep, SettingsDep
from security import token_digest
from sessions import issue_session, set_refresh_cookie

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth/sso", tags=["sso"])

STATE_COOKIE = "mum_sso_state"
STATE_COOKIE_PATH = "/api/auth/sso"
STATE_TTL = timedelta(minutes=10)
ProviderName = Literal["wechat", "qq"]
_MOBILE_HINTS = ("mobile", "android", "iphone", "ipad")


class SsoError(Exception):
    """Ends the flow; ``code`` is passed to the client login page as ``sso_error``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SsoProfile:
    subject: str
    openid: str
    union_id: str | None
    nickname: str | None
    avatar_url: str | None
    # Subjects this person was stored under before the provider started returning a unionid
    # (e.g. the app was bound to the Open Platform later), so they keep their account.
    aliases: tuple[str, ...] = ()


class Provider(Protocol):
    def enabled(self) -> bool: ...
    def choose_variant(self, user_agent: str) -> str: ...
    def authorize_url(self, variant: str, state: str, redirect_uri: str) -> str: ...
    async def fetch_profile(self, http: httpx.AsyncClient, variant: str, code: str, redirect_uri: str) -> SsoProfile: ...


async def _get_json(http: httpx.AsyncClient, url: str, params: dict[str, str]) -> dict:
    """Provider JSON (WeChat answers with text/plain, so the content type is not trusted)."""
    try:
        response = await http.get(url, params=params)
    except httpx.HTTPError:
        logger.warning("SSO request to %s failed", url, exc_info=True)
        raise SsoError("provider_unreachable") from None
    try:
        data = json.loads(response.text)
    except ValueError:
        raise SsoError("provider_bad_response") from None
    if not isinstance(data, dict):
        raise SsoError("provider_bad_response")
    return data


class WeChatProvider:
    """``web``: Open Platform website app (QR code). ``mp``: Official Account page auth inside WeChat."""

    def __init__(self, settings: Settings) -> None:
        self._apps = {"web": (settings.wechat_app_id, settings.wechat_app_secret),
                      "mp": (settings.wechat_mp_app_id, settings.wechat_mp_app_secret)}

    def _configured(self, variant: str) -> bool:
        return all(self._apps[variant])

    def enabled(self) -> bool:
        return self._configured("web") or self._configured("mp")

    def choose_variant(self, user_agent: str) -> str:
        if "micromessenger" in user_agent.lower() and self._configured("mp"):
            return "mp"
        return "web" if self._configured("web") else "mp"

    def authorize_url(self, variant: str, state: str, redirect_uri: str) -> str:
        base, scope = (("https://open.weixin.qq.com/connect/qrconnect", "snsapi_login") if variant == "web"
                       else ("https://open.weixin.qq.com/connect/oauth2/authorize", "snsapi_userinfo"))
        query = urlencode({"appid": self._apps[variant][0], "redirect_uri": redirect_uri,
                           "response_type": "code", "scope": scope, "state": state})
        return f"{base}?{query}#wechat_redirect"

    async def fetch_profile(self, http: httpx.AsyncClient, variant: str, code: str, redirect_uri: str) -> SsoProfile:
        app_id, secret = self._apps[variant]
        token = await _get_json(http, "https://api.weixin.qq.com/sns/oauth2/access_token",
                                {"appid": app_id, "secret": secret, "code": code, "grant_type": "authorization_code"})
        if token.get("errcode") or not token.get("access_token") or not token.get("openid"):
            logger.warning("WeChat token exchange refused: %s", token.get("errcode"))
            raise SsoError("provider_token_failed")
        info = await _get_json(http, "https://api.weixin.qq.com/sns/userinfo",
                               {"access_token": token["access_token"], "openid": token["openid"], "lang": "zh_CN"})
        if info.get("errcode"):
            raise SsoError("provider_profile_failed")
        union_id = info.get("unionid") or token.get("unionid")
        app_subject = f"{app_id}:{token['openid']}"
        return SsoProfile(subject=f"union:{union_id}" if union_id else app_subject,
                          openid=token["openid"], union_id=union_id,
                          nickname=info.get("nickname"), avatar_url=info.get("headimgurl"),
                          aliases=(app_subject,) if union_id else ())


class QQProvider:
    """QQ Connect (graph.qq.com); ``mobile`` asks QQ for its touch-friendly login page."""

    def __init__(self, settings: Settings) -> None:
        self._app_id, self._app_key = settings.qq_app_id, settings.qq_app_key

    def enabled(self) -> bool:
        return bool(self._app_id and self._app_key)

    def choose_variant(self, user_agent: str) -> str:
        return "mobile" if any(hint in user_agent.lower() for hint in _MOBILE_HINTS) else "web"

    def authorize_url(self, variant: str, state: str, redirect_uri: str) -> str:
        params = {"response_type": "code", "client_id": self._app_id, "redirect_uri": redirect_uri,
                  "state": state, "scope": "get_user_info"}
        if variant == "mobile":
            params["display"] = "mobile"
        return f"https://graph.qq.com/oauth2.0/authorize?{urlencode(params)}"

    async def fetch_profile(self, http: httpx.AsyncClient, variant: str, code: str, redirect_uri: str) -> SsoProfile:
        token = await _get_json(http, "https://graph.qq.com/oauth2.0/token",
                                {"grant_type": "authorization_code", "client_id": self._app_id,
                                 "client_secret": self._app_key, "code": code, "redirect_uri": redirect_uri,
                                 "fmt": "json"})
        if token.get("error") or not token.get("access_token"):
            logger.warning("QQ token exchange refused: %s", token.get("error"))
            raise SsoError("provider_token_failed")
        me = await _get_json(http, "https://graph.qq.com/oauth2.0/me",
                             {"access_token": token["access_token"], "unionid": "1", "fmt": "json"})
        # The token must have been issued to this app, not replayed from another one.
        if me.get("error") or not me.get("openid") or str(me.get("client_id")) != self._app_id:
            raise SsoError("provider_token_failed")
        info = await _get_json(http, "https://graph.qq.com/user/get_user_info",
                               {"access_token": token["access_token"], "oauth_consumer_key": self._app_id,
                                "openid": me["openid"]})
        if info.get("ret", 0) != 0:
            raise SsoError("provider_profile_failed")
        union_id = me.get("unionid")
        return SsoProfile(subject=f"union:{union_id}" if union_id else me["openid"], openid=me["openid"],
                          union_id=union_id, nickname=info.get("nickname"),
                          avatar_url=info.get("figureurl_qq_2") or info.get("figureurl_qq_1"),
                          aliases=(me["openid"],) if union_id else ())


def build_providers(settings: Settings) -> dict[str, Provider]:
    return {"wechat": WeChatProvider(settings), "qq": QQProvider(settings)}


def enabled_providers(settings: Settings) -> dict[str, bool]:
    return {name: provider.enabled() for name, provider in build_providers(settings).items()}


def _callback_url(settings: Settings, provider: str) -> str:
    return f"{settings.public_base_url}/api/auth/sso/{provider}/callback"


def _to_client(settings: Settings, fragment: str) -> RedirectResponse:
    response = RedirectResponse(f"{settings.base_path}/#{fragment}", status_code=302)
    response.delete_cookie(STATE_COOKIE, path=settings.base_path + STATE_COOKIE_PATH)
    return response


async def begin_authorization(pool: AsyncConnectionPool, settings: Settings, provider: str, user_agent: str,
                              response: Response, link_user_id: uuid.UUID | None = None) -> str:
    """Store a fresh state, set its browser cookie on ``response`` and return the provider's authorize URL."""
    impl = build_providers(settings)[provider]
    state = secrets.token_hex(24)  # WeChat accepts only [A-Za-z0-9] in state
    variant = impl.choose_variant(user_agent)
    async with pool.connection() as conn:
        await conn.execute("DELETE FROM oauth_states WHERE expires_at < now()")
        await conn.execute(
            """INSERT INTO oauth_states (state_hash, provider, variant, link_user_id, expires_at)
               VALUES (%s, %s, %s, %s, %s)""",
            (token_digest(state), provider, variant, link_user_id, datetime.now(UTC) + STATE_TTL))
    # Lax, not Strict: the provider's redirect back is a cross-site top-level navigation.
    response.set_cookie(STATE_COOKIE, state, max_age=int(STATE_TTL.total_seconds()),
                        path=settings.base_path + STATE_COOKIE_PATH,
                        httponly=True, secure=settings.cookie_secure, samesite="lax")
    return impl.authorize_url(variant, state, _callback_url(settings, provider))


async def _claim_identity(conn: AsyncConnection, provider: str, profile: SsoProfile) -> dict | None:
    """This person's identity row and its user (moving an alias row to the current subject), or None."""
    # Serialises two simultaneous first logins (or a login and a link) of the same person.
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"sso:{provider}:{profile.openid}",))
    cur = await conn.execute(
        """SELECT i.id, i.subject, u.id AS user_id, u.status FROM user_identities i JOIN users u ON u.id = i.user_id
            WHERE i.provider = %s AND i.subject = ANY(%s)
            ORDER BY i.subject = %s DESC LIMIT 1""",
        (provider, [profile.subject, *profile.aliases], profile.subject))
    identity = await cur.fetchone()
    if identity is not None:
        await conn.execute(
            """UPDATE user_identities SET subject = %s, openid = %s, union_id = coalesce(%s, union_id),
                      nickname = %s, avatar_url = %s, last_login_at = now()
                WHERE id = %s""",
            (profile.subject, profile.openid, profile.union_id, profile.nickname, profile.avatar_url, identity["id"]))
    return identity


async def _insert_identity(conn: AsyncConnection, user_id: uuid.UUID, provider: str, profile: SsoProfile) -> None:
    await conn.execute(
        """INSERT INTO user_identities (user_id, provider, subject, openid, union_id, nickname, avatar_url)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (user_id, provider, profile.subject, profile.openid, profile.union_id, profile.nickname, profile.avatar_url))


async def _find_or_create_user(conn: AsyncConnection, settings: Settings, provider: str, profile: SsoProfile) -> dict:
    identity = await _claim_identity(conn, provider, profile)
    if identity is not None:
        return {"id": identity["user_id"], "status": identity["status"]}
    display_name = (profile.nickname or "").strip()[:64] or ("微信用户" if provider == "wechat" else "QQ用户")
    cur = await conn.execute(
        "INSERT INTO users (display_name, status) VALUES (%s, 'active') RETURNING id, status", (display_name,))
    user = await cur.fetchone()
    await open_account(conn, settings, user["id"])
    await _insert_identity(conn, user["id"], provider, profile)
    await grant_signup_bonus(conn, settings, user["id"])
    return user


async def _link_identity(conn: AsyncConnection, user_id: uuid.UUID, provider: str, profile: SsoProfile) -> None:
    cur = await conn.execute("SELECT status FROM users WHERE id = %s FOR UPDATE", (user_id,))
    user = await cur.fetchone()
    if user is None or user["status"] != "active":
        raise SsoError("account_disabled")
    identity = await _claim_identity(conn, provider, profile)
    if identity is None:
        await _insert_identity(conn, user_id, provider, profile)
    elif identity["user_id"] != user_id:
        # Moving it would strand the other account (its agents and balance); the user decides.
        raise SsoError("identity_in_use")


@router.get("/{provider}/start")
async def start(provider: ProviderName, request: Request, settings: SettingsDep, pool: PoolDep) -> RedirectResponse:
    if not build_providers(settings)[provider].enabled():
        return _to_client(settings, "/login?sso_error=sso_disabled")
    response = RedirectResponse("/", status_code=302)
    response.headers["location"] = await begin_authorization(
        pool, settings, provider, request.headers.get("user-agent", ""), response)
    return response


@router.get("/{provider}/callback")
async def callback(
    provider: ProviderName,
    request: Request,
    settings: SettingsDep,
    pool: PoolDep,
    http: HttpDep,
    code: str | None = None,
    state: str | None = None,
    state_cookie: Annotated[str | None, Cookie(alias=STATE_COOKIE)] = None,
) -> RedirectResponse:
    try:
        if not code or not state:
            raise SsoError("sso_cancelled")
        if not state_cookie or not hmac.compare_digest(state_cookie, state):
            raise SsoError("state_invalid")
        async with pool.connection() as conn:
            cur = await conn.execute(
                """DELETE FROM oauth_states WHERE state_hash = %s AND provider = %s
                   RETURNING variant, link_user_id, expires_at""",
                (token_digest(state), provider))
            pending = await cur.fetchone()
        if pending is None or pending["expires_at"] < datetime.now(UTC):
            raise SsoError("state_invalid")
    except SsoError as exc:
        return _to_client(settings, f"/login?sso_error={exc.code}")
    link_user_id = pending["link_user_id"]
    try:
        impl = build_providers(settings)[provider]
        if not impl.enabled():
            raise SsoError("sso_disabled")
        profile = await impl.fetch_profile(http, pending["variant"], code, _callback_url(settings, provider))
        async with pool.connection() as conn, conn.transaction():
            if link_user_id is not None:
                await _link_identity(conn, link_user_id, provider, profile)
            else:
                user = await _find_or_create_user(conn, settings, provider, profile)
                if user["status"] != "active":
                    raise SsoError("account_disabled")
                _, refresh_token = await issue_session(conn, settings, request, user["id"], provider)
    except SsoError as exc:
        page = "/app/account" if link_user_id is not None else "/login"
        return _to_client(settings, f"{page}?sso_error={exc.code}")
    if link_user_id is not None:
        # The browser's existing session (refresh cookie) is kept; nothing new is issued.
        return _to_client(settings, f"/app/account?linked={provider}")
    response = _to_client(settings, "/app/agents")
    set_refresh_cookie(response, settings, refresh_token)
    return response
