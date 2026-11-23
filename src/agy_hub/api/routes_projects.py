"""REST routes for Project CRUD and loopback-restricted local directory browsing."""

from __future__ import annotations

import asyncio
import ipaddress
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Query, Request, Response

from agy_hub.logic.fs_browser import list_directories
from agy_hub.logic.models import (
    DeleteProjectResponse,
    EnsureProjectRequest,
    EnsureProjectResponse,
    FsListResponse,
    HubError,
    Project,
    ProjectListResponse,
    UpdateProjectRequest,
)

if TYPE_CHECKING:
    from agy_hub.api.app import HubAppState

router = APIRouter(prefix="/api", tags=["projects"])


def _state(request: Request) -> HubAppState:
    state: HubAppState = request.app.state.hub
    return state


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    cleaned = host.strip().lower()
    if cleaned in ("localhost", "testclient"):
        return True
    if "%" in cleaned:
        cleaned = cleaned.split("%", 1)[0]
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _assert_loopback_client(request: Request) -> None:
    if request.client is None or not _is_loopback_host(request.client.host):
        raise HubError(
            "FORBIDDEN_NON_LOOPBACK",
            "Filesystem directory browsing is restricted to loopback clients.",
            status_code=403,
            details={"client": request.client.host if request.client else None},
        )


@router.get("/projects", response_model=ProjectListResponse)
async def list_projects(request: Request) -> ProjectListResponse:
    return _state(request).project_service.list_projects()


@router.post("/projects", response_model=EnsureProjectResponse)
async def ensure_project(
    payload: EnsureProjectRequest,
    request: Request,
    response: Response,
) -> EnsureProjectResponse:
    res = _state(request).project_service.ensure_project(payload)
    response.status_code = 201 if res.created else 200
    return res


@router.patch("/projects/{project_id}", response_model=Project)
async def update_project(
    project_id: str,
    payload: UpdateProjectRequest,
    request: Request,
) -> Project:
    return _state(request).project_service.update_project(project_id, payload)


@router.delete("/projects/{project_id}", response_model=DeleteProjectResponse)
async def delete_project(project_id: str, request: Request) -> DeleteProjectResponse:
    return _state(request).project_service.delete_project(project_id)


@router.get("/fs/list", response_model=FsListResponse)
async def list_fs_directories(
    request: Request,
    path: Annotated[str | None, Query()] = None,
    include_hidden: Annotated[bool, Query()] = False,
) -> FsListResponse:
    _assert_loopback_client(request)
    return await asyncio.to_thread(list_directories, path, include_hidden=include_hidden)
