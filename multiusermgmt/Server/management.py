"""ManagementConsole's separate loopback ASGI app, sharing the platform's pool and Podman runtime."""

import asyncio
import getpass
import logging
import os
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StrictBool

import agents_routes
import policy
import security
from agent_runtime import ProfileError, RuntimeUnavailable

ROOT = Path(__file__).resolve().parents[1]
COOKIE = "__Secure-tanggou-admin"
COOKIE_PATH = "/ManagementConsole/"
logger = logging.getLogger(__name__)


def bootstrap() -> None:
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        if conn.execute("SELECT 1 FROM admin_users WHERE username='Admin'").fetchone():
            print("Admin account ready")
            return
        if "--check" in sys.argv or not sys.stdin.isatty():
            sys.exit("Admin not initialized. Run ./init.sh in an interactive terminal.")
        password = getpass.getpass("    Initial password for Admin (at least 10 characters): ")
        if not 10 <= len(password) <= 256 or not password.strip():
            sys.exit("Admin password must contain 10–256 characters and cannot be blank.")
        if password != getpass.getpass("    Confirm Admin password: "):
            sys.exit("Passwords do not match.")
        conn.execute("INSERT INTO admin_users(username, password_hash) VALUES ('Admin', %s)",
                     (security.hash_password(password),))


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=256)


class ConsoleGrant(BaseModel):
    enabled: StrictBool


