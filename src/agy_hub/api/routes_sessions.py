"""REST routes for Hub-scoped per-Agent multi-session management."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Body, Query, Request

from agy_hub.logic.models import (
    AgentDetail,
    CreateSessionRequest,
    DeleteSessionResponse,
    SessionListResponse,
    SessionSummary,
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
) -> AgentDetail:
    return await _state(request).session_service.activate_session(agent_id, session_id)


@router.delete("/{agent_id}/sessions/{session_id}", response_model=DeleteSessionResponse)
async def delete_agent_session(
    agent_id: str,
    session_id: str,
    request: Request,
) -> DeleteSessionResponse:
    return await _state(request).session_service.delete_session(agent_id, session_id)
