"""REST routes for live `agy` CLI version status, updates & ACP process switching."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Body, Request

from agy_hub.logic.models import (
    InterruptResumeProcessesRequest,
    ProcessActionResponse,
    RecycleProcessesRequest,
    RuntimeCheckTrigger,
    RuntimeSnapshot,
    RuntimeUpdateResponse,
)

if TYPE_CHECKING:
    from agy_hub.api.app import HubAppState

router = APIRouter(prefix="/api/runtime", tags=["runtime"])


def _state(request: Request) -> HubAppState:
    state: HubAppState = request.app.state.hub
    return state


@router.get("", response_model=RuntimeSnapshot)
async def get_runtime(request: Request) -> RuntimeSnapshot:
    return await _state(request).runtime_service.get_snapshot()


@router.post("/update", response_model=RuntimeUpdateResponse)
async def update_runtime(request: Request) -> RuntimeUpdateResponse:
    return await _state(request).runtime_service.check_and_update(
        trigger=RuntimeCheckTrigger.MANUAL
    )


@router.post("/processes/recycle", response_model=ProcessActionResponse)
async def recycle_runtime_processes(
    request: Request,
    payload: Annotated[RecycleProcessesRequest | None, Body()] = None,
) -> ProcessActionResponse:
    req = payload or RecycleProcessesRequest()
    return await _state(request).runtime_service.recycle_idle_processes(agent_ids=req.agent_ids)


@router.post("/processes/interrupt-resume", response_model=ProcessActionResponse)
async def interrupt_resume_runtime_processes(
    request: Request,
    payload: Annotated[InterruptResumeProcessesRequest | None, Body()] = None,
) -> ProcessActionResponse:
    req = payload or InterruptResumeProcessesRequest()
    return await _state(request).runtime_service.interrupt_and_resume_processes(
        agent_ids=req.agent_ids,
        source=req.source,
    )