def create_console(platform: FastAPI) -> FastAPI:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    state = platform.state
    public = urlsplit(state.settings.public_base_url)
    origin = f"{public.scheme}://{public.netloc}"
    publishing = asyncio.Lock()

    @app.middleware("http")
    async def headers(request: Request, call_next):
        if request.method not in ("GET", "HEAD") and (
            request.headers.get("origin") != origin or request.headers.get("x-management") != "1"
        ):
            return JSONResponse({"detail": "请求来源无效"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api/") else "no-cache"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError):
        fields = [".".join(map(str, e["loc"][1:])) for e in exc.errors()]
        return JSONResponse({"detail": "参数不正确：" + "、".join(fields)}, status_code=422)

    def digest(request: Request) -> str:
        return security.token_digest(request.cookies.get(COOKIE, ""))

    async def admin(request: Request) -> str:
        async with state.pool.connection() as conn:
            row = await (await conn.execute(
                "SELECT username FROM admin_sessions WHERE digest=%s AND expires_at>now()",
                (digest(request),))).fetchone()
        if not row:
            raise HTTPException(401, "请先登录管理后台")
        return row["username"]

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    @app.post("/api/login")
    async def login(data: Login, request: Request, response: Response):
        async with state.pool.connection() as conn:
            row = await (await conn.execute(
                "SELECT *, locked_until>now() AS locked FROM admin_users WHERE username=%s FOR UPDATE",
                (data.username,))).fetchone()
            if row and row["locked"]:
                raise HTTPException(429, "登录失败次数过多，请稍后再试")
            encoded = row["password_hash"] if row else security.DUMMY_PASSWORD_HASH
            valid = await asyncio.to_thread(security.verify_password, data.password, encoded)
            if row and valid:
                token = security.new_opaque_token()
                await conn.execute("UPDATE admin_users SET failures=0, locked_until=NULL WHERE username=%s",
                                   (data.username,))
                await conn.execute("DELETE FROM admin_sessions WHERE expires_at<=now() OR digest=%s",
                                   (digest(request),))
                await conn.execute("INSERT INTO admin_sessions VALUES (%s,%s,now()+interval '8 hours')",
                                   (security.token_digest(token), data.username))
                response.set_cookie(COOKIE, token, max_age=28800, path=COOKIE_PATH,
                                    secure=True, httponly=True, samesite="strict")
                return {"username": data.username}
            if row:
                await conn.execute("""UPDATE admin_users SET failures=(failures+1) %% 5,
                    locked_until=CASE WHEN failures>=4 THEN now()+interval '15 minutes' END WHERE username=%s""",
                                   (data.username,))
        raise HTTPException(401, "用户名或密码错误")

    @app.post("/api/logout")
    async def logout(request: Request, response: Response):
        async with state.pool.connection() as conn:
            await conn.execute("DELETE FROM admin_sessions WHERE digest=%s", (digest(request),))
        response.delete_cookie(COOKIE, path=COOKIE_PATH, secure=True, httponly=True, samesite="strict")
        return {"logged_out": True}

    @app.get("/api/defaults")
    async def read(username: str = Depends(admin)):
        async with state.pool.connection() as conn:
            row = await (await conn.execute(policy.READ_POLICY)).fetchone()
        return {"username": username, "defaults": policy.unpack(row)}

    @app.get("/api/native-console")
    async def console_users(search: str = "", _: str = Depends(admin)):
        async with state.pool.connection() as conn:
            rows = await (await conn.execute(
                """SELECT u.id, u.display_name, u.email, c.id AS container, c.container_name,
                          g.user_id IS NOT NULL AS enabled
                   FROM users u LEFT JOIN native_console_grants g ON g.user_id=u.id
                   LEFT JOIN user_containers c ON c.user_id=u.id
                   WHERE (u.status='active' OR g.user_id IS NOT NULL)
                     AND strpos(lower(concat_ws(' ',u.id,u.email,u.display_name)),lower(%s::text))>0
                   ORDER BY enabled DESC, u.id LIMIT 100""", (search.strip(),))).fetchall()
        return {"items": rows}

    @app.put("/api/native-console/{user_id}")
    async def grant_console(user_id: uuid.UUID, data: ConsoleGrant, username: str = Depends(admin)):
        async with state.pool.connection() as conn:
            row = await (await conn.execute("SELECT status FROM users WHERE id=%s FOR UPDATE", (user_id,))).fetchone()
            if not row or (data.enabled and row["status"] != "active"):
                raise HTTPException(404, "用户不存在或未启用")
            if data.enabled:
                await conn.execute("""INSERT INTO native_console_grants(user_id,granted_by)
                                      VALUES (%s,%s) ON CONFLICT DO NOTHING""", (user_id, username))
            else:
                await conn.execute("DELETE FROM native_console_grants WHERE user_id=%s", (user_id,))
                agents = await (await conn.execute("SELECT id FROM agents WHERE user_id=%s", (user_id,))).fetchall()
        if not data.enabled:
            for agent in agents:
                await state.terminals.revoke_native(agent["id"])
        logger.info("Admin %s set native Console for %s: %s", username, user_id, data.enabled)
        return {"enabled": data.enabled}

    @app.get("/api/sync")
    async def sync_status(_: str = Depends(admin)):
        async with state.pool.connection() as conn:
            rows = await (await conn.execute("""
                SELECT COALESCE(d.config_version, 0) AS version, a.id, a.name, a.profile, a.status,
                       a.applied_config_version, a.config_sync_status, a.config_sync_at, a.config_sync_error
                FROM (SELECT 1) seed LEFT JOIN platform_defaults d ON d.singleton
                LEFT JOIN agents a ON a.status IN ('creating','running','paused')
                ORDER BY a.config_sync_status='failed' DESC, a.config_sync_status='pending' DESC, a.id
            """)).fetchall()
        version = rows[0]["version"]
        counts = {"applied": 0, "pending": 0, "failed": 0}
        items = []
        for row in rows:
            if row["id"] is not None:
                del row["version"]
                counts[row["config_sync_status"]] += 1
                items.append(row)
        return {"version": version, "counts": counts, "items": items}

    async def sync_outstanding(username: str):
        async with state.pool.connection() as conn:
            rows = await (await conn.execute("""SELECT id, user_id FROM agents WHERE status='running'
                                                 AND config_sync_status IN ('pending','failed')""")).fetchall()
        failed = applied = 0
        for row in rows:
            try:
                if await agents_routes.apply_running_profile(state.pool, state.runtime, state.secret_box,
                                                             row["user_id"], row["id"]):
                    applied += 1
            except (RuntimeUnavailable, ProfileError, ValueError):
                failed += 1
                logger.exception("Failed to publish defaults to agent %s", row["id"])
        logger.info("Admin %s synchronized profiles: applied=%d failed=%d", username, applied, failed)
        return {"applied": applied, "failed": failed}

    @app.post("/api/sync/retry")
    async def retry(username: str = Depends(admin)):
        if publishing.locked():
            raise HTTPException(409, "正在同步配置，请稍后再试")
        async with publishing:
            return await sync_outstanding(username)

    @app.put("/api/defaults")
    async def publish(data: policy.Policy, username: str = Depends(admin)):
        if data.default_model_id and public.scheme != "https":
            raise HTTPException(422, "模型转发需要 HTTPS 的 PUBLIC_BASE_URL")
        if publishing.locked():
            raise HTTPException(409, "正在同步配置，请稍后再试")
        async with publishing:
            try:
                await asyncio.to_thread(policy.publish, state.settings.database_url, state.secret_box, data)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            return await sync_outstanding(username)

    @app.post("/api/runtime/apply")
    async def apply_runtime(username: str = Depends(admin)):
        if publishing.locked():
            raise HTTPException(409, "正在同步配置，请稍后再试")
        async with publishing:
            async with state.pool.connection() as conn:
                users = await (await conn.execute("SELECT user_id FROM user_containers WHERE container_id IS NOT NULL")).fetchall()
            applied = failed = 0
            for user in users:
                async with agents_routes._user_guard(state.pool, user["user_id"]) as conn:
                    row = await (await conn.execute(agents_routes.AGENT_SELECT +
                        " WHERE a.user_id=%s AND a.status IN ('running','paused') LIMIT 1", (user["user_id"],))).fetchone()
                    if not row:
                        continue
                    try:
                        spec = agents_routes.container_spec(row, state.runtime)
                        await asyncio.to_thread(state.runtime.apply_resources, spec)
                        applied += 1
                    except RuntimeUnavailable:
                        logger.warning("Could not update resources of %s", row["container_name"])
                        failed += 1
            logger.info("Admin %s applied container resources: applied=%d failed=%d", username, applied, failed)
            return {"applied": applied, "failed": failed}

    app.mount("/icons", StaticFiles(directory=ROOT / "Client" / "icons"))
    app.mount("/", StaticFiles(directory=ROOT / "ManagementConsole", html=True))
    return app


if __name__ == "__main__":
    bootstrap()
