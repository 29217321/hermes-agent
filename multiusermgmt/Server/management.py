"""ManagementConsole's loopback-only routes and interactive Admin bootstrap."""

import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import agent_settings
import agents_routes
import nodes
import policy
import security
from agent_runtime import ProfileError, RuntimeUnavailable
from masked_input import masked_input

ROOT = Path(__file__).resolve().parents[1]
COOKIE = "__Secure-tanggou-admin"
COOKIE_PATH = "/ManagementConsole/"
logger = logging.getLogger(__name__)


def bootstrap() -> None:
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        if conn.execute("SELECT 1 FROM admin_users WHERE username='Admin'").fetchone():
            return
        if "--check" in sys.argv:
            sys.exit(3)
        if not sys.stdin.isatty():
            sys.exit("管理员账号尚未初始化，请在交互终端运行 ./init.sh。")
        conn.rollback()
        password = masked_input("    Admin 初始密码（10–256 个字符，以 * 显示）：")
        if not 10 <= len(password) <= 256 or not password.strip():
            sys.exit("管理员密码应为 10–256 个字符，不能全为空白。")
        if password != masked_input("    再次输入 Admin 密码（以 * 显示）："):
            sys.exit("两次输入的密码不一致。")
        conn.execute("INSERT INTO admin_users(username, password_hash) VALUES ('Admin', %s)",
                     (security.hash_password(password),))


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=256)


