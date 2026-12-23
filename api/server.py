"""FastAPI 应用入口。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from functools import partial
import hashlib
import json
import logging
import mimetypes
from pathlib import Path
from urllib.parse import urlsplit

from core.yaml_config import read_yaml, load_startup_environment
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from api.errors import install_exception_handlers
from api.request_limits import RequestBodyLimitMiddleware
from api.routes import (
    assets_router,
    capabilities_router,
    responses_router,
    retrieval_router,
    status_router,
)
from core.assets import AssetLimits, AssetStore
from core.config import Settings, is_loopback_host
from core.executor import GatewayExecutor
from gateway.runtime import RuntimeRegistry, ControlView
from gateway.store import Store
from gateway.security import SecretVault
from gateway.federation import FederationMiddleware
from gateway.transport import Transport
from core.retrieval_executor import RetrievalExecutor
from core.runtime_state import GatewayRuntimeState
from core.stores import SQLiteExecutionStore
from storage.statistics import StatisticsStore
from api.routes.gateway_admin import router as admin_router
from web.backend.auth_routes import router as auth_router
from web.backend.router import router as operations_router
from web.backend.auth_service import WebAuthService
from web.backend.restart_service import RestartService
from web.backend.system_inspector import SystemInspector
from gateway.plugins.manager import AdvancedPluginManager
from gateway.plugins.routes import router as plugins_router, ui_router as plugins_ui_router


PROJECT_ROOT = Path(__file__).resolve().parents[1]
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")


def _project_version() -> str:
    try:
        value = json.loads((PROJECT_ROOT / "version.json").read_text(encoding="utf-8"))
        version = value.get("version") if isinstance(value, dict) else None
        return version.strip() if isinstance(version, str) and version.strip() else "0.0.0"
    except (OSError, UnicodeError, ValueError):
        return "0.0.0"


def _web_auth_namespace(settings: Settings) -> str:
    """Bind persisted Web sessions to the active credential configuration."""

    payload = json.dumps(
        {
            "web_token": settings.web_token,
            "web_username": settings.web_username,
            "web_password": settings.web_password,
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _validate_web_exposure(settings: Settings) -> None:
    username = bool(settings.web_username.strip())
    password = bool(settings.web_password.strip())
    parsed_base = urlsplit(settings.base_url) if settings.base_url else None
    public_base_url = bool(
        parsed_base is not None
        and parsed_base.hostname
        and not is_loopback_host(parsed_base.hostname)
    )
    if public_base_url and (
        not settings.web_token.strip() or not username or not password
    ):
        raise RuntimeError(
            "公网 GATEWAY_BASE_URL 必须同时配置 WEB_TOKEN、WEB_USERNAME 和 WEB_PASSWORD"
        )
    if username != password and (not is_loopback_host(settings.host) or public_base_url):
        raise RuntimeError("WEB_USERNAME 与 WEB_PASSWORD 必须同时配置")
    if parsed_base is not None:
        if (
            parsed_base.scheme not in {"http", "https"}
            or not parsed_base.netloc
            or parsed_base.username is not None
            or parsed_base.password is not None
        ):
            raise RuntimeError(
                "GATEWAY_BASE_URL 必须是无内嵌凭据的 http/https 地址"
            )


def create_app(
    settings: Settings | None = None,
    *,
    live_config_root: Path | None = None,
    statistics_root: Path | None = None,
    asset_root: Path | None = None,
) -> FastAPI:
    if settings is None:
        load_startup_environment((live_config_root or PROJECT_ROOT) / "gateway.yaml")
    resolved_settings = settings or Settings.from_env()
    _validate_web_exposure(resolved_settings)
    project_root = live_config_root or PROJECT_ROOT
    data_root = project_root / "data"
    catalog_store = Store(
        data_root, detail_retention_hours=resolved_settings.log_detail_retention_hours,
    )
    vault = SecretVault(data_root)
    registry = RuntimeRegistry(
        project_root, catalog_store, vault,
        transport_factory=partial(Transport, json_max_bytes=resolved_settings.upstream_json_max_bytes),
        log_detail_max_bytes=resolved_settings.log_detail_max_bytes,
        log_detail_mode=resolved_settings.log_detail_mode,
        gateway_urls=tuple(filter(None, (
            f"http://{('[' + resolved_settings.host + ']') if ':' in resolved_settings.host else resolved_settings.host}:{resolved_settings.port}",
            resolved_settings.base_url,
        ))),
    )
    live_config = ControlView(registry)
    advanced_plugins = AdvancedPluginManager(registry, _project_version())
    runtime_state = GatewayRuntimeState(
        max_concurrent_executions=resolved_settings.max_concurrent_executions
    )
    restart_service = RestartService(live_config.project_root, runtime_state)
    statistics = StatisticsStore(
        statistics_root or data_root / "statistics",
        timezone_name=resolved_settings.statistics_timezone,
        retention_days=resolved_settings.log_retention_days,
    )
    assets = AssetStore(
        asset_root or data_root / "assets",
        limits=AssetLimits(
            image_bytes=resolved_settings.asset_image_max_bytes,
            audio_bytes=resolved_settings.asset_audio_max_bytes,
            video_bytes=resolved_settings.asset_video_max_bytes,
            file_bytes=resolved_settings.asset_file_max_bytes,
            retention_hours=resolved_settings.asset_retention_hours,
        ),
    )
    executions = SQLiteExecutionStore(
        data_root / "executions",
        retention_hours=resolved_settings.execution_retention_hours,
        max_events_per_response=resolved_settings.max_sse_events_per_response,
    )

    async def cleanup_log_details():
        await asyncio.sleep(30)
        while True:
            try:
                await asyncio.to_thread(catalog_store.cleanup_expired_details)
            except Exception:
                logging.getLogger(__name__).exception("日志维护失败，将在下一周期重试")
            await asyncio.sleep(300)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await statistics.initialize()
        await assets.initialize()
        await executions.initialize()
        await registry.initialize()
        await advanced_plugins.initialize()
        await runtime_state.mark_running()
        await restart_service.start_watcher()
        details_cleanup = asyncio.create_task(cleanup_log_details(), name="gateway-detail-cleanup")
        yield
        details_cleanup.cancel()
        with suppress(asyncio.CancelledError):
            await details_cleanup
        await restart_service.stop_watcher()
        await runtime_state.mark_stopping()
        await registry.router.wait_for_stream_details()
        await assets.close()
        await executions.close()
        await statistics.close()
        await registry.close()
        catalog_store.close()

    app = FastAPI(
        title="Kemo Provider Gateway",
        version=_project_version(),
        lifespan=lifespan,
        docs_url="/docs" if resolved_settings.api_docs_enabled else None,
        redoc_url="/redoc" if resolved_settings.api_docs_enabled else None,
        openapi_url="/openapi.json" if resolved_settings.api_docs_enabled else None,
    )
    if resolved_settings.web_allowed_hosts:
        app.add_middleware(
            TrustedHostMiddleware,
            allowed_hosts=list(resolved_settings.web_allowed_hosts),
        )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
        )
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "style-src-attr 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        if (request.url.path.startswith("/admin/plugin-ui/") or
                request.url.path.startswith("/admin/api/advanced-plugins/") and "/ui/assets/" in request.url.path):
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
            response.headers["Content-Security-Policy"] = (
                "sandbox allow-scripts; default-src 'none'; script-src 'self'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "connect-src 'none'; object-src 'none'; base-uri 'none'; "
                "frame-ancestors 'self'; form-action 'none'"
            )
        admin_document = request.url.path.startswith("/admin") and not (
            request.url.path.startswith("/admin/assets/")
            or request.url.path == "/admin/logo.png"
        )
        if request.url.path.startswith("/admin/api") or admin_document:
            response.headers["Cache-Control"] = "no-store, max-age=0"
            response.headers["Pragma"] = "no-cache"
        return response
    app.add_middleware(
        RequestBodyLimitMiddleware,
        max_bytes=resolved_settings.request_json_max_bytes,
        paths=frozenset(
            {"/model/responses", "/model/embeddings", "/model/rerank"}
        ),
        path_prefixes=frozenset({"/admin/api/"}),
    )
    app.add_middleware(FederationMiddleware)
    app.state.settings = resolved_settings
    app.state.registry = registry
    app.state.advanced_plugins = advanced_plugins
    app.state.downstream_keys = registry.keys
    app.state.live_config = live_config
    app.state.runtime_state = runtime_state
    app.state.restart_service = restart_service
    app.state.system_inspector = SystemInspector(live_config.project_root)
    app.state.uvicorn_server = None
    app.state.statistics = statistics
    app.state.assets = assets
    app.state.executions = executions
    app.state.web_auth = WebAuthService(
        persistence_path=live_config.project_root
        / "core"
        / "runtime"
        / "web-sessions.json",
        namespace=_web_auth_namespace(resolved_settings),
    )
    app.state.executor = GatewayExecutor(
        registry,
        executions,
        live_config,
        runtime_state,
        statistics,
        assets,
        execution_timeout_seconds=resolved_settings.model_execution_timeout_seconds,
    )
    app.state.retrieval_executor = RetrievalExecutor(
        registry,
        live_config,
        runtime_state,
        statistics,
        execution_timeout_seconds=resolved_settings.model_execution_timeout_seconds,
    )
    app.include_router(responses_router)
    app.include_router(assets_router)
    app.include_router(retrieval_router)
    app.include_router(capabilities_router)
    app.include_router(status_router)
    app.include_router(admin_router)
    app.include_router(auth_router)
    app.include_router(operations_router)
    app.include_router(plugins_router)
    app.include_router(plugins_ui_router)

    frontend_dist = PROJECT_ROOT / "web" / "frontend" / "dist"
    if frontend_dist.exists():
        app.mount(
            "/admin/assets",
            StaticFiles(directory=frontend_dist / "assets"),
            name="admin-assets",
        )

        @app.get("/admin/logo.png", include_in_schema=False)
        async def admin_logo() -> FileResponse:
            return FileResponse(PROJECT_ROOT / "kemo-adapter-api.png")

        @app.get("/admin", include_in_schema=False)
        @app.get("/admin/{path:path}", include_in_schema=False)
        async def admin_spa(path: str = "") -> FileResponse:
            if path == "api" or path.startswith("api/"):
                raise HTTPException(404, "管理接口不存在")
            return FileResponse(frontend_dist / "index.html")

        @app.get("/", include_in_schema=False)
        async def admin_entry() -> RedirectResponse:
            return RedirectResponse("/admin", status_code=303)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, object]:
        return {
            "status": "ok",
            "protocol_version": resolved_settings.protocol_version,
            "providers": sorted(registry.providers),
            "live_config_revision": live_config.current.revision,
            "live_config_error": live_config.last_error,
            **runtime_state.snapshot(),
        }

    install_exception_handlers(app)
    return app


def __getattr__(name):
    # Importing the factory (tests, tooling, preflight) must never open a live database.
    if name != "app":
        raise AttributeError(name)
    global app
    app = create_app()
    return app


if __name__ == "__main__":
    import uvicorn

    app = create_app()
    uvicorn.run(app, host=app.state.settings.host, port=app.state.settings.port)
