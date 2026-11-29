"""REST routes for global Hub settings (GET/PUT /api/settings)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter, Request

from agy_hub.logic.models import HubSettings, UpdateHubSettingsRequest

if TYPE_CHECKING:
    from agy_hub.api.app import HubAppState

router = APIRouter(prefix="/api", tags=["settings"])


def _state(request: Request) -> HubAppState:
    state: HubAppState = request.app.state.hub
    return state


@router.get("/settings", response_model=HubSettings)
async def get_settings(request: Request) -> HubSettings:
    return _state(request).settings_service.get_settings()


@router.put("/settings", response_model=HubSettings)
async def update_settings(
    payload: UpdateHubSettingsRequest,
    request: Request,
) -> HubSettings:
    return _state(request).settings_service.update_settings(payload)
