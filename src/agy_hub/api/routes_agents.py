"""REST routes for persistent Agents, turns, interrupt/cancel, retry & wait."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Body, Query, Request, Response, UploadFile

from agy_hub.logic.models import (
    MAX_WAIT_TIMEOUT_SEC,
    MIN_WAIT_TIMEOUT_SEC,
    AgentDetail,
    AgentListResponse,
    AgentStatus,
    AgentSummary,
    CancelAgentRequest,
    CancelAgentResponse,
    CloneAgentRequest,
    CreateAgentRequest,
    DeleteAgentResponse,
    MessagesResponse,
    Origin,
    RetryTurnRequest,
    SendMessageRequest,
    SendMessageResponse,
    TraceMode,
    UpdateAgentRequest,
    UploadAttachmentResponse,
    WaitTurnResponse,
)

if TYPE_CHECKING:
    from agy_hub.api.app import HubAppState

router = APIRouter(prefix="/api/agents", tags=["agents"])


def _state(request: Request) -> HubAppState:
    state: HubAppState = request.app.state.hub
    return state


@router.get("", response_model=AgentListResponse)
async def list_agents(
    request: Request,
    project_id: Annotated[str | None, Query()] = None,
    cwd: Annotated[str | None, Query()] = None,
    status: Annotated[AgentStatus | None, Query()] = None,
    created_by: Annotated[Origin | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
) -> AgentListResponse:
    return _state(request).agent_service.list_agents(
        project_id=project_id, cwd=cwd, status=status, created_by=created_by, q=q
    )


@router.post("", response_model=AgentDetail, status_code=201)
async def create_agent(
    payload: CreateAgentRequest,
    request: Request,
) -> AgentDetail:
    return _state(request).agent_service.create_agent(payload)


@router.get("/{agent_id}", response_model=AgentDetail)
async def get_agent(
    agent_id: str,
    request: Request,
    session_id: Annotated[str | None, Query()] = None,
    include_turns: Annotated[bool, Query()] = True,
    turn_limit: Annotated[int, Query(ge=1, le=500)] = 10,
    trace_mode: Annotated[TraceMode, Query()] = TraceMode.SUMMARY,
) -> AgentDetail:
    return _state(request).agent_service.get_agent_detail(
        agent_id,
        session_id=session_id,
        include_turns=include_turns,
        turn_limit=turn_limit,
        trace_mode=trace_mode,
    )


@router.patch("/{agent_id}", response_model=AgentDetail)
async def update_agent(
    agent_id: str,
    payload: UpdateAgentRequest,
    request: Request,
) -> AgentDetail:
    return await _state(request).agent_service.update_agent(agent_id, payload)


@router.post("/{agent_id}/clone", response_model=AgentDetail, status_code=201)
async def clone_agent(
    agent_id: str,
    request: Request,
    payload: Annotated[CloneAgentRequest | None, Body()] = None,
) -> AgentDetail:
    return _state(request).agent_service.clone_agent(agent_id, payload or CloneAgentRequest())


@router.post("/{agent_id}/send", response_model=SendMessageResponse)
async def send_message(
    agent_id: str,
    payload: SendMessageRequest,
    request: Request,
    response: Response,
) -> SendMessageResponse:
    res = await _state(request).agent_service.send_message(agent_id, payload)
    response.status_code = 200 if (payload.wait and not res.timed_out) else 202
    return res


@router.post("/{agent_id}/cancel", response_model=CancelAgentResponse)
async def cancel_agent(
    agent_id: str,
    request: Request,
    payload: Annotated[CancelAgentRequest | None, Body()] = None,
) -> CancelAgentResponse:
    req = payload or CancelAgentRequest()
    return await _state(request).agent_service.cancel_agent(agent_id, reason=req.reason)


@router.post("/{agent_id}/close", response_model=AgentSummary)
async def close_agent(agent_id: str, request: Request) -> AgentSummary:
    return await _state(request).agent_service.close_agent(agent_id)


@router.post("/{agent_id}/reopen", response_model=AgentSummary)
async def reopen_agent(agent_id: str, request: Request) -> AgentSummary:
    return await _state(request).agent_service.reopen_agent(agent_id)


@router.delete("/{agent_id}", response_model=DeleteAgentResponse)
async def delete_agent(agent_id: str, request: Request) -> DeleteAgentResponse:
    return await _state(request).agent_service.delete_agent(agent_id)


@router.get("/{agent_id}/messages", response_model=MessagesResponse)
async def get_messages(
    agent_id: str,
    request: Request,
    session_id: Annotated[str | None, Query()] = None,
    turn_id: Annotated[str | None, Query()] = None,
    before_turn_id: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    include_trace: Annotated[bool, Query()] = True,
    trace_mode: Annotated[TraceMode | None, Query()] = None,
) -> MessagesResponse:
    return _state(request).agent_service.get_messages(
        agent_id,
        session_id=session_id,
        turn_id=turn_id,
        before_turn_id=before_turn_id,
        limit=limit,
        offset=offset,
        include_trace=include_trace,
        trace_mode=trace_mode,
    )


@router.post("/{agent_id}/uploads", response_model=UploadAttachmentResponse, status_code=201)
async def upload_agent_attachment(
    agent_id: str,
    file: UploadFile,
    request: Request,
) -> UploadAttachmentResponse:
    st = _state(request)
    try:
        # 1. Preflight check under agent_lock
        async with st.agent_service.agent_lock(agent_id):
            st.agent_service.assert_idle_and_open_locked(agent_id)

        # 2. Stream 64 KiB chunks into .staging/ OUTSIDE lock (zero lock blocking during I/O)
        staged = await st.upload_store.stage_async_reader(
            read_chunk=file.read,
            filename=file.filename,
            content_type=file.content_type,
        )

        # 3. Re-acquire agent_lock, re-verify idle/open/not-deleted, then atomic os.replace
        try:
            async with st.agent_service.agent_lock(agent_id):
                st.agent_service.assert_idle_and_open_locked(agent_id)
                return st.upload_store.finalize_staged_upload(
                    staged.staging_path,
                    agent_id,
                    staged.safe_filename,
                    size_bytes=staged.size_bytes,
                    mime_type=staged.mime_type,
                )
        except BaseException:
            st.upload_store.discard_staged_upload(staged.staging_path)
            raise
    finally:
        await file.close()


@router.post("/{agent_id}/turns/{turn_id}/retry", response_model=SendMessageResponse)
async def retry_turn(
    agent_id: str,
    turn_id: str,
    request: Request,
    response: Response,
    payload: Annotated[RetryTurnRequest | None, Body()] = None,
) -> SendMessageResponse:
    req = payload or RetryTurnRequest()
    res = await _state(request).agent_service.retry_turn(agent_id, turn_id, req)
    response.status_code = 200 if (req.wait and not res.timed_out) else 202
    return res


@router.get("/{agent_id}/wait", response_model=WaitTurnResponse)
async def wait_for_turn(
    agent_id: str,
    request: Request,
    turn_id: Annotated[str | None, Query()] = None,
    timeout_sec: Annotated[float, Query(ge=MIN_WAIT_TIMEOUT_SEC, le=MAX_WAIT_TIMEOUT_SEC)] = 300.0,
) -> WaitTurnResponse:
    return await _state(request).agent_service.wait_for_turn(
        agent_id, turn_id=turn_id, timeout_sec=timeout_sec
    )
