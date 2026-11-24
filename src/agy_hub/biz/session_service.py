"""Business service for per-Agent multi-session management coordinated via AgentService lock."""

from __future__ import annotations

from contextlib import suppress

from agy_hub.biz.agent_service import AgentService
from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    AgentDetail,
    AgentStatus,
    CreateSessionRequest,
    DeleteSessionResponse,
    HubError,
    HubEvent,
    SessionListResponse,
    SessionSummary,
    TraceMode,
)
from agy_hub.logic.sqlite_store import SQLiteStore


def _session_not_found(agent_id: str, session_id: str) -> HubError:
    return HubError(
        "SESSION_NOT_FOUND",
        f"Session '{session_id}' was not found for agent '{agent_id}'.",
        status_code=404,
        details={"agent_id": agent_id, "session_id": session_id},
    )


class SessionService:
    """Manages Hub-scoped conversation sessions per Agent using AgentService's single lock/pool."""

    def __init__(
        self,
        *,
        store: SQLiteStore,
        event_bus: EventBus,
        agent_service: AgentService,
    ) -> None:
        self._store = store
        self._event_bus = event_bus
        self._agent_service = agent_service

    def list_sessions(self, agent_id: str, *, q: str | None = None) -> SessionListResponse:
        agent = self._agent_service.get_agent_detail(agent_id, include_turns=False)
        items = self._store.list_sessions(agent_id, q=q)
        return SessionListResponse(
            agent_id=agent_id,
            active_session_id=agent.active_session_id,
            items=items,
            total=len(items),
        )

    async def create_session(
        self, agent_id: str, req: CreateSessionRequest
    ) -> SessionSummary:
        async with self._agent_service.agent_lock(agent_id):
            cur = self._agent_service.assert_idle_and_open_locked(agent_id)
            evicted = self._agent_service.pop_live_client_locked(agent_id)
            reset_status = (
                AgentStatus.IDLE
                if cur.status in (AgentStatus.INTERRUPTED, AgentStatus.ERROR)
                else None
            )
            reset_step = "新会话就绪，等待指令" if reset_status is not None else None
            session = self._store.create_session(
                agent_id=agent_id,
                title=req.title,
                activate=True,
                status=reset_status,
                active_step=reset_step,
            )
            updated_agent = self._store.get_agent(agent_id)
            assert updated_agent is not None
            self._event_bus.publish_durable(
                HubEvent(
                    type="session.created",
                    agent_id=agent_id,
                    payload={
                        "session": session.model_dump(mode="json"),
                        "agent": updated_agent.model_dump(mode="json"),
                    },
                )
            )

        if evicted is not None:
            with suppress(Exception):
                await evicted.close()
        return session

    async def activate_session(
        self,
        agent_id: str,
        session_id: str,
        *,
        turn_limit: int = 10,
        trace_mode: TraceMode = TraceMode.SUMMARY,
    ) -> AgentDetail:
        async with self._agent_service.agent_lock(agent_id):
            cur = self._agent_service.assert_idle_and_open_locked(agent_id)
            if self._store.get_session(agent_id, session_id) is None:
                raise _session_not_found(agent_id, session_id)
            evicted = self._agent_service.pop_live_client_locked(agent_id)
            reset_status = (
                AgentStatus.IDLE
                if cur.status in (AgentStatus.INTERRUPTED, AgentStatus.ERROR)
                else None
            )
            reset_step = "已切换会话，等待指令" if reset_status is not None else None
            activated = self._store.activate_session(
                agent_id,
                session_id,
                status=reset_status,
                active_step=reset_step,
            )
            if activated is None:
                raise _session_not_found(agent_id, session_id)
            updated_agent = self._store.get_agent(agent_id)
            assert updated_agent is not None
            self._event_bus.publish_durable(
                HubEvent(
                    type="session.activated",
                    agent_id=agent_id,
                    payload={
                        "session": activated.model_dump(mode="json"),
                        "agent": updated_agent.model_dump(mode="json"),
                    },
                )
            )
            detail = self._agent_service.get_agent_detail(
                agent_id, turn_limit=turn_limit, trace_mode=trace_mode
            )

        if evicted is not None:
            with suppress(Exception):
                await evicted.close()
        return detail

    async def delete_session(
        self, agent_id: str, session_id: str
    ) -> DeleteSessionResponse:
        async with self._agent_service.agent_lock(agent_id):
            cur = self._agent_service.assert_not_running_locked(agent_id)
            if self._store.get_session(agent_id, session_id) is None:
                raise _session_not_found(agent_id, session_id)
            if cur.active_session_id == session_id:
                raise HubError(
                    "SESSION_ACTIVE",
                    f"Session '{session_id}' is currently active and cannot be deleted.",
                    status_code=409,
                    details={"agent_id": agent_id, "session_id": session_id},
                )
            deleted = self._store.delete_session(agent_id, session_id)
            if not deleted:
                raise _session_not_found(agent_id, session_id)
            remaining = self._store.count_sessions(agent_id)
            self._event_bus.publish_durable(
                HubEvent(
                    type="session.deleted",
                    agent_id=agent_id,
                    payload={
                        "agent_id": agent_id,
                        "session_id": session_id,
                        "session_count": remaining,
                    },
                )
            )
            return DeleteSessionResponse(deleted=True, agent_id=agent_id, session_id=session_id)
