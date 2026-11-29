"""Business service for global Hub settings & durable SSE notifications."""

from __future__ import annotations

from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import HubEvent, HubSettings, UpdateHubSettingsRequest
from agy_hub.logic.sqlite_store import SQLiteStore


class SettingsService:
    """Reads and updates global Hub settings with durable SSE broadcast."""

    def __init__(self, *, store: SQLiteStore, event_bus: EventBus) -> None:
        self._store = store
        self._event_bus = event_bus

    def get_settings(self) -> HubSettings:
        return HubSettings(system_prompt_mode=self._store.get_system_prompt_mode())

    def update_settings(self, req: UpdateHubSettingsRequest) -> HubSettings:
        self._store.set_system_prompt_mode(req.system_prompt_mode)
        settings = HubSettings(system_prompt_mode=req.system_prompt_mode)
        self._event_bus.publish_durable(
            HubEvent(
                type="settings.updated",
                agent_id=None,
                turn_id=None,
                payload={"settings": settings.model_dump(mode="json")},
            )
        )
        return settings
