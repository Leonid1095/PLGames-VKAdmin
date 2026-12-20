"""FastAPI application — the main web server for multi-tenant VKAdmin."""

import asyncio
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from database.engine import init_db
from database.service import create_group, seed_default_settings
from tasks.scheduler import start_scheduler
from web.vk_callback import router as callback_router
from web.oauth import router as oauth_router
from web.dashboard.routes import router as dashboard_router
from web.api_public import router as api_router
from web.miniapp.routes import router as miniapp_router
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request as StarletteRequest
from core.config import settings as app_settings

# Configure logging at import time. Production runs `uvicorn web.app:app`
# directly (see vkadmin.service), which never executes main.py — so without
# this, app-level logs (incl. the LLM health-check failure) never reach the
# journal and the operator is blind. basicConfig is a no-op if already set.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
# httpx на INFO пишет полный URL каждого запроса — а VK API получает
# access_token в query string, то есть секреты утекали в journald.
logging.getLogger("httpx").setLevel(logging.WARNING)


logger = logging.getLogger(__name__)


async def _migrate_legacy_group():
    """
    If VK_TOKEN is set in .env (legacy single-group mode),
    auto-register it as a group in the new multi-tenant DB.
    """
    from core.config import settings
    if not settings.VK_TOKEN:
        return

    from database.engine import async_session
    from database.models import Group
    from sqlalchemy import select

    group_id = int(settings.VK_GROUP_ID)
    async with async_session() as s:
        existing = await s.scalar(select(Group).where(Group.group_id == group_id))
    if existing:
        return

    if not settings.LEGACY_CALLBACK_SECRET or int(settings.OWNER_VK_ID) <= 0 or group_id <= 0:
        logger.warning("Legacy group skipped. Configure callback secret and IDs.")
        return
    logger.info(f"Migrating legacy group {group_id} from .env...")
    from core.crypto import encrypt_token
    encrypted = encrypt_token(settings.VK_TOKEN)

    await create_group(
        group_id=group_id,
        group_name=f"Legacy Group {group_id}",
        access_token=encrypted,
        admin_vk_id=int(settings.OWNER_VK_ID),
        secret_key=settings.LEGACY_CALLBACK_SECRET,
    )
    await seed_default_settings(group_id)

    # Auto-setup AI personality
    try:
        from core.group_setup import setup_group_ai
        await setup_group_ai(group_id, settings.VK_TOKEN)
    except Exception as e:
        logger.warning(f"AI setup for legacy group failed: {e}")

    logger.info(f"Legacy group {group_id} migrated successfully.")


