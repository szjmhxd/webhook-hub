"""FastAPI 应用入口。"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .config import Settings
from .db import Store
from .security import ReplayCache
from .web_auth import LoginRateLimiter

log = logging.getLogger("webhook_hub")


def _cleanup_once(db, settings: Settings) -> int:
    """执行一次过期数据清理，返回删除条数。"""
    return db.cleanup_expired(settings.retention_days)


async def _cleanup_loop(db, settings: Settings) -> None:
    """后台定时清理：按 RETENTION_DAYS 删除过期消息。"""
    while True:
        try:
            deleted = await asyncio.to_thread(_cleanup_once, db, settings)
            if deleted:
                log.info("定时清理过期消息 %s 条（保留 %s 天）", deleted, settings.retention_days)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("定时清理过期消息失败（稍后重试）: %s", exc)
        await asyncio.sleep(settings.cleanup_interval_seconds)


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def mask_path(path: str) -> str:
    """日志脱敏：/hook/<标题>/<token> 中的 token 替换为 ***。"""
    if path.startswith("/hook/"):
        parts = path.split("/")
        # ["", "hook", title, token, ...]
        if len(parts) >= 4 and parts[3]:
            parts[3] = "***"
            return "/".join(parts)
    return path


def create_app(settings: Settings | None = None, store: Store | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    setup_logging(settings.log_level)
    db = store or Store(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            db.ensure_schema()
            log.info("数据库表结构检查完成")
        except Exception as exc:  # noqa: BLE001
            log.error("启动时初始化数据库失败（服务仍会启动，数据库恢复后自动重连）: %s", exc)
        cleanup_task = None
        if hasattr(db, "cleanup_expired"):
            cleanup_task = asyncio.create_task(_cleanup_loop(db, settings))
        scheduler_task = None
        if all(hasattr(db, attr) for attr in ("list_tasks", "list_messages_full", "record_task_run")):
            from .task_engine import scheduler_loop

            scheduler_task = asyncio.create_task(scheduler_loop(db, settings))
        try:
            yield
        finally:
            for task in (cleanup_task, scheduler_task):
                if task is not None:
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):  # noqa: BLE001
                        pass
            db.close()

    app = FastAPI(
        title="Webhook Hub",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.store = db
    app.state.login_limiter = LoginRateLimiter(settings.login_max_attempts, settings.login_lock_seconds)
    app.state.replay_cache = ReplayCache()

    # 路由
    from .routes.admin import router as admin_router
    from .routes.agent_api import router as agent_api_router
    from .routes.agent_keys import router as agent_keys_router
    from .routes.api import router as api_router
    from .routes.automation import router as automation_router
    from .routes.hook import router as hook_router

    app.include_router(hook_router)
    app.include_router(api_router)
    app.include_router(admin_router)
    app.include_router(automation_router)
    app.include_router(agent_keys_router)
    app.include_router(agent_api_router)

    # 静态文件
    from pathlib import Path

    static_dir = Path(__file__).resolve().parent / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        start = time.perf_counter()
        response = await call_next(request)
        elapsed_ms = (time.perf_counter() - start) * 1000
        log.info(
            "%s %s -> %s (%.1fms)",
            request.method,
            mask_path(request.url.path),
            response.status_code,
            elapsed_ms,
        )
        return response

    @app.get("/healthz")
    @app.get("/api/health")
    async def healthz():
        """健康检查：返回运行版本（短 commit）与数据库连通性，供 watchtower/人工验证部署结果。"""
        version = settings.build_version or __version__
        return {"ok": True, "version": version, "db": db.ping()}

    @app.exception_handler(404)
    async def not_found(request: Request, exc):  # noqa: ARG001
        return JSONResponse(status_code=404, content={"ok": False, "error": "not found"})

    return app


# 供 `uvicorn app.main:app` 或 `python -m app` 使用；测试请调用 create_app() 注入配置
app = create_app()