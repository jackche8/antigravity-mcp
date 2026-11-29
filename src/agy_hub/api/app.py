"""FastAPI application factory, lifespan hooks, unified error envelope & Phase 1 static guard."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from agy_hub.api import (
    routes_agents,
    routes_mcps,
    routes_meta,
    routes_presets,
    routes_projects,
    routes_runtime,
    routes_sessions,
    routes_settings,
)
from agy_hub.biz.agent_service import AgentService
from agy_hub.biz.compact_service import CompactService
from agy_hub.biz.mcp_service import McpService
from agy_hub.biz.preset_service import PresetService
from agy_hub.biz.project_service import ProjectService
from agy_hub.biz.runtime_service import RuntimeService
from agy_hub.biz.session_service import SessionService
from agy_hub.biz.settings_service import SettingsService
from agy_hub.config import HubConfig
from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import ErrorBody, ErrorEnvelope, HubError, utc_now_iso
from agy_hub.logic.sdk_adapter import sdk_error_to_hub_error
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_hub.logic.upload_store import UploadStore
from agy_sdk.catalog import ModelCatalog
from agy_sdk.errors import AgySdkError
from agy_sdk.profile_store import ProfileStore
from agy_sdk.runtime import AgyRuntimeClient
from agy_sdk.usage import UsageClient

_STATIC_MEDIA_TYPES: dict[str, str] = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


@dataclass
class HubAppState:
    config: HubConfig
    store: SQLiteStore
    event_bus: EventBus
    profile_store: ProfileStore
    upload_store: UploadStore
    model_catalog: ModelCatalog
    usage_client: UsageClient
    runtime_client: AgyRuntimeClient
    preset_service: PresetService
    project_service: ProjectService
    agent_service: AgentService
    session_service: SessionService
    compact_service: CompactService
    mcp_service: McpService
    runtime_service: RuntimeService
    settings_service: SettingsService
    started_at: str
    web_dir: Path
    heartbeat_sec: float


def _sanitize_validation_errors(errors: Sequence[object]) -> list[object]:
    sanitized: list[object] = []
    for err in errors:
        if isinstance(err, dict):
            item = dict(err)
            ctx = item.get("ctx")
            if isinstance(ctx, dict):
                item["ctx"] = {
                    k: str(v) if isinstance(v, BaseException) else v for k, v in ctx.items()
                }
            sanitized.append(item)
        else:
            sanitized.append(str(err))
    return sanitized


def _error_response(
    status_code: int, code: str, message: str, details: dict[str, object] | None = None
) -> JSONResponse:
    envelope = ErrorEnvelope(
        error=ErrorBody(code=code, message=message, details=details or {})
    )
    return JSONResponse(status_code=status_code, content=envelope.model_dump(mode="json"))


def create_app(
    cfg: HubConfig,
    *,
    acp_command_override: Sequence[str] | None = None,
    model_catalog: ModelCatalog | None = None,
    usage_client: UsageClient | None = None,
    runtime_client: AgyRuntimeClient | None = None,
    web_dir: Path | None = None,
    heartbeat_sec: float = 15.0,
    subscriber_queue_size: int = 256,
) -> FastAPI:
    """Assemble the complete Daemon FastAPI application with explicit injected dependencies.

    `cfg` is required: an implicit default would open the user's real data dir and run its
    schema migrations.
    """
    store = SQLiteStore(cfg.db_path)
    event_bus = EventBus(store, subscriber_queue_size=subscriber_queue_size)
    profile_store = ProfileStore(cfg.profiles_dir, cfg.global_gemini_dir)
    upload_store = UploadStore(cfg.uploads_dir)
    catalog = model_catalog or ModelCatalog(
        cfg.agy_bin, cache_ttl_sec=cfg.models_cache_ttl_sec
    )
    usage = usage_client or UsageClient(cfg.agy_bin)
    rt_client = runtime_client or AgyRuntimeClient(
        cfg.agy_bin,
        global_gemini_dir=cfg.global_gemini_dir,
        update_timeout_sec=cfg.agy_update_timeout_sec,
    )
    preset_service = PresetService(
        store=store,
        event_bus=event_bus,
        global_gemini_dir=cfg.global_gemini_dir,
    )
    project_service = ProjectService(store=store, event_bus=event_bus)
    settings_service = SettingsService(store=store, event_bus=event_bus)
    agent_service = AgentService(
        store=store,
        profile_store=profile_store,
        event_bus=event_bus,
        global_gemini_dir=cfg.global_gemini_dir,
        agy_bin=cfg.agy_bin,
        control_rpc_timeout_sec=cfg.control_rpc_timeout_sec,
        cancel_grace_timeout_sec=cfg.cancel_grace_timeout_sec,
        acp_command_override=acp_command_override,
        upload_store=upload_store,
    )
    session_service = SessionService(
        store=store,
        event_bus=event_bus,
        agent_service=agent_service,
    )
    compact_service = CompactService(
        store=store,
        event_bus=event_bus,
        agent_service=agent_service,
    )
    mcp_service = McpService(
        store=store,
        event_bus=event_bus,
        agent_service=agent_service,
        global_gemini_dir=cfg.global_gemini_dir,
    )
    runtime_service = RuntimeService(
        store=store,
        event_bus=event_bus,
        agent_service=agent_service,
        runtime_client=rt_client,
        model_catalog=catalog,
        auto_update_on_startup=cfg.auto_update_on_startup,
        update_timeout_sec=cfg.agy_update_timeout_sec,
    )
    agent_service.add_on_pool_changed(runtime_service.broadcast_snapshot)
    agent_service.add_on_pool_changed(mcp_service.on_pool_changed)
    agent_service.add_on_agent_cleanup(mcp_service.on_agent_cleanup)
    resolved_web_dir = (
        web_dir if web_dir is not None else Path(__file__).resolve().parent.parent / "web"
    )
    hub_state = HubAppState(
        config=cfg,
        store=store,
        event_bus=event_bus,
        profile_store=profile_store,
        upload_store=upload_store,
        model_catalog=catalog,
        usage_client=usage,
        runtime_client=rt_client,
        preset_service=preset_service,
        project_service=project_service,
        agent_service=agent_service,
        session_service=session_service,
        compact_service=compact_service,
        mcp_service=mcp_service,
        runtime_service=runtime_service,
        settings_service=settings_service,
        started_at=utc_now_iso(),
        web_dir=resolved_web_dir,
        heartbeat_sec=heartbeat_sec,
    )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        hub_state.preset_service.seed_defaults()
        hub_state.agent_service.recover_on_startup()
        if hub_state.config.auto_update_on_startup:
            hub_state.runtime_service.start_startup_check()
        try:
            yield
        finally:
            await hub_state.runtime_service.shutdown()
            await hub_state.mcp_service.shutdown()
            await hub_state.agent_service.shutdown_all_sessions()

    app = FastAPI(title="Antigravity Agent Hub", version="0.1.0", lifespan=_lifespan)
    app.state.hub = hub_state

    # Global unified error envelope handlers (NEVER leak FastAPI default {"detail": ...})
    @app.exception_handler(HubError)
    async def _handle_hub_error(_request: Request, exc: HubError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code, content=exc.to_envelope().model_dump(mode="json")
        )

    @app.exception_handler(AgySdkError)
    async def _handle_sdk_error(_request: Request, exc: AgySdkError) -> JSONResponse:
        hub_err = sdk_error_to_hub_error(exc)
        return JSONResponse(
            status_code=hub_err.status_code, content=hub_err.to_envelope().model_dump(mode="json")
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return _error_response(
            422,
            "VALIDATION_ERROR",
            "Request validation failed.",
            {"errors": _sanitize_validation_errors(exc.errors())},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_error(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        code_map = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}
        code = code_map.get(exc.status_code, f"HTTP_{exc.status_code}")
        return _error_response(exc.status_code, code, str(exc.detail))

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        return _error_response(500, "INTERNAL_ERROR", str(exc))

    # Mount all API & page routers (single registration source)
    app.include_router(routes_meta.router)
    app.include_router(routes_meta.page_router)
    app.include_router(routes_settings.router)
    app.include_router(routes_runtime.router)
    app.include_router(routes_projects.router)
    app.include_router(routes_agents.router)
    app.include_router(routes_mcps.router)
    app.include_router(routes_sessions.router)
    app.include_router(routes_presets.router)

    # Explicit Phase 1-safe Web Console & /static/* endpoints (NEVER shadow /api/* 404s)
    @app.get("/")
    async def serve_web_root(request: Request) -> FileResponse:
        state: HubAppState = request.app.state.hub
        index_file = state.web_dir / "index.html"
        if not index_file.is_file():
            raise HubError(
                "UI_NOT_BUILT",
                "Web console assets are not installed yet (Phase 2).",
                status_code=503,
                details={"web_dir": str(state.web_dir)},
            )
        return FileResponse(index_file, media_type="text/html; charset=utf-8")

    @app.get("/static/{asset_path:path}")
    async def serve_web_static(asset_path: str, request: Request) -> FileResponse:
        state: HubAppState = request.app.state.hub
        root = state.web_dir.resolve()
        candidate = (root / asset_path).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise HubError(
                "NOT_FOUND", f"Static asset '{asset_path}' was not found.", status_code=404
            ) from exc
        if not candidate.is_file():
            raise HubError(
                "NOT_FOUND", f"Static asset '{asset_path}' was not found.", status_code=404
            )
        media_type = _STATIC_MEDIA_TYPES.get(candidate.suffix.lower())
        return FileResponse(candidate, media_type=media_type)

    return app
