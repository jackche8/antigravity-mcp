"""REST routes for Hub-scoped per-Agent multi-session management."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Body, Query, Request, Response

from agy_hub.logic.models import (
    AgentDetail,
    CompactSessionRequest,
    CompactSessionResponse,
    CreateSessionRequest,
    DeleteSessionResponse,
    SessionListResponse,
    SessionSummary,
    TraceMode,
)

if TYPE_CHECKING:
    from agy_hub.api.app import HubAppState

router = APIRouter(prefix="/api/agents", tags=["sessions"])


def _state(request: Request) -> HubAppState:
    state: HubAppState = request.app.state.hub
    return state


@router.get("/{agent_id}/sessions", response_model=SessionListResponse)
async def list_agent_sessions(
    agent_id: str,
    request: Request,
    q: Annotated[str | None, Query()] = None,
) -> SessionListResponse:
    return _state(request).session_service.list_sessions(agent_id, q=q)


@router.post("/{agent_id}/sessions", response_model=SessionSummary, status_code=201)
async def create_agent_session(
    agent_id: str,
    request: Request,
    payload: Annotated[CreateSessionRequest | None, Body()] = None,
) -> SessionSummary:
    return await _state(request).session_service.create_session(
        agent_id, payload or CreateSessionRequest()
    )


@router.post("/{agent_id}/sessions/{session_id}/activate", response_model=AgentDetail)
async def activate_agent_session(
    agent_id: str,
    session_id: str,
    request: Request,
    turn_limit: Annotated[int, Query(ge=1, le=500)] = 10,
    trace_mode: Annotated[TraceMode, Query()] = TraceMode.SUMMARY,
) -> AgentDetail:
    return await _state(request).session_service.activate_session(
        agent_id, session_id, turn_limit=turn_limit, trace_mode=trace_mode
    )


@router.delete("/{agent_id}/sessions/{session_id}", response_model=DeleteSessionResponse)
async def delete_agent_session(
    agent_id: str,
    session_id: str,
    request: Request,
) -> DeleteSessionResponse:
    return await _state(request).session_service.delete_session(agent_id, session_id)


@router.post("/{agent_id}/compact", response_model=CompactSessionResponse)
async def compact_agent_session(
    agent_id: str,
    request: Request,
    response: Response,
    payload: Annotated[CompactSessionRequest | None, Body()] = None,
) -> CompactSessionResponse:
    req = payload or CompactSessionRequest()
    res = await _state(request).compact_service.compact_session(agent_id, req)
    response.status_code = 200 if (req.wait and not res.timed_out) else 202
    return res
