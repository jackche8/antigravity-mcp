"""Business service for reusable Role Preset CRUD & MCP catalog resolution."""

from __future__ import annotations

from pathlib import Path

from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    CreatePresetRequest,
    DeletePresetResponse,
    HubError,
    HubEvent,
    Origin,
    Preset,
    PresetListResponse,
    UpdatePresetRequest,
    merge_custom_mcp_secrets,
    new_id,
)
from agy_hub.logic.sdk_adapter import hub_catalog_ref_to_sdk, sdk_catalog_ref_to_hub
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_sdk.catalog import DEFAULT_AGENT_TOOLS, DEFAULT_MODEL, validate_builtin_tools
from agy_sdk.mcp_catalog import dedupe_catalog_refs, resolve_mcp_server_names


class PresetService:
    """Orchestrates Preset lifecycle, catalog resolution, and SSE notifications."""

    def __init__(
        self,
        *,
        store: SQLiteStore,
        event_bus: EventBus,
        global_gemini_dir: Path,
    ) -> None:
        self._store = store
        self._event_bus = event_bus
        self._global_gemini_dir = global_gemini_dir

    def seed_defaults(self) -> list[Preset]:
        return self._store.seed_default_presets_if_empty()

    def list_presets(self, *, created_by: Origin | None = None) -> PresetListResponse:
        items = self._store.list_presets(created_by=created_by)
        return PresetListResponse(items=items, total=len(items))

    def get_preset(self, preset_id: str) -> Preset:
        preset = self._store.get_preset(preset_id)
        if preset is None:
            raise HubError(
                "PRESET_NOT_FOUND",
                f"Preset '{preset_id}' was not found.",
                status_code=404,
                details={"preset_id": preset_id},
            )
        return preset

    def create_preset(self, req: CreatePresetRequest) -> Preset:
        model = (req.model or DEFAULT_MODEL).strip() or DEFAULT_MODEL
        tools = validate_builtin_tools(
            req.tools if req.tools is not None else list(DEFAULT_AGENT_TOOLS)
        )
        sdk_refs = [hub_catalog_ref_to_sdk(r) for r in req.catalog_refs]
        if req.mcp_server_names:
            cwd_path = Path(req.cwd) if req.cwd else None
            sdk_refs.extend(
                resolve_mcp_server_names(req.mcp_server_names, self._global_gemini_dir, cwd_path)
            )
        refs = [sdk_catalog_ref_to_hub(r) for r in dedupe_catalog_refs(sdk_refs)]
        stored_mcps = merge_custom_mcp_secrets(req.mcp_servers, [])

        preset = self._store.create_preset(
            preset_id=new_id("preset"),
            name=req.name,
            description=req.description,
            model=model,
            exclude_default_components=req.exclude_default_components,
            system_prompt=req.system_prompt,
            tools=tools,
            inherit_mcp=req.inherit_mcp,
            catalog_refs=refs,
            mcp_servers=stored_mcps,
            created_by=req.created_by,
        )
        self._event_bus.publish_durable(
            HubEvent(
                type="preset.created",
                agent_id=None,
                turn_id=None,
                payload={"preset": preset.model_dump(mode="json")},
            )
        )
        return preset

    def update_preset(self, preset_id: str, req: UpdatePresetRequest) -> Preset:
        existing_rec = self._store.get_preset_with_secrets(preset_id)
        if existing_rec is None:
            raise HubError(
                "PRESET_NOT_FOUND",
                f"Preset '{preset_id}' was not found.",
                status_code=404,
                details={"preset_id": preset_id},
            )
        cur = existing_rec.preset
        name = req.name if req.name is not None else cur.name
        description = req.description if req.description is not None else cur.description
        model = (req.model.strip() or cur.model) if req.model is not None else cur.model
        exclude_default = (
            req.exclude_default_components
            if req.exclude_default_components is not None
            else cur.exclude_default_components
        )
        system_prompt = req.system_prompt if req.system_prompt is not None else cur.system_prompt
        tools = validate_builtin_tools(req.tools) if req.tools is not None else list(cur.tools)
        inherit_mcp = req.inherit_mcp if req.inherit_mcp is not None else cur.inherit_mcp

        raw_refs = (
            list(req.catalog_refs) if req.catalog_refs is not None else list(cur.catalog_refs)
        )
        sdk_refs = [hub_catalog_ref_to_sdk(r) for r in raw_refs]
        if req.mcp_server_names is not None:
            cwd_path = Path(req.cwd) if req.cwd else None
            sdk_refs.extend(
                resolve_mcp_server_names(req.mcp_server_names, self._global_gemini_dir, cwd_path)
            )
        refs = [sdk_catalog_ref_to_hub(r) for r in dedupe_catalog_refs(sdk_refs)]

        stored_mcps = (
            merge_custom_mcp_secrets(req.mcp_servers, existing_rec.stored_mcp_servers)
            if req.mcp_servers is not None
            else list(existing_rec.stored_mcp_servers)
        )

        updated = self._store.update_preset(
            preset_id,
            name=name,
            description=description,
            model=model,
            exclude_default_components=exclude_default,
            system_prompt=system_prompt,
            tools=tools,
            inherit_mcp=inherit_mcp,
            catalog_refs=refs,
            mcp_servers=stored_mcps,
        )
        assert updated is not None
        self._event_bus.publish_durable(
            HubEvent(
                type="preset.updated",
                agent_id=None,
                turn_id=None,
                payload={"preset": updated.model_dump(mode="json")},
            )
        )
        return updated

    def delete_preset(self, preset_id: str) -> DeletePresetResponse:
        deleted = self._store.delete_preset(preset_id)
        if not deleted:
            raise HubError(
                "PRESET_NOT_FOUND",
                f"Preset '{preset_id}' was not found.",
                status_code=404,
                details={"preset_id": preset_id},
            )
        self._event_bus.publish_durable(
            HubEvent(
                type="preset.deleted",
                agent_id=None,
                turn_id=None,
                payload={"preset_id": preset_id},
            )
        )
        return DeletePresetResponse(deleted=True, preset_id=preset_id)
