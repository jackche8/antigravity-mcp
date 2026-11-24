"""Health, authoritative metadata, 3-source MCP catalog, and SSE event stream routes."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse, StreamingResponse

from agy_hub.logic.guide import (
    HELP_TITLE,
    MCP_TOOL_COUNT,
    build_help_markdown,
    render_help_html,
)
from agy_hub.logic.models import (
    AgentStatus,
    HealthResponse,
    HelpResponse,
    HubEvent,
    McpCatalogResponse,
    MetaResponse,
    ModelsResponse,
    Origin,
    TurnStatus,
    UsageBucketModel,
    UsageResponse,
    UsageWindowModel,
)
from agy_hub.logic.sdk_adapter import (
    sdk_builtin_tool_to_hub,
    sdk_catalog_result_to_hub,
    sdk_model_to_hub,
    sdk_tool_profile_to_hub,
)
from agy_sdk.catalog import BUILTIN_TOOLS, DEFAULT_MODEL, TOOL_PROFILES
from agy_sdk.mcp_catalog import discover_mcp_catalog
from agy_sdk.types import UsageReport, UsageWindow

if TYPE_CHECKING:
    from agy_hub.api.app import HubAppState

router = APIRouter(prefix="/api", tags=["meta"])
page_router = APIRouter(tags=["help"])


def _state(request: Request) -> HubAppState:
    state: HubAppState = request.app.state.hub
    return state


def _guide_args(
    st: HubAppState,
) -> tuple[str, str, dict[str, tuple[str, tuple[str, ...]]], list[tuple[str, str]]]:
    return (
        st.config.hub_url,
        DEFAULT_MODEL,
        {k: (v.label, v.tools) for k, v in TOOL_PROFILES.items()},
        [(t.id, t.desc) for t in BUILTIN_TOOLS],
    )


def _format_sse(event: HubEvent) -> str:
    lines: list[str] = []
    if event.seq is not None:
        lines.append(f"id: {event.seq}")
    lines.append(f"event: {event.type}")
    lines.append(f"data: {event.model_dump_json()}")
    return "\n".join(lines) + "\n\n"


@router.get("/health", response_model=HealthResponse)
async def get_health(request: Request) -> HealthResponse:
    st = _state(request)
    return HealthResponse(
        status="ok",
        pid=os.getpid(),
        started_at=st.started_at,
        db_path=str(st.store.db_path),
        active_sessions=st.agent_service.active_session_count,
    )


@router.get("/meta", response_model=MetaResponse)
async def get_meta(request: Request) -> MetaResponse:
    st = _state(request)
    models, models_error = await asyncio.to_thread(st.model_catalog.get_models)
    agy_version = await asyncio.to_thread(st.model_catalog.get_agy_version)
    return MetaResponse(
        hub_endpoint=st.config.hub_url,
        hub_status="ok",
        agy_version=agy_version,
        default_model=DEFAULT_MODEL,
        models=[sdk_model_to_hub(m) for m in models],
        models_error=models_error,
        builtin_tools=[sdk_builtin_tool_to_hub(t) for t in BUILTIN_TOOLS],
        tool_profiles={k: sdk_tool_profile_to_hub(v) for k, v in TOOL_PROFILES.items()},
        origins=[o.value for o in Origin],
        agent_statuses=[s.value for s in AgentStatus],
        turn_statuses=[s.value for s in TurnStatus],
        known_projects=st.agent_service.list_known_projects(),
    )


def _usage_window_to_model(window: UsageWindow | None) -> UsageWindowModel | None:
    if window is None:
        return None
    return UsageWindowModel(
        remaining_pct=window.remaining_pct,
        resets_at=window.resets_at,
        depleted=window.depleted,
    )


def _usage_report_to_response(report: UsageReport) -> UsageResponse:
    return UsageResponse(
        fetched_at=report.fetched_at,
        cached=report.cached,
        buckets=[
            UsageBucketModel(
                group=b.group,
                short_label=b.short_label,
                window_5h=_usage_window_to_model(b.window_5h),
                window_weekly=_usage_window_to_model(b.window_weekly),
            )
            for b in report.buckets
        ],
        raw_lines=list(report.raw_lines),
    )


@router.get("/mcp-catalog", response_model=McpCatalogResponse)
async def get_mcp_catalog(
    request: Request,
    cwd: Annotated[str | None, Query()] = None,
) -> McpCatalogResponse:
    st = _state(request)
    cwd_path = Path(cwd) if cwd else None
    return sdk_catalog_result_to_hub(discover_mcp_catalog(st.config.global_gemini_dir, cwd_path))


@router.get("/usage", response_model=UsageResponse)
async def get_usage(
    request: Request,
    refresh: Annotated[bool, Query()] = False,
) -> UsageResponse:
    st = _state(request)
    report = await asyncio.to_thread(st.usage_client.get_usage, force_refresh=refresh)
    return _usage_report_to_response(report)


@router.get("/models", response_model=ModelsResponse)
async def get_models(
    request: Request,
    refresh: Annotated[bool, Query()] = False,
) -> ModelsResponse:
    st = _state(request)
    models, models_error, cached = await asyncio.to_thread(
        st.model_catalog.get_models_with_status, force_refresh=refresh
    )
    return ModelsResponse(
        default_model=DEFAULT_MODEL,
        models=[sdk_model_to_hub(m) for m in models],
        models_error=models_error,
        cached=cached,
    )


@router.get("/help", response_model=HelpResponse)
async def get_help_api(request: Request) -> HelpResponse:
    st = _state(request)
    hub_url, default_model, profiles, tools = _guide_args(st)
    markdown = build_help_markdown(
        hub_url=hub_url,
        default_model=default_model,
        tool_profiles=profiles,
        builtin_tools=tools,
    )
    return HelpResponse(
        title=HELP_TITLE,
        markdown=markdown,
        tool_count=MCP_TOOL_COUNT,
        hub_url=hub_url,
    )


@page_router.get("/help")
async def get_help_page(
    request: Request,
    format: Annotated[str | None, Query()] = None,
) -> Response:
    st = _state(request)
    hub_url, default_model, profiles, tools = _guide_args(st)
    fmt = (format or "").strip().lower()
    accept = (request.headers.get("accept") or "").lower()
    if fmt in ("md", "markdown") or "text/markdown" in accept:
        return PlainTextResponse(
            build_help_markdown(
                hub_url=hub_url,
                default_model=default_model,
                tool_profiles=profiles,
                builtin_tools=tools,
            ),
            media_type="text/markdown; charset=utf-8",
        )
    return HTMLResponse(
        render_help_html(
            hub_url=hub_url,
            default_model=default_model,
            tool_profiles=profiles,
            builtin_tools=tools,
        )
    )


@router.get("/events")
async def stream_events(
    request: Request,
    agent_id: Annotated[str | None, Query()] = None,
    last_event_id: Annotated[int | None, Query()] = None,
) -> StreamingResponse:
    st = _state(request)
    resolved_last_id = last_event_id
    if resolved_last_id is None:
        hdr = request.headers.get("last-event-id")
        if hdr is not None and hdr.strip().isdigit():
            resolved_last_id = int(hdr.strip())

    # Register subscriber eagerly BEFORE yielding `: connected` (zero missed-event gap).
    subscription = st.event_bus.subscribe(last_event_id=resolved_last_id, agent_id=agent_id)

    async def _event_generator() -> AsyncIterator[str]:
        next_task: asyncio.Task[HubEvent] | None = None
        try:
            yield ": connected\n\n"
            while True:
                if await request.is_disconnected():
                    break
                if next_task is None:
                    next_task = asyncio.create_task(subscription.__anext__())
                done, _ = await asyncio.wait({next_task}, timeout=st.heartbeat_sec)
                if not done:
                    yield ": heartbeat\n\n"
                    continue
                ev = next_task.result()
                next_task = None
                yield _format_sse(ev)
        except (StopAsyncIteration, asyncio.CancelledError):
            pass
        finally:
            if next_task is not None and not next_task.done():
                next_task.cancel()
                with suppress(BaseException):
                    await next_task
            await subscription.aclose()

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