def configure_console(app: FastAPI) -> None:
    state = app.state
    public = urlsplit(state.settings.public_base_url)
    origin = f"{public.scheme}://{public.netloc}"
    publishing = asyncio.Lock()
    scanning = asyncio.Lock()
    timezones = agent_settings.timezone_choices()
    catalog_cache = None
    expires = 0.0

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

    async def catalog():
        nonlocal catalog_cache, expires
        async with scanning:
            if catalog_cache is not None and time.monotonic() < expires:
                return catalog_cache
            tools: dict[str, list[str]] = {}
            skills = {}
            async def scan(name: str):
                try:
                    return await asyncio.to_thread(state.runtime.catalog, name)
                except RuntimeUnavailable:
                    logger.warning("Hermes catalog failed on %s", name, exc_info=True)
                    raise HTTPException(503, f"无法读取节点 {name} 的 Hermes 清单，请检查节点后重试") from None

            for available, installed in await asyncio.gather(*(scan(h.name) for h in state.settings.hosts())):
                for key, names in available.items():
                    tools[key] = sorted(set(tools.get(key, [])).union(names))
                skills.update(installed)
            skills["tanggou-connectors"] = "tanggou"
            catalog_cache = {"toolsets": tools, "skills": skills, "essential": sorted(policy.ESSENTIAL_SKILLS)}
            expires = time.monotonic() + 60
            return catalog_cache

    @app.get("/api/catalog")
    async def read_catalog(_: str = Depends(admin)):
        return await catalog()

    @app.get("/api/defaults")
    async def read(username: str = Depends(admin)):
        async with state.pool.connection() as conn:
            row = await (await conn.execute(policy.READ_POLICY)).fetchone()
        return {"username": username, "defaults": policy.unpack(row), "timezones": timezones}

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
        failed_hosts = await asyncio.to_thread(policy.sync_hosts, state.settings, state.runtime)
        async with state.pool.connection() as conn:
            rows = await (await conn.execute("""SELECT a.id, a.user_id, c.host FROM agents a
                JOIN user_containers c ON c.user_id=a.user_id WHERE a.status='running'
                AND a.config_sync_status IN ('pending','failed')""")).fetchall()
        failed = applied = 0
        for row in rows:
            if row["host"] in failed_hosts:
                failed += 1
                continue
            try:
                if await agents_routes.apply_running_profile(state.pool, state.runtime,
                                                             row["user_id"], row["id"]):
                    applied += 1
            except (RuntimeUnavailable, ProfileError, ValueError):
                failed += 1
                logger.exception("Failed to publish defaults to agent %s", row["id"])
        logger.info("Admin %s synchronized profiles: applied=%d failed=%d", username, applied, failed)
        return {"applied": applied, "failed": failed, "failed_hosts": failed_hosts}

    @app.post("/api/sync/retry")
    async def retry(username: str = Depends(admin)):
        if publishing.locked():
            raise HTTPException(409, "正在同步配置，请稍后再试")
        async with publishing:
            async with state.pool.connection() as conn:
                if not await (await conn.execute("SELECT 1 FROM platform_defaults")).fetchone():
                    raise HTTPException(409, "尚未发布平台策略")
            return await sync_outstanding(username)

    @app.put("/api/defaults")
    async def publish(data: policy.Policy, username: str = Depends(admin)):
        if data.default_model_id and public.scheme != "https":
            raise HTTPException(422, "模型转发需要 HTTPS 的 PUBLIC_BASE_URL")
        if publishing.locked():
            raise HTTPException(409, "正在同步配置，请稍后再试")
        async with publishing:
            if nodes.saved_hosts(state.settings) != state.settings.hosts():
                raise HTTPException(409, "请先应用待生效的节点配置，再发布全局配置")
            previous = (await read(username))["defaults"]
            for key in ("toolsets", "skills"):
                field = f"disabled_{key}"
                added = set(getattr(data, field)) - set(previous.get(field, []))
                if key == "toolsets" and "other" in added:
                    raise HTTPException(422, "other 是欢迎页的未归类工具，不能单独禁用")
                if added and not added.issubset((await catalog())[key]):
                    raise HTTPException(422, "工具集或 Skills 不在当前节点清单中，请刷新后重试")
            try:
                await asyncio.to_thread(policy.publish, state.settings.database_url, state.secret_box, data)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
            return await sync_outstanding(username)

    @app.post("/api/runtime/apply")
    async def apply_runtime(config_version: int, username: str = Depends(admin)):
        if publishing.locked():
            raise HTTPException(409, "正在同步配置，请稍后再试")
        async with publishing:
            async with state.pool.connection() as conn:
                current = await (await conn.execute("SELECT config_version FROM platform_defaults")).fetchone()
                if not current or current["config_version"] != config_version:
                    raise HTTPException(409, "配置版本已变更，未部署资源上限。请刷新后重新确认")
                users = await (await conn.execute("SELECT user_id FROM user_containers WHERE container_id IS NOT NULL")).fetchall()
            applied = failed = 0
            for user in users:
                async with agents_routes._user_guard(state.pool, user["user_id"]) as conn:
                    async with conn.cursor(row_factory=psycopg.rows.dict_row) as cursor:
                        await cursor.execute(agents_routes.AGENT_SELECT +
                            " WHERE a.user_id=%s AND a.status IN ('running','paused') LIMIT 1", (user["user_id"],))
                        row = await cursor.fetchone()
                    if not row:
                        continue
                    try:
                        spec = agents_routes.container_spec(row)
                        await asyncio.to_thread(state.runtime.apply_resources, spec)
                        applied += 1
                    except RuntimeUnavailable:
                        logger.warning("Could not update resources of %s", row["container_name"])
                        failed += 1
            logger.info("Admin %s applied container resources: applied=%d failed=%d", username, applied, failed)
            return {"applied": applied, "failed": failed}

    nodes.register(app, admin, publishing)
    app.mount("/icons", StaticFiles(directory=ROOT / "Client" / "icons"))
    app.mount("/", StaticFiles(directory=ROOT / "ManagementConsole", html=True))


if __name__ == "__main__":
    try:
        bootstrap()
    except (EOFError, KeyboardInterrupt):
        sys.exit("输入中断或终端无法隐藏密码，已取消管理员配置。")
    except psycopg.Error:
        sys.exit("读取或保存管理员账号失败，请检查数据库连接、权限和表结构。")
