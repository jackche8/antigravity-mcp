"""Business service for Project CRUD, non-empty delete protection & SSE notifications."""

from __future__ import annotations

from pathlib import Path

from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    DeleteProjectResponse,
    EnsureProjectRequest,
    EnsureProjectResponse,
    HubError,
    HubEvent,
    Project,
    ProjectListResponse,
    UpdateProjectRequest,
)
from agy_hub.logic.sqlite_store import SQLiteStore


def _project_not_found(project_id: str) -> HubError:
    return HubError(
        "PROJECT_NOT_FOUND",
        f"Project '{project_id}' was not found.",
        status_code=404,
        details={"project_id": project_id},
    )


class ProjectService:
    """Orchestrates project lifecycle, rename rules, non-empty deletion guard & durable SSE."""

    def __init__(self, *, store: SQLiteStore, event_bus: EventBus) -> None:
        self._store = store
        self._event_bus = event_bus

    def list_projects(self) -> ProjectListResponse:
        items = self._store.list_projects()
        return ProjectListResponse(items=items, total=len(items))

    def get_project(self, project_id: str) -> Project:
        project = self._store.get_project(project_id)
        if project is None:
            raise _project_not_found(project_id)
        return project

    def ensure_project(self, req: EnsureProjectRequest) -> EnsureProjectResponse:
        """Register a local directory as a project (idempotent; NEVER overwrites existing name)."""
        resolved_cwd = Path(req.cwd).expanduser().resolve()
        if not resolved_cwd.is_dir():
            raise HubError(
                "INVALID_CWD",
                f"Project directory does not exist or is not a directory: {req.cwd}",
                status_code=400,
                details={"cwd": req.cwd},
            )
        project, created = self._store.ensure_project(cwd=str(resolved_cwd), name=req.name)
        if created:
            self._event_bus.publish_durable(
                HubEvent(
                    type="project.created",
                    agent_id=None,
                    turn_id=None,
                    payload={"project": project.model_dump(mode="json")},
                )
            )
        return EnsureProjectResponse(project=project, created=created)

    def update_project(self, project_id: str, req: UpdateProjectRequest) -> Project:
        cur = self.get_project(project_id)
        if req.cwd is not None:
            cur_cwd = Path(cur.cwd).expanduser().resolve()
            req_cwd = Path(req.cwd).expanduser().resolve()
            if req_cwd != cur_cwd:
                raise HubError(
                    "CWD_IMMUTABLE",
                    "Project cwd cannot be changed via PATCH.",
                    status_code=422,
                    details={"current_cwd": str(cur_cwd), "requested_cwd": req.cwd},
                )

        if req.name is None:
            return cur

        updated = self._store.update_project(project_id, name=req.name)
        if updated is None:
            raise _project_not_found(project_id)
        self._event_bus.publish_durable(
            HubEvent(
                type="project.updated",
                agent_id=None,
                turn_id=None,
                payload={"project": updated.model_dump(mode="json")},
            )
        )
        return updated

    def delete_project(self, project_id: str) -> DeleteProjectResponse:
        self.get_project(project_id)
        deleted = self._store.delete_project(project_id)
        if not deleted:
            raise _project_not_found(project_id)
        self._event_bus.publish_durable(
            HubEvent(
                type="project.deleted",
                agent_id=None,
                turn_id=None,
                payload={"project_id": project_id},
            )
        )
        return DeleteProjectResponse(deleted=True, project_id=project_id)