async def _probe_llm_health():
    """Background LLM probe — logs the result without blocking startup."""
    from core.agent import check_llm_health
    from core.config import settings
    try:
        ok, detail = await check_llm_health()
    except asyncio.CancelledError:
        return
    if ok:
        logger.info("LLM health-check OK (model=%s)", settings.DEFAULT_MODEL)
    else:
        logger.error(
            "LLM HEALTH-CHECK FAILED — AI replies will NOT work until fixed: %s",
            detail,
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown logic."""
    logger.info("Starting VKAdmin...")
    from core.config import validate_critical_settings
    validate_critical_settings()
    import fcntl
    from database.engine import engine

    # In-memory dialog locks and sessions require one service instance per SQLite file.
    from pathlib import Path

    lock_path = Path(engine.url.database).resolve().with_suffix(".vkadmin.lock")
    guard = lock_path.open("a")
    try:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        guard.close()
        raise RuntimeError("VKAdmin is already running on this database")
    await init_db()
    await _migrate_legacy_group()
    from core.config import settings

    if settings.SCHEDULER_ENABLED:
        await start_scheduler()

    # Probe the AI provider so a dead key surfaces in the log instead of
    # masquerading as a generic "Произошла ошибка" in every chat reply.
    # Run it in the BACKGROUND: the probe hits a cold local model and can take
    # 20–40s, and blocking the lifespan here would keep the HTTP server (and
    # the VK Callback endpoint VK pings to confirm the integration) unreachable
    # for that whole window. Fire-and-forget so the server binds immediately.
    health_task = asyncio.create_task(_probe_llm_health())

    logger.info("VKAdmin is ready!")
    from contextlib import AsyncExitStack

    async with AsyncExitStack() as stack:
        if connector:
            await stack.enter_async_context(connector.session_manager.run())
        yield
    from web.vk_callback import _background_tasks

    if _background_tasks:
        await asyncio.wait(list(_background_tasks), timeout=10)
    health_task.cancel()
    if settings.SCHEDULER_ENABLED:
        from tasks.scheduler import scheduler

        scheduler.shutdown(wait=False)
    guard.close()
    logger.info("Shutting down VKAdmin...")


app = FastAPI(
    title="VKAdmin",
    description="AI-администратор для групп ВКонтакте",
    lifespan=lifespan,
)



class VKFrameMiddleware(BaseHTTPMiddleware):
    """Security headers. VK Mini App pages must be embeddable in the VK iframe
    (and load vk-bridge from a CDN); everything else (dashboard) is locked down:
    no framing, nosniff, and a CSP that still allows the inline scripts/handlers
    the dashboard relies on."""
    async def dispatch(self, request: StarletteRequest, call_next):
        response = await call_next(request)
        path = request.url.path

        # Baseline hardening applied to every response.
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"

        is_vk_frame = (
            path.startswith("/miniapp")
            or (path == "/api/vk/callback" and request.query_params.get("vk_app_id"))
        )
        if is_vk_frame:
            response.headers["X-Frame-Options"] = ""
            # vk.com для части пользователей редиректит на vk.ru — без него
            # браузер не встраивает Mini App с компьютера.
            response.headers["Content-Security-Policy"] = (
                "frame-ancestors https://*.vk.com https://vk.com https://*.vk.ru https://vk.ru"
            )
        else:
            response.headers["X-Frame-Options"] = "DENY"
            form_target = "https://chatgpt.com" if path.startswith("/oauth/approve/") else "https://oauth.vk.com"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: https:; "
                "connect-src 'self'; "
                "base-uri 'self'; "
                # Chrome применяет form-action ко ВСЕЙ цепочке редиректов,
                # включая внутренние прыжки VK (id.vk.com, login.vk.com…),
                # поэтому форма «Подключить группу» уходит JS-навигацией, а не
                # сабмитом. oauth.vk.com оставлен как fallback без JS.
                f"form-action 'self' {form_target}; "
                "frame-ancestors 'none'"
            )
        return response

app.add_middleware(VKFrameMiddleware)

app.include_router(callback_router)
app.include_router(oauth_router)
app.include_router(dashboard_router)
app.include_router(api_router)
app.include_router(miniapp_router)


@app.get("/")
async def root():
    return RedirectResponse("/dashboard")


_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
    '<rect width="64" height="64" rx="14" fill="#0077ff"/>'
    '<text x="32" y="45" font-family="Arial,sans-serif" font-size="32" '
    'font-weight="bold" fill="#fff" text-anchor="middle">VK</text></svg>'
)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(
        content=_FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/health")
async def health():
    from database.engine import async_session
    from tasks.scheduler import scheduler
    from sqlalchemy import text

    try:
        async with async_session() as s:
            await s.execute(text("SELECT group_id FROM groups LIMIT 1"))
        if app_settings.SCHEDULER_ENABLED and not scheduler.running:
            raise RuntimeError
    except Exception:
        return JSONResponse({"status": "unavailable"}, 503)
    return {"status": "ok"}


@app.get("/api/health/llm")
async def health_llm(request: Request):
    """Live probe of the AI provider — distinguishes a rejected key from an
    unreachable provider. Does a real (tiny) call, so don't poll it hard.

    Только для владельца панели: каждый вызов — платный запрос к LLM, а ответ
    раскрывает адрес провайдера, модель и текст ошибки.
    """
    from core.auth import is_authenticated
    if not is_authenticated(request):
        return JSONResponse({"status": "unauthorized"}, status_code=401)
    from core.agent import check_llm_health
    ok, detail = await check_llm_health()
    return {"status": "ok" if ok else "error", "detail": detail}


# Mount last so existing routes remain available. No connector without grants.

connector = None
if app_settings.MCP_CLIENTS:
    from web.connector import mount_connector

    connector = mount_connector(app)
