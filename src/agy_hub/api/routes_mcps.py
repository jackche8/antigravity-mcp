"""REST routes for per-Agent MCP start/stop/reconnect and batch MCP runtime management."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Body, Query, Request

from agy_hub.logic.models import (
    AgentMcpActionResponse,
    AgentMcpListResponse,
    AgentMcpReconnectRequest,
    McpBatchReconnectRequest,
    McpBatchReconnectResponse,
    McpRuntimeResponse,
    McpToggleRequest,
)

if TYPE_CHECKING:
    from agy_hub.api.app import HubAppState

router = APIRouter(tags=["mcps"])


def _state(request: Request) -> HubAppState:
    state: HubAppState = request.app.state.hub
    return state


@router.get("/api/agents/{agent_id}/mcps", response_model=AgentMcpListResponse)
async def get_agent_mcps(agent_id: str, request: Request) -> AgentMcpListResponse:
    return _state(request).mcp_service.get_agent_mcps(agent_id)


@router.post("/api/agents/{agent_id}/mcps/start", response_model=AgentMcpActionResponse)
async def start_agent_mcp(
    agent_id: str,
    request: Request,
    payload: Annotated[McpToggleRequest, Body()],
) -> AgentMcpActionResponse:
    return await _state(request).mcp_service.start_agent_mcp(agent_id, payload)


@router.post("/api/agents/{agent_id}/mcps/stop", response_model=AgentMcpActionResponse)
async def stop_agent_mcp(
    agent_id: str,
    request: Request,
    payload: Annotated[McpToggleRequest, Body()],
) -> AgentMcpActionResponse:
    return await _state(request).mcp_service.stop_agent_mcp(agent_id, payload)


@router.post("/api/agents/{agent_id}/mcps/reconnect", response_model=AgentMcpActionResponse)
async def reconnect_agent_mcp(
    agent_id: str,
    request: Request,
    payload: Annotated[AgentMcpReconnectRequest | None, Body()] = None,
) -> AgentMcpActionResponse:
    req = payload or AgentMcpReconnectRequest()
    return await _state(request).mcp_service.reconnect_agent_mcp(agent_id, req)


@router.get("/api/mcps/runtime", response_model=McpRuntimeResponse)
async def get_mcps_runtime(
    request: Request,
    project_id: Annotated[str | None, Query()] = None,
    cwd: Annotated[str | None, Query()] = None,
    name: Annotated[str | None, Query()] = None,
) -> McpRuntimeResponse:
    return _state(request).mcp_service.get_mcps_runtime(
        project_id=project_id,
        cwd=cwd,
        name=name,
    )


@router.post("/api/mcps/reconnect", response_model=McpBatchReconnectResponse)
async def batch_reconnect_mcps(
    request: Request,
    payload: Annotated[McpBatchReconnectRequest, Body()],
) -> McpBatchReconnectResponse:
    return await _state(request).mcp_service.batch_reconnect(payload)
