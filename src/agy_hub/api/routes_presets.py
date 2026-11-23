"""REST routes for reusable Role Preset CRUD."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Query, Request

from agy_hub.logic.models import (
    CreatePresetRequest,
    DeletePresetResponse,
    Origin,
    Preset,
    PresetListResponse,
    UpdatePresetRequest,
)

if TYPE_CHECKING:
    from agy_hub.api.app import HubAppState

router = APIRouter(prefix="/api/presets", tags=["presets"])


def _state(request: Request) -> HubAppState:
    state: HubAppState = request.app.state.hub
    return state


@router.get("", response_model=PresetListResponse)
async def list_presets(
    request: Request,
    created_by: Annotated[Origin | None, Query()] = None,
) -> PresetListResponse:
    return _state(request).preset_service.list_presets(created_by=created_by)


@router.get("/{preset_id}", response_model=Preset)
async def get_preset(preset_id: str, request: Request) -> Preset:
    return _state(request).preset_service.get_preset(preset_id)


@router.post("", response_model=Preset, status_code=201)
async def create_preset(payload: CreatePresetRequest, request: Request) -> Preset:
    return _state(request).preset_service.create_preset(payload)


@router.patch("/{preset_id}", response_model=Preset)
async def update_preset(
    preset_id: str, payload: UpdatePresetRequest, request: Request
) -> Preset:
    return _state(request).preset_service.update_preset(preset_id, payload)


@router.delete("/{preset_id}", response_model=DeletePresetResponse)
async def delete_preset(preset_id: str, request: Request) -> DeletePresetResponse:
    return _state(request).preset_service.delete_preset(preset_id)
