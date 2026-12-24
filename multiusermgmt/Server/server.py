"""Hermes multi-user management service: FastAPI app factory and uvicorn entry point.

    python server.py                                  # reads Server/.env
    uvicorn server:create_app --factory --port 8080   # same app under an external uvicorn command

The API lives under /api; the PWA in ../Client is served from / on the same origin, so the
refresh cookie, SSO redirects and the service worker all share one site. The client uses relative URLs,
so the whole app may also sit under a path prefix (PUBLIC_BASE_URL=https://<host>/AgentService behind
BackendService, which strips the prefix before forwarding). With ``TLS_MODE`` set,
``python server.py`` terminates HTTPS itself (tls.py): no reverse proxy is needed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

import account_routes
import agents_routes
import attachments
import auth_routes
import connector_routes
import console_routes
import management
import policy
import relay
import placement
import sso
import tls
from agent_runtime import AgentRuntime, PodmanRuntime
from config import Settings, load_settings
from mailer import Mailer
from terminal_sessions import TerminalManager
from secretbox import SecretBox

logger = logging.getLogger("multiusermgmt")

# style-src 'unsafe-inline': xterm.js sizes its cells with <style> elements; user data is never inserted as HTML.
_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; "
        "connect-src 'self' {ws_origin}; manifest-src 'self'; worker-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'")


async def _check_schema(pool: AsyncConnectionPool) -> None:
    """Refuse to start on tables that do not match sql/01_schema.sql: every agent request would fail with a 500. CREATE TABLE IF NOT EXISTS in sql/01_schema.sql cannot change existing tables."""
    async with pool.connection() as conn:
        cur = await conn.execute(
            """SELECT count(*) AS n FROM information_schema.columns WHERE table_schema = 'public' AND
                ((table_name = 'agents' AND column_name = 'profile') OR
                 (table_name = 'admin_users' AND column_name = 'password_hash') OR
                 (table_name = 'admin_sessions' AND column_name = 'digest') OR
                 (table_name = 'platform_defaults' AND column_name IN ('policy', 'default_model_id', 'config_version')) OR
                 (table_name = 'platform_models' AND column_name IN ('id','token_ciphertext')) OR
                 (table_name = 'agents' AND column_name = 'selected_model_id') OR
                 (table_name = 'agents' AND column_name IN ('applied_config_version', 'config_sync_status',
                                                            'config_sync_at', 'config_sync_error')) OR
                 (table_name = 'agent_connectors' AND column_name = 'secrets') OR
                 (table_name = 'agent_attachments' AND column_name = 'expires_at') OR
                 (table_name = 'agent_relay_tokens' AND column_name = 'digest') OR
                 (table_name = 'user_containers' AND column_name = 'container_name'))""")
        current = (await cur.fetchone())["n"] == 17
    if not current:
        raise RuntimeError("the database tables are missing or do not match sql/01_schema.sql: "
                           "run ./init.sh (it offers to recreate them)")


@asynccontextmanager
async def _resources(app: FastAPI) -> AsyncIterator[None]:
    settings = app.state.settings
    tag = placement.worker_tag(settings.hosts()) if hasattr(app.state, "host_health") else "mum-management"
    pool = AsyncConnectionPool(settings.database_url, min_size=1, max_size=10, open=False,
                               kwargs={"row_factory": dict_row, "application_name": tag}, name=app.title)
    try:
        await pool.open(wait=True, timeout=15)
        await _check_schema(pool)
        await policy.validate_startup(pool, app.state.secret_box, settings.public_base_url)
        app.state.pool = pool
        yield
    finally:
        await pool.close()
        await asyncio.to_thread(app.state.runtime.close)


def create_management_app(settings: Settings | None = None, *, runtime: AgentRuntime | None = None) -> FastAPI:
    settings = settings or load_settings()
    app = FastAPI(title="ManagementConsole", lifespan=_resources, openapi_url=None, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.runtime = runtime or PodmanRuntime(settings)
    app.state.secret_box = SecretBox(settings.model_config_key)
    management.configure_console(app)
    return app


def create_app(settings: Settings | None = None, *, runtime: AgentRuntime | None = None,
               http_client: httpx.AsyncClient | None = None, mailer: Mailer | None = None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with _resources(app), user_tasks(app):
            yield

    @asynccontextmanager
    async def user_tasks(app: FastAPI) -> AsyncIterator[None]:
        pool = app.state.pool
        app.state.file_slots = asyncio.Semaphore(3)
        app.state.http = http_client or httpx.AsyncClient(timeout=10, follow_redirects=False)
        # In the background: stopping revived containers can take a while and must not delay start-up.
        background = [asyncio.create_task(agents_routes.stop_paused_containers(pool, app.state.runtime)),
                      asyncio.create_task(agents_routes.rotate_relay_tokens(pool, app.state.runtime)),
                      asyncio.create_task(attachments.cleanup(pool, app.state.runtime)),
                      asyncio.create_task(agents_routes.finish_interrupted_deletes(pool, app.state.runtime)),
                      asyncio.create_task(placement.watch_hosts(app.state.runtime, settings, app.state.host_health))]
        try:
            await agents_routes.fail_interrupted_provisioning(pool)
            app.state.terminals.start(pool)
            yield
        finally:
            await app.state.terminals.close()
            for task in background:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if http_client is None:
                await app.state.http.aclose()

    app = FastAPI(title="Tang Gou Agent Platform", version="1.0.0", lifespan=lifespan,
                  docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url=None)
    app.state.settings = settings
    app.state.runtime = runtime or PodmanRuntime(settings)
    app.state.mailer = mailer or Mailer(settings)
    app.state.secret_box = SecretBox(settings.model_config_key)
    app.state.host_health = placement.HostHealth()
    app.state.console_tickets = console_routes.ConsoleTickets()
    app.state.terminals = TerminalManager(app.state.runtime, prepare=lambda user_id, agent_id:
                                          agents_routes.apply_running_profile(app.state.pool, app.state.runtime,
                                                                             user_id, agent_id))
    # The console WebSocket (older Safari does not count ws(s) of the own origin as 'self').
    public = urlsplit(settings.public_base_url)
    csp = _CSP.format(ws_origin=f"{'wss' if public.scheme == 'https' else 'ws'}://{public.netloc}")

    @app.exception_handler(RequestValidationError)
    async def _invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [".".join(str(part) for part in error["loc"][1:]) for error in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": {
            "code": "invalid_request", "message": "请求参数不正确：" + "、".join(f for f in fields if f),
            "fields": fields}})

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if settings.tls_mode != "off":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
            return response
        response.headers.setdefault("Content-Security-Policy", csp)
        # Revalidated (ETag → 304) on every load, so a deploy never mixes old and new ES modules.
        response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/api/health", tags=["meta"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    # connector_routes first: its /api/agents/connectors-schema would otherwise match /api/agents/{agent_id}.
    for module in (auth_routes, sso, connector_routes, agents_routes, console_routes, account_routes, relay, attachments):
        app.include_router(module.router)

    if settings.client_dir.is_dir():
        app.mount("/", StaticFiles(directory=settings.client_dir, html=True), name="client")
    else:
        logger.warning("CLIENT_DIR %s not found; serving the API only", settings.client_dir)
    return app


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()
    # proxy_headers: behind a reverse proxy the client address comes from X-Forwarded-For (trusted from localhost only).
    options = {"proxy_headers": True, "forwarded_allow_ips": "127.0.0.1"}
    app = create_app(settings)
    if settings.tls_mode == "off":
        uvicorn.run(app, host=settings.host, port=settings.port, **options)
    else:
        asyncio.run(tls.serve_https(app, settings, **options))


if __name__ == "__main__":
    main()
