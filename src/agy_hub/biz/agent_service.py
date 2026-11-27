"""Business orchestration for persistent Agents, deadlock-free turn dispatch & ACP recovery."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agy_hub.logic.compact_prompt import build_seeded_prompt
from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.migrations import derive_session_title
from agy_hub.logic.models import (
    AgentDetail,
    AgentListResponse,
    AgentStatus,
    AgentSummary,
    CancelAgentResponse,
    CloneAgentRequest,
    CreateAgentRequest,
    DeleteAgentResponse,
    ErrorDetail,
    HubError,
    HubEvent,
    McpCatalogRef,
    McpServerStored,
    MessagesResponse,
    Origin,
    RetryTurnRequest,
    SendMessageRequest,
    SendMessageResponse,
    ThinkingBlock,
    TokenUsage,
    ToolCallRecord,
    ToolCallStatus,
    TraceMode,
    Turn,
    TurnStatus,
    UpdateAgentRequest,
    WaitTurnResponse,
    build_wait_command,
    merge_custom_mcp_secrets,
    new_id,
    utc_now_iso,
)
from agy_hub.logic.sdk_adapter import (
    hub_catalog_ref_to_sdk,
    hub_mcp_server_to_sdk,
    hub_token_usage_to_sdk,
    sdk_catalog_ref_to_hub,
    sdk_token_usage_to_hub,
)
from agy_hub.logic.sqlite_store import AgentRecordWithSecrets, SQLiteStore
from agy_hub.logic.trace_projection import project_tool_call, project_turn, project_turns
from agy_hub.logic.upload_store import UploadStore
from agy_sdk.acp_client import AcpClient, apply_usage_snapshot, parse_acp_update
from agy_sdk.catalog import (
    DEFAULT_AGENT_TOOLS,
    DEFAULT_MODEL,
    TOOL_PROFILES,
    validate_builtin_tools,
)
from agy_sdk.errors import AcpError, AcpProcessExitedError, AcpRpcError, AgySdkError
from agy_sdk.mcp_catalog import dedupe_catalog_refs, resolve_mcp_server_names
from agy_sdk.profile_store import ProfileStore

_TERMINAL_TURN_STATUSES: frozenset[TurnStatus] = frozenset(
    {TurnStatus.COMPLETED, TurnStatus.CANCELLED, TurnStatus.ERROR}
)
_AUTO_TITLE_PLACEHOLDERS: frozenset[str] = frozenset({"新对话", "初始会话"})


@dataclass(frozen=True)
class CompactAcpHandle:
    """Non-mutating ACP handle acquired by CompactService for in-place summarization."""

    client: AcpClient
    acp_session_id: str
    is_fallback: bool
    is_ephemeral: bool


@dataclass(frozen=True)
class CancelTarget:
    """Snapshot of an active turn or non-turn operation to cancel outside `agent_lock`."""

    turn_id: str | None
    task: asyncio.Task[None] | None
    client: AcpClient | None
    session_id: str | None


@dataclass(frozen=True)
class LiveAcpProcessEntry:
    """Read-only live snapshot of an alive pooled `agy acp` subprocess."""

    agent_id: str
    pid: int
    server_version: str | None
    is_running: bool
    active_turn_id: str | None
    live_elapsed_ms: int


def _ready_step(tools: Sequence[str]) -> str:
    return "纯对话模式就绪 (0 工具)" if not tools else f"已就绪 · {len(tools)} 个工具"


def _summarize_thinking(content: str) -> str:
    for line in content.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:60] + ("…" if len(stripped) > 60 else "")
    return "思考中…"


def _not_found(agent_id: str) -> HubError:
    return HubError(
        "AGENT_NOT_FOUND",
        f"Agent '{agent_id}' was not found.",
        status_code=404,
        details={"agent_id": agent_id},
    )


class AgentService:
    """Single source of truth for persistent Agent lifecycles, ACP sessions & turn streams."""

    def __init__(
        self,
        *,
        store: SQLiteStore,
        profile_store: ProfileStore,
        event_bus: EventBus,
        global_gemini_dir: Path,
        agy_bin: str = "agy",
        control_rpc_timeout_sec: float = 30.0,
        cancel_grace_timeout_sec: float = 5.0,
        terminate_grace_sec: float = 2.0,
        acp_command_override: Sequence[str] | None = None,
        upload_store: UploadStore | None = None,
    ) -> None:
        self._store = store
        self._profile_store = profile_store
        self._event_bus = event_bus
        self._global_gemini_dir = global_gemini_dir
        self._agy_bin = agy_bin
        self._control_rpc_timeout_sec = control_rpc_timeout_sec
        self._cancel_grace_timeout_sec = cancel_grace_timeout_sec
        self._terminate_grace_sec = terminate_grace_sec
        self._acp_command_override = (
            list(acp_command_override) if acp_command_override is not None else None
        )
        self._upload_store = upload_store

        # Short-hold per-agent lock: NEVER held across session/prompt, cancel wait, or wait_for_turn
        self._agent_locks: dict[str, asyncio.Lock] = {}
        self._acp_pool: dict[str, AcpClient] = {}
        self._active_tasks: dict[str, asyncio.Task[None]] = {}
        self._active_turn_ids: dict[str, str] = {}
        self._active_started_mono: dict[str, float] = {}
        self._turn_cancel_events: dict[str, asyncio.Event] = {}
        self._cancel_reasons: dict[str, str] = {}
        self._active_cancel_events: dict[str, asyncio.Event] = {}
        self._active_cancel_reasons: dict[str, str] = {}
        self._active_operation_acp: dict[str, tuple[AcpClient, str]] = {}
        self._turn_waiters: dict[str, set[asyncio.Event]] = {}
        self._agent_waiters: dict[str, set[asyncio.Event]] = {}
        self._deleted_agents: set[str] = set()
        self._busy_operations: dict[str, tuple[str, str]] = {}
        self._inflight_prewarms: dict[str, set[asyncio.Task[AcpClient]]] = {}
        self._on_pool_changed_callbacks: list[Callable[[], None]] = []
        self._on_agent_cleanup_callbacks: list[Callable[[str], None]] = []
        self._shutting_down = False

    @property
    def is_shutting_down(self) -> bool:
        return self._shutting_down

    @property
    def active_session_count(self) -> int:
        return sum(1 for client in self._acp_pool.values() if client.is_alive)

    def _lock_for(self, agent_id: str) -> asyncio.Lock:
        lock = self._agent_locks.get(agent_id)
        if lock is None:
            lock = asyncio.Lock()
            self._agent_locks[agent_id] = lock
        return lock

    # ------------------------------------------------------------------
    # Single-Lock / Single-Pool Cross-Service Coordination Primitives
    # ------------------------------------------------------------------

    def agent_lock(self, agent_id: str) -> asyncio.Lock:
        """Return the shared per-agent short-hold lock owned by AgentService."""
        return self._lock_for(agent_id)

    def is_busy_operation_locked(self, agent_id: str) -> bool:
        """Return True when an exclusive non-turn operation (e.g. MCP prewarm) holds the slot."""
        return agent_id in self._busy_operations

    def assert_no_busy_operation_locked(self, agent_id: str) -> None:
        """Raise 409 AGENT_BUSY if an exclusive operation (e.g. MCP prewarm) is in flight."""
        busy = self._busy_operations.get(agent_id)
        if busy is not None:
            _token, label = busy
            raise HubError(
                "AGENT_BUSY",
                f"Agent '{agent_id}' is busy with '{label}'; wait for it to finish.",
                status_code=409,
                details={"agent_id": agent_id, "operation": label},
            )

    def begin_busy_operation_locked(self, agent_id: str, label: str) -> str:
        """Reserve exclusive non-turn operation slot under `agent_lock`; returns release token."""
        self.assert_no_busy_operation_locked(agent_id)
        token = new_id("op")
        self._busy_operations[agent_id] = (token, label)
        return token

    def end_busy_operation_locked(self, agent_id: str, token: str) -> None:
        """Release exclusive operation slot under `agent_lock` if token still matches."""
        cur = self._busy_operations.get(agent_id)
        if cur is not None and cur[0] == token:
            self._busy_operations.pop(agent_id, None)

    async def end_busy_operation(self, agent_id: str, token: str) -> None:
        """Acquire `agent_lock` (if still present) and release exclusive operation slot cleanly."""
        lock = self._agent_locks.get(agent_id)
        if lock is None:
            self.end_busy_operation_locked(agent_id, token)
            return
        async with lock:
            self.end_busy_operation_locked(agent_id, token)

    def has_live_task_locked(self, agent_id: str) -> bool:
        """Return True if a turn or active operation task is still running for `agent_id`."""
        task = self._active_tasks.get(agent_id)
        return task is not None and not task.done()

    def get_active_turn_id_locked(self, agent_id: str) -> str | None:
        """Return active turn_id if a turn task is running (None if idle or compacting)."""
        if not self.has_live_task_locked(agent_id):
            return None
        return self._active_turn_ids.get(agent_id)

    def assert_not_running_locked(self, agent_id: str) -> AgentSummary:
        """Verify agent exists (not deleted) and is not running/busy; call under agent_lock."""
        cur = self._require_record(agent_id).summary
        self.assert_no_busy_operation_locked(agent_id)
        has_live_task = self.has_live_task_locked(agent_id)
        if cur.status == AgentStatus.RUNNING or has_live_task:
            busy_op = (
                f"turn '{cur.active_turn_id}'" if cur.active_turn_id else "an active operation"
            )
            raise HubError(
                "AGENT_BUSY",
                f"Agent '{agent_id}' is running {busy_op}; cancel first.",
                status_code=409,
                details={"agent_id": agent_id, "active_turn_id": cur.active_turn_id},
            )
        return cur

    def assert_idle_and_open_locked(self, agent_id: str) -> AgentSummary:
        """Verify agent exists, is not CLOSED, and is not RUNNING/busy; call under agent_lock."""
        cur = self._require_record(agent_id).summary
        if cur.status == AgentStatus.CLOSED:
            raise HubError(
                "AGENT_CLOSED",
                f"Agent '{agent_id}' is closed. Reopen it before performing this action.",
                status_code=409,
                details={"agent_id": agent_id},
            )
        self.assert_no_busy_operation_locked(agent_id)
        has_live_task = self.has_live_task_locked(agent_id)
        if cur.status == AgentStatus.RUNNING or has_live_task:
            busy_op = (
                f"turn '{cur.active_turn_id}'" if cur.active_turn_id else "an active operation"
            )
            raise HubError(
                "AGENT_BUSY",
                f"Agent '{agent_id}' is running {busy_op}; cancel first.",
                status_code=409,
                details={"agent_id": agent_id, "active_turn_id": cur.active_turn_id},
            )
        return cur

    def add_on_pool_changed(self, callback: Callable[[], None]) -> None:
        """Register an observer notified whenever live ACP pool or active-task state changes."""
        if callback not in self._on_pool_changed_callbacks:
            self._on_pool_changed_callbacks.append(callback)

    def add_on_agent_cleanup(self, callback: Callable[[str], None]) -> None:
        """Register an observer notified when an Agent is closed or deleted to purge memory."""
        if callback not in self._on_agent_cleanup_callbacks:
            self._on_agent_cleanup_callbacks.append(callback)

    def _notify_pool_changed(self) -> None:
        if self._shutting_down:
            return
        for cb in list(self._on_pool_changed_callbacks):
            with suppress(Exception):
                cb()

    def _notify_agent_cleanup(self, agent_id: str) -> None:
        for cb in list(self._on_agent_cleanup_callbacks):
            with suppress(Exception):
                cb(agent_id)

    def _put_pool_client(self, agent_id: str, client: AcpClient) -> None:
        self._acp_pool[agent_id] = client
        self._notify_pool_changed()

    def _evict_pool_client(
        self, agent_id: str, *, expected: AcpClient | None = None
    ) -> AcpClient | None:
        if expected is not None and self._acp_pool.get(agent_id) is not expected:
            return None
        evicted = self._acp_pool.pop(agent_id, None)
        if evicted is not None:
            self._notify_pool_changed()
        return evicted

    def get_live_client_locked(self, agent_id: str) -> AcpClient | None:
        """Return the alive pooled ACP client for `agent_id` if present; call under agent_lock."""
        client = self._acp_pool.get(agent_id)
        return client if (client is not None and client.is_alive) else None

    def pop_live_client_locked(
        self, agent_id: str, *, expected: AcpClient | None = None
    ) -> AcpClient | None:
        """Evict live ACP client from pool under lock; caller MUST close() outside lock."""
        return self._evict_pool_client(agent_id, expected=expected)

    def install_live_client_locked(self, agent_id: str, client: AcpClient) -> bool:
        """Install a prewarmed live client into pool under lock if still open and not shutting down.

        Returns False if shutting down, deleted, closed, or client died; caller MUST close outside
        lock when False is returned.
        """
        if self._shutting_down or agent_id in self._deleted_agents or not client.is_alive:
            return False
        cur = self._store.get_agent(agent_id)
        if cur is None or cur.status == AgentStatus.CLOSED:
            return False
        self._put_pool_client(agent_id, client)
        return True

    def rebuild_profile_for_agent(self, rec: AgentRecordWithSecrets) -> Path:
        """Rebuild isolated `--gemini-dir` profile for `rec` including `disabled_inherited_mcps`."""
        agent = rec.summary
        return self._build_profile_for(
            agent_id=agent.agent_id,
            name=agent.name,
            cwd=Path(agent.cwd),
            system_prompt=agent.system_prompt,
            exclude_default_components=agent.exclude_default_components,
            tools=agent.tools,
            inherit_mcp=agent.inherit_mcp,
            catalog_refs=agent.catalog_refs,
            mcp_servers=rec.stored_mcp_servers,
            disabled_inherited_mcps=agent.disabled_inherited_mcps,
        )

    async def spawn_and_prewarm_acp(
        self, agent_id: str, rec: AgentRecordWithSecrets
    ) -> AcpClient:
        """Spawn and immediately prewarm fresh `agy acp` preserving `conversation_id` history.

        Tracked in `_inflight_prewarms` so `close_agent` / `delete_agent` / `shutdown_all_sessions`
        can cancel & reap the subprocess cleanly with zero orphans. NEVER falls back to
        `session_new` on `session_resume` error so historical `conversation_id` is never lost.
        """
        agent = rec.summary
        profile_dir = self._profile_store.profile_dir(agent_id)

        async def _do_prewarm() -> AcpClient:
            client = AcpClient(
                agy_bin=self._agy_bin,
                profile_dir=profile_dir,
                agent_id=agent_id,
                control_rpc_timeout_sec=self._control_rpc_timeout_sec,
                terminate_grace_sec=self._terminate_grace_sec,
                command_override=self._acp_command_override,
            )
            try:
                await client.start()
                await client.initialize()
                if agent.conversation_id:
                    await client.session_resume(
                        session_id=agent.conversation_id, cwd=agent.cwd, mcp_servers=[]
                    )
                    await client.session_set_model(
                        session_id=agent.conversation_id, model_id=agent.model
                    )
                return client
            except BaseException:
                close_task = asyncio.create_task(client.close(force=True))
                with suppress(BaseException):
                    await asyncio.shield(close_task)
                raise

        task = asyncio.create_task(_do_prewarm(), name=f"prewarm-{agent_id}")
        bucket = self._inflight_prewarms.setdefault(agent_id, set())
        bucket.add(task)
        try:
            return await task
        finally:
            bucket.discard(task)
            if not bucket:
                self._inflight_prewarms.pop(agent_id, None)

    async def cancel_inflight_prewarm_unlocked(self, agent_id: str) -> None:
        """Cancel and await any in-flight ACP prewarm tasks for `agent_id` (zero orphans)."""
        tasks = list(self._inflight_prewarms.get(agent_id, ()))
        if not tasks:
            return
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def list_live_acp_entries(self) -> list[LiveAcpProcessEntry]:
        """Return read-only snapshots of all alive pooled ACP subprocesses (filters dead)."""
        now_mono = time.monotonic()
        entries: list[LiveAcpProcessEntry] = []
        for agent_id, client in list(self._acp_pool.items()):
            if not client.is_alive or client.pid is None:
                continue
            task = self._active_tasks.get(agent_id)
            has_live_task = task is not None and not task.done()
            started_mono = self._active_started_mono.get(agent_id) if has_live_task else None
            live_elapsed_ms = (
                max(0, int((now_mono - started_mono) * 1000)) if started_mono is not None else 0
            )
            entries.append(
                LiveAcpProcessEntry(
                    agent_id=agent_id,
                    pid=client.pid,
                    server_version=client.server_version,
                    is_running=has_live_task,
                    active_turn_id=self._active_turn_ids.get(agent_id) if has_live_task else None,
                    live_elapsed_ms=live_elapsed_ms,
                )
            )
        return entries

    def is_deleted(self, agent_id: str) -> bool:
        """Return True if agent_id has been marked deleted under single-lock lifecycle."""
        return agent_id in self._deleted_agents

    def register_active_operation_locked(
        self, agent_id: str, task: asyncio.Task[None], cancel_ev: asyncio.Event
    ) -> None:
        """Register a non-turn active agent task (e.g. compaction) into unified cancel tracking."""
        self._active_tasks[agent_id] = task
        self._active_started_mono[agent_id] = time.monotonic()
        self._active_cancel_events[agent_id] = cancel_ev
        self._active_cancel_reasons.pop(agent_id, None)
        self._active_operation_acp.pop(agent_id, None)
        self._notify_pool_changed()

    def bind_active_operation_acp_locked(
        self, agent_id: str, task: asyncio.Task[None], client: AcpClient, acp_session_id: str
    ) -> None:
        """Bind exact ACP client & session_id to an active operation for targeted session/cancel."""
        if self._active_tasks.get(agent_id) is task:
            self._active_operation_acp[agent_id] = (client, acp_session_id)

    def get_active_cancel_reason(self, agent_id: str, default: str) -> str:
        """Read cancellation reason recorded for an active non-turn operation."""
        return self._active_cancel_reasons.get(agent_id, default)

    def clear_active_operation_locked(self, agent_id: str, task: asyncio.Task[None]) -> None:
        """Clear non-turn active operation tracking if `task` is still the registered task."""
        if self._active_tasks.get(agent_id) is task:
            self._active_tasks.pop(agent_id, None)
            self._active_started_mono.pop(agent_id, None)
            self._active_cancel_events.pop(agent_id, None)
            self._active_cancel_reasons.pop(agent_id, None)
            self._active_operation_acp.pop(agent_id, None)
            self._notify_pool_changed()

    async def acquire_acp_for_compact(self, agent_id: str) -> CompactAcpHandle:
        """Acquire an ACP handle for compaction WITHOUT mutating DB or emitting session.recreated.

        - Reuses a live pooled client when `conversation_id` is available (`is_ephemeral=False`).
        - Otherwise spawns an ephemeral `AcpClient`: attempts `session/resume` first; falls back
          to a fresh `session/new` (`is_fallback=True`) without touching `sessions.agy_session_id`.
        """
        rec = self._require_record(agent_id)
        agent = rec.summary
        existing = self._acp_pool.get(agent.agent_id)
        if existing is not None and existing.is_alive and agent.conversation_id:
            return CompactAcpHandle(
                client=existing,
                acp_session_id=agent.conversation_id,
                is_fallback=False,
                is_ephemeral=False,
            )

        profile_dir = self._build_profile_for(
            agent_id=agent.agent_id,
            name=agent.name,
            cwd=Path(agent.cwd),
            system_prompt=agent.system_prompt,
            exclude_default_components=agent.exclude_default_components,
            tools=agent.tools,
            inherit_mcp=agent.inherit_mcp,
            catalog_refs=agent.catalog_refs,
            mcp_servers=rec.stored_mcp_servers,
            disabled_inherited_mcps=agent.disabled_inherited_mcps,
        )
        client = AcpClient(
            agy_bin=self._agy_bin,
            profile_dir=profile_dir,
            agent_id=agent.agent_id,
            control_rpc_timeout_sec=self._control_rpc_timeout_sec,
            terminate_grace_sec=self._terminate_grace_sec,
            command_override=self._acp_command_override,
        )
        try:
            await client.start()
            await client.initialize()
            is_fallback = False
            if agent.conversation_id:
                try:
                    sid = await client.session_resume(
                        session_id=agent.conversation_id, cwd=agent.cwd, mcp_servers=[]
                    )
                except AcpRpcError:
                    sid = await client.session_new(cwd=agent.cwd, mcp_servers=[])
                    is_fallback = True
            else:
                sid = await client.session_new(cwd=agent.cwd, mcp_servers=[])
                is_fallback = True

            await client.session_set_model(session_id=sid, model_id=agent.model)
            return CompactAcpHandle(
                client=client,
                acp_session_id=sid,
                is_fallback=is_fallback,
                is_ephemeral=True,
            )
        except BaseException:
            close_task = asyncio.create_task(client.close(force=True))
            with suppress(BaseException):
                await asyncio.shield(close_task)
            raise

    def _require_record(self, agent_id: str) -> AgentRecordWithSecrets:
        rec = (
            None
            if agent_id in self._deleted_agents
            else self._store.get_agent_with_secrets(agent_id)
        )
        if rec is None:
            raise _not_found(agent_id)
        return rec

    def _notify_turn_waiters(self, turn_id: str) -> None:
        for ev in list(self._turn_waiters.get(turn_id, ())):
            ev.set()

    def _notify_agent_waiters(self, agent_id: str) -> None:
        for ev in list(self._agent_waiters.get(agent_id, ())):
            ev.set()

    def _publish_agent_updated(self, summary: AgentSummary) -> None:
        self._event_bus.publish_durable(
            HubEvent(
                type="agent.updated",
                agent_id=summary.agent_id,
                payload={"agent": summary.model_dump(mode="json")},
            )
        )

    def _build_profile_for(
        self,
        *,
        agent_id: str,
        name: str,
        cwd: Path,
        system_prompt: str,
        exclude_default_components: bool,
        tools: Sequence[str],
        inherit_mcp: bool,
        catalog_refs: Sequence[McpCatalogRef],
        mcp_servers: Sequence[McpServerStored],
        disabled_inherited_mcps: Sequence[str] = (),
    ) -> Path:
        return self._profile_store.build_profile(
            agent_id=agent_id,
            name=name,
            cwd=cwd,
            system_prompt=system_prompt,
            exclude_default_components=exclude_default_components,
            tools=tools,
            inherit_mcp=inherit_mcp,
            catalog_refs=[hub_catalog_ref_to_sdk(r) for r in catalog_refs],
            mcp_servers=[hub_mcp_server_to_sdk(s) for s in mcp_servers],
            disabled_inherited_mcps=disabled_inherited_mcps,
        )

    def snapshot_cancel_target_locked(
        self, agent_id: str, cur: AgentSummary, reason: str
    ) -> CancelTarget | None:
        """Capture active task (turn or non-turn operation) to cancel outside lock."""
        task = self._active_tasks.get(agent_id)
        if task is None or task.done():
            return None
        turn_id = cur.active_turn_id or self._active_turn_ids.get(agent_id)
        if turn_id:
            self._cancel_reasons[turn_id] = reason
            ev = self._turn_cancel_events.get(turn_id)
            if ev is not None:
                ev.set()
            return CancelTarget(
                turn_id=turn_id,
                task=task,
                client=self._acp_pool.get(agent_id),
                session_id=cur.conversation_id,
            )

        self._active_cancel_reasons[agent_id] = reason
        op_ev = self._active_cancel_events.get(agent_id)
        if op_ev is not None:
            op_ev.set()
        op_acp = self._active_operation_acp.get(agent_id)
        return CancelTarget(
            turn_id=None,
            task=task,
            client=op_acp[0] if op_acp is not None else self._acp_pool.get(agent_id),
            session_id=op_acp[1] if op_acp is not None else cur.conversation_id,
        )

    # ------------------------------------------------------------------
    # Startup Recovery & Lifespan Shutdown
    # ------------------------------------------------------------------

    def recover_on_startup(self) -> list[HubEvent]:
        return self._store.recover_running_on_startup()

    async def shutdown_all_sessions(self) -> None:
        self._shutting_down = True
        for turn_id, ev in list(self._turn_cancel_events.items()):
            self._cancel_reasons.setdefault(turn_id, "守护进程关闭中止")
            ev.set()
        for aid, ev in list(self._active_cancel_events.items()):
            self._active_cancel_reasons.setdefault(aid, "守护进程关闭中止")
            ev.set()

        tasks = list(self._active_tasks.values())
        prewarm_tasks = [
            pt for bucket in list(self._inflight_prewarms.values()) for pt in list(bucket)
        ]
        clients = list(self._acp_pool.values())
        seen_ids = {id(c) for c in clients}
        for op_client, _sid in list(self._active_operation_acp.values()):
            if id(op_client) not in seen_ids:
                seen_ids.add(id(op_client))
                clients.append(op_client)
        self._acp_pool.clear()
        self._active_started_mono.clear()

        for pt in prewarm_tasks:
            if not pt.done():
                pt.cancel()
        if prewarm_tasks:
            await asyncio.gather(*prewarm_tasks, return_exceptions=True)

        for client in clients:
            with suppress(Exception):
                await client.close()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        for turn_id in list(self._turn_waiters):
            self._notify_turn_waiters(turn_id)
        for agent_id in list(self._agent_waiters):
            self._notify_agent_waiters(agent_id)

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def list_agents(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        status: AgentStatus | None = None,
        created_by: Origin | None = None,
        q: str | None = None,
    ) -> AgentListResponse:
        normalized_cwd = str(Path(cwd).expanduser().resolve()) if cwd and cwd.strip() else None
        items = self._store.list_agents(
            project_id=project_id,
            cwd=normalized_cwd,
            status=status,
            created_by=created_by,
            q=q,
        )
        return AgentListResponse(
            items=items, projects=self._store.list_known_projects(), total=len(items)
        )

    def list_known_projects(self) -> list[str]:
        return self._store.list_known_projects()

    def _build_agent_detail(
        self,
        summary: AgentSummary,
        *,
        session_id: str | None = None,
        include_turns: bool = True,
        turn_limit: int = 10,
        trace_mode: TraceMode = TraceMode.SUMMARY,
    ) -> AgentDetail:
        if session_id is not None and self._store.get_session(summary.agent_id, session_id) is None:
            raise HubError(
                "SESSION_NOT_FOUND",
                f"Session '{session_id}' was not found for agent '{summary.agent_id}'.",
                status_code=404,
                details={"agent_id": summary.agent_id, "session_id": session_id},
            )
        active_title = ""
        if summary.active_session_id:
            active_ses = self._store.get_session(summary.agent_id, summary.active_session_id)
            if active_ses is not None:
                active_title = active_ses.title
        session_count = self._store.count_sessions(summary.agent_id)
        if include_turns:
            page = self._store.list_turns_page(
                summary.agent_id, session_id=session_id, limit=turn_limit
            )
            turns = project_turns(page.turns, trace_mode)
            compacts = page.compacts
            total_turns = page.total_turns
            has_more_turns = page.has_more
            remaining_turns = page.remaining_turns
            oldest_turn_id = page.oldest_turn_id
        else:
            total_turns = self._store.count_turns(summary.agent_id, session_id=session_id)
            turns = []
            compacts = []
            has_more_turns = total_turns > 0
            remaining_turns = total_turns
            oldest_turn_id = None
        return AgentDetail(
            **summary.model_dump(),
            active_session_title=active_title,
            session_count=session_count,
            turns=turns,
            compacts=compacts,
            total_turns=total_turns,
            has_more_turns=has_more_turns,
            remaining_turns=remaining_turns,
            oldest_turn_id=oldest_turn_id,
        )

    def get_agent_detail(
        self,
        agent_id: str,
        *,
        session_id: str | None = None,
        include_turns: bool = True,
        turn_limit: int = 10,
        trace_mode: TraceMode = TraceMode.SUMMARY,
    ) -> AgentDetail:
        summary = self._require_record(agent_id).summary
        return self._build_agent_detail(
            summary,
            session_id=session_id,
            include_turns=include_turns,
            turn_limit=turn_limit,
            trace_mode=trace_mode,
        )

    def get_messages(
        self,
        agent_id: str,
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
        before_turn_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
        include_trace: bool = True,
        trace_mode: TraceMode | None = None,
    ) -> MessagesResponse:
        if turn_id is not None and before_turn_id is not None:
            raise HubError(
                "INVALID_PAGINATION",
                "Cannot specify both 'turn_id' and 'before_turn_id'.",
                status_code=400,
                details={"turn_id": turn_id, "before_turn_id": before_turn_id},
            )
        if before_turn_id is not None and offset > 0:
            raise HubError(
                "INVALID_PAGINATION",
                "Cannot combine 'before_turn_id' cursor pagination with non-zero 'offset'.",
                status_code=400,
                details={"before_turn_id": before_turn_id, "offset": offset},
            )

        effective_mode = (
            trace_mode
            if trace_mode is not None
            else (TraceMode.FULL if include_trace else TraceMode.NONE)
        )
        summary = self._require_record(agent_id).summary

        if turn_id is not None:
            turn = self._store.get_turn(agent_id, turn_id)
            if turn is None:
                raise HubError(
                    "TURN_NOT_FOUND",
                    f"Turn '{turn_id}' was not found for agent '{agent_id}'.",
                    status_code=404,
                    details={"agent_id": agent_id, "turn_id": turn_id},
                )
            projected_single = project_turn(turn, effective_mode)
            resolved_session_id = turn.session_id or summary.active_session_id
            return MessagesResponse(
                agent_id=summary.agent_id,
                session_id=resolved_session_id,
                status=summary.status,
                conversation_id=summary.conversation_id,
                active_turn_id=summary.active_turn_id,
                turns=[projected_single],
                total=1,
                compacts=[],
                has_more=False,
                remaining_turns=0,
                oldest_turn_id=projected_single.turn_id,
            )

        if session_id is not None:
            if self._store.get_session(agent_id, session_id) is None:
                raise HubError(
                    "SESSION_NOT_FOUND",
                    f"Session '{session_id}' was not found for agent '{agent_id}'.",
                    status_code=404,
                    details={"agent_id": agent_id, "session_id": session_id},
                )
            resolved_session_id = session_id
        else:
            resolved_session_id = summary.active_session_id

        if before_turn_id is not None or offset == 0:
            page = self._store.list_turns_page(
                agent_id,
                session_id=resolved_session_id,
                limit=limit,
                before_turn_id=before_turn_id,
            )
            return MessagesResponse(
                agent_id=summary.agent_id,
                session_id=resolved_session_id,
                status=summary.status,
                conversation_id=summary.conversation_id,
                active_turn_id=summary.active_turn_id,
                turns=project_turns(page.turns, effective_mode),
                total=page.total_turns,
                compacts=page.compacts,
                has_more=page.has_more,
                remaining_turns=page.remaining_turns,
                oldest_turn_id=page.oldest_turn_id,
            )

        turns = project_turns(
            self._store.list_turns(
                agent_id, session_id=resolved_session_id, limit=limit, offset=offset
            ),
            effective_mode,
        )
        total = self._store.count_turns(agent_id, session_id=resolved_session_id)
        remaining = max(0, total - offset - len(turns))
        return MessagesResponse(
            agent_id=summary.agent_id,
            session_id=resolved_session_id,
            status=summary.status,
            conversation_id=summary.conversation_id,
            active_turn_id=summary.active_turn_id,
            turns=turns,
            total=total,
            compacts=[],
            has_more=remaining > 0,
            remaining_turns=remaining,
            oldest_turn_id=turns[0].turn_id if turns else None,
        )

    # ------------------------------------------------------------------
    # Lifecycle CRUD
    # ------------------------------------------------------------------

    def create_agent(self, req: CreateAgentRequest) -> AgentDetail:
        resolved_project_id: str | None = None
        if req.project_id is not None:
            existing_proj = self._store.get_project(req.project_id)
            if existing_proj is None:
                raise HubError(
                    "PROJECT_NOT_FOUND",
                    f"Project '{req.project_id}' was not found.",
                    status_code=404,
                    details={"project_id": req.project_id},
                )
            proj_cwd = Path(existing_proj.cwd).expanduser().resolve()
            if req.cwd:
                req_cwd = Path(req.cwd).expanduser().resolve()
                if req_cwd != proj_cwd:
                    raise HubError(
                        "CWD_PROJECT_MISMATCH",
                        "Provided cwd does not match the specified project_id.",
                        status_code=422,
                        details={
                            "project_id": req.project_id,
                            "project_cwd": str(proj_cwd),
                            "requested_cwd": str(req_cwd),
                        },
                    )
            resolved_cwd = proj_cwd
            resolved_project_id = existing_proj.project_id
        else:
            resolved_cwd = Path(req.cwd).expanduser().resolve()

        if not resolved_cwd.is_dir():
            raise HubError(
                "INVALID_CWD",
                f"Project directory does not exist or is not a directory: {resolved_cwd}",
                status_code=400,
                details={"cwd": req.cwd or str(resolved_cwd)},
            )

        preset_rec = (
            self._store.get_preset_with_secrets(req.preset_id) if req.preset_id else None
        )
        if req.preset_id is not None and preset_rec is None:
            raise HubError(
                "PRESET_NOT_FOUND",
                f"Preset '{req.preset_id}' was not found.",
                status_code=404,
                details={"preset_id": req.preset_id},
            )
        preset = preset_rec.preset if preset_rec is not None else None

        model = (
            req.model.strip()
            if req.model and req.model.strip()
            else (preset.model if preset else DEFAULT_MODEL)
        )
        exclude_default = (
            req.exclude_default_components
            if req.exclude_default_components is not None
            else (preset.exclude_default_components if preset else True)
        )
        system_prompt = (
            req.system_prompt
            if req.system_prompt is not None
            else (preset.system_prompt if preset else "")
        )
        tools = validate_builtin_tools(
            req.tools
            if req.tools is not None
            else (
                list(TOOL_PROFILES[req.tool_profile].tools)
                if req.tool_profile is not None
                else (list(preset.tools) if preset else list(DEFAULT_AGENT_TOOLS))
            )
        )
        inherit_mcp = (
            req.inherit_mcp
            if req.inherit_mcp is not None
            else (preset.inherit_mcp if preset else False)
        )

        base_refs = (
            list(req.catalog_refs)
            if req.catalog_refs is not None
            else (list(preset.catalog_refs) if preset else [])
        )
        sdk_refs = [hub_catalog_ref_to_sdk(r) for r in base_refs]
        if req.mcp_server_names:
            sdk_refs.extend(
                resolve_mcp_server_names(
                    req.mcp_server_names, self._global_gemini_dir, resolved_cwd
                )
            )
        catalog_refs = [sdk_catalog_ref_to_hub(r) for r in dedupe_catalog_refs(sdk_refs)]

        if req.mcp_servers is not None:
            stored_mcps = merge_custom_mcp_secrets(
                req.mcp_servers, preset_rec.stored_mcp_servers if preset_rec else []
            )
        elif preset_rec is not None:
            stored_mcps = list(preset_rec.stored_mcp_servers)
        else:
            stored_mcps = []

        agent_id = new_id("agt")
        name = req.name or (
            f"{preset.name} · {resolved_cwd.name}" if preset else resolved_cwd.name
        )

        # Build isolated profile BEFORE DB insert (fail-closed on missing catalog refs)
        self._build_profile_for(
            agent_id=agent_id,
            name=name,
            cwd=resolved_cwd,
            system_prompt=system_prompt,
            exclude_default_components=exclude_default,
            tools=tools,
            inherit_mcp=inherit_mcp,
            catalog_refs=catalog_refs,
            mcp_servers=stored_mcps,
            disabled_inherited_mcps=(),
        )
        proj_created_obj = None
        try:
            if resolved_project_id is None:
                ensured_proj, proj_was_created = self._store.ensure_project(cwd=str(resolved_cwd))
                resolved_project_id = ensured_proj.project_id
                if proj_was_created:
                    proj_created_obj = ensured_proj
            summary = self._store.create_agent(
                agent_id=agent_id,
                project_id=resolved_project_id,
                name=name,
                cwd=str(resolved_cwd),
                model=model,
                preset_id=preset.preset_id if preset else None,
                preset_name=preset.name if preset else "自定义",
                exclude_default_components=exclude_default,
                system_prompt=system_prompt,
                tools=tools,
                inherit_mcp=inherit_mcp,
                catalog_refs=catalog_refs,
                mcp_servers=stored_mcps,
                created_by=req.created_by,
                active_step=_ready_step(tools),
            )
        except Exception:
            self._profile_store.remove_profile(agent_id)
            raise

        self._deleted_agents.discard(agent_id)
        if proj_created_obj is not None:
            fresh_proj = self._store.get_project(proj_created_obj.project_id) or proj_created_obj
            self._event_bus.publish_durable(
                HubEvent(
                    type="project.created",
                    agent_id=None,
                    turn_id=None,
                    payload={"project": fresh_proj.model_dump(mode="json")},
                )
            )
        self._event_bus.publish_durable(
            HubEvent(
                type="agent.created",
                agent_id=agent_id,
                payload={"agent": summary.model_dump(mode="json")},
            )
        )
        return self._build_agent_detail(summary, include_turns=False)

    async def update_agent(self, agent_id: str, req: UpdateAgentRequest) -> AgentDetail:
        lock = self._lock_for(agent_id)
        recycle_client: AcpClient | None = None
        model_update_target: tuple[AcpClient, str, str] | None = None

        async with lock:
            cur = self.assert_idle_and_open_locked(agent_id)
            rec = self._require_record(agent_id)

            cur_cwd = Path(cur.cwd).expanduser().resolve()
            if req.cwd is not None and Path(req.cwd).expanduser().resolve() != cur_cwd:
                raise HubError(
                    "CWD_IMMUTABLE",
                    "Agent cwd cannot be changed via PATCH. "
                    f"Use POST /api/agents/{agent_id}/clone with the new cwd instead.",
                    status_code=422,
                    details={"current_cwd": str(cur_cwd), "requested_cwd": req.cwd},
                )

            name = req.name if req.name is not None else cur.name
            model = (req.model.strip() or cur.model) if req.model is not None else cur.model
            exclude_default = (
                req.exclude_default_components
                if req.exclude_default_components is not None
                else cur.exclude_default_components
            )
            system_prompt = (
                req.system_prompt if req.system_prompt is not None else cur.system_prompt
            )
            tools = validate_builtin_tools(
                req.tools
                if req.tools is not None
                else (
                    list(TOOL_PROFILES[req.tool_profile].tools)
                    if req.tool_profile is not None
                    else list(cur.tools)
                )
            )
            inherit_mcp = req.inherit_mcp if req.inherit_mcp is not None else cur.inherit_mcp

            refs = (
                list(req.catalog_refs) if req.catalog_refs is not None else list(cur.catalog_refs)
            )
            sdk_refs = [hub_catalog_ref_to_sdk(r) for r in refs]
            if req.mcp_server_names is not None:
                sdk_refs.extend(
                    resolve_mcp_server_names(
                        req.mcp_server_names, self._global_gemini_dir, cur_cwd
                    )
                )
            catalog_refs = [sdk_catalog_ref_to_hub(r) for r in dedupe_catalog_refs(sdk_refs)]
            stored_mcps = (
                merge_custom_mcp_secrets(req.mcp_servers, rec.stored_mcp_servers)
                if req.mcp_servers is not None
                else list(rec.stored_mcp_servers)
            )

            profile_changed = (
                exclude_default != cur.exclude_default_components
                or system_prompt != cur.system_prompt
                or tools != cur.tools
                or inherit_mcp != cur.inherit_mcp
                or catalog_refs != cur.catalog_refs
                or stored_mcps != rec.stored_mcp_servers
            )
            model_changed = model != cur.model
            # Skip disk profile rewrite on model-only PATCH while still validating explicit MCP
            # inputs and updating YAML frontmatter description on name edits.
            needs_profile_rebuild = (
                profile_changed
                or name != cur.name
                or req.catalog_refs is not None
                or req.mcp_server_names is not None
                or req.mcp_servers is not None
            )

            if cur.status != AgentStatus.CLOSED and needs_profile_rebuild:
                self._build_profile_for(
                    agent_id=agent_id,
                    name=name,
                    cwd=cur_cwd,
                    system_prompt=system_prompt,
                    exclude_default_components=exclude_default,
                    tools=tools,
                    inherit_mcp=inherit_mcp,
                    catalog_refs=catalog_refs,
                    mcp_servers=stored_mcps,
                    disabled_inherited_mcps=cur.disabled_inherited_mcps,
                )

            updated = self._store.update_agent_config(
                agent_id,
                name=name,
                model=model,
                exclude_default_components=exclude_default,
                system_prompt=system_prompt,
                tools=tools,
                inherit_mcp=inherit_mcp,
                catalog_refs=catalog_refs,
                mcp_servers=stored_mcps,
            )
            assert updated is not None

            live_client = self._acp_pool.get(agent_id)
            if live_client is not None and live_client.is_alive:
                if profile_changed:
                    recycle_client = self._evict_pool_client(agent_id)
                elif model_changed and updated.conversation_id:
                    model_update_target = (live_client, updated.conversation_id, updated.model)

            self._publish_agent_updated(updated)

        if recycle_client is not None:
            with suppress(Exception):
                await recycle_client.close()
        elif model_update_target is not None:
            client, sid, new_model = model_update_target
            try:
                await client.session_set_model(session_id=sid, model_id=new_model)
            except AcpError:
                self._evict_pool_client(agent_id, expected=client)
                with suppress(Exception):
                    await client.close()

        return self._build_agent_detail(updated, include_turns=False)

    def clone_agent(self, agent_id: str, req: CloneAgentRequest) -> AgentDetail:
        rec = self._require_record(agent_id)
        src = rec.summary
        target_cwd = Path(req.cwd if req.cwd else src.cwd).expanduser().resolve()
        if not target_cwd.is_dir():
            raise HubError(
                "INVALID_CWD",
                f"Project directory does not exist or is not a directory: {target_cwd}",
                status_code=400,
                details={"cwd": str(target_cwd)},
            )

        new_agent_id = new_id("agt")
        clone_name = req.name.strip() if req.name and req.name.strip() else f"{src.name} (副本)"
        self._build_profile_for(
            agent_id=new_agent_id,
            name=clone_name,
            cwd=target_cwd,
            system_prompt=src.system_prompt,
            exclude_default_components=src.exclude_default_components,
            tools=src.tools,
            inherit_mcp=src.inherit_mcp,
            catalog_refs=src.catalog_refs,
            mcp_servers=rec.stored_mcp_servers,
            disabled_inherited_mcps=src.disabled_inherited_mcps,
        )
        proj_created_obj = None
        try:
            ensured_proj, proj_was_created = self._store.ensure_project(cwd=str(target_cwd))
            if proj_was_created:
                proj_created_obj = ensured_proj
            summary = self._store.create_agent(
                agent_id=new_agent_id,
                project_id=ensured_proj.project_id,
                name=clone_name,
                cwd=str(target_cwd),
                model=src.model,
                preset_id=src.preset_id,
                preset_name=src.preset_name,
                exclude_default_components=src.exclude_default_components,
                system_prompt=src.system_prompt,
                tools=list(src.tools),
                inherit_mcp=src.inherit_mcp,
                catalog_refs=list(src.catalog_refs),
                mcp_servers=list(rec.stored_mcp_servers),
                disabled_inherited_mcps=list(src.disabled_inherited_mcps),
                created_by=req.created_by,
                active_step="克隆就绪，等待指令",
            )
        except Exception:
            self._profile_store.remove_profile(new_agent_id)
            raise

        if proj_created_obj is not None:
            fresh_proj = self._store.get_project(proj_created_obj.project_id) or proj_created_obj
            self._event_bus.publish_durable(
                HubEvent(
                    type="project.created",
                    agent_id=None,
                    turn_id=None,
                    payload={"project": fresh_proj.model_dump(mode="json")},
                )
            )
        self._event_bus.publish_durable(
            HubEvent(
                type="agent.created",
                agent_id=new_agent_id,
                payload={"agent": summary.model_dump(mode="json")},
            )
        )
        return self._build_agent_detail(summary, include_turns=False)

    async def close_agent(self, agent_id: str) -> AgentSummary:
        lock = self._lock_for(agent_id)
        live_client: AcpClient | None = None
        while True:
            await self.cancel_inflight_prewarm_unlocked(agent_id)
            async with lock:
                cur = self._require_record(agent_id).summary
                target = self.snapshot_cancel_target_locked(
                    agent_id, cur, "关闭会话前自动中止"
                )
                if target is None:
                    if self._inflight_prewarms.get(agent_id):
                        continue
                    live_client = self._evict_pool_client(agent_id)
                    if cur.status == AgentStatus.CLOSED:
                        updated = cur
                    else:
                        updated_opt = self._store.update_agent_runtime(
                            agent_id,
                            status=AgentStatus.CLOSED,
                            active_turn_id=None,
                            set_active_turn_id=True,
                            active_step="会话已关闭（保留历史记录）",
                            elapsed_ms=0,
                        )
                        assert updated_opt is not None
                        updated = updated_opt
                        self._publish_agent_updated(updated)
                    break
            await self.cancel_and_settle_unlocked(agent_id, target)

        # Terminate agy acp BEFORE removing --gemini-dir so shutdown hooks cannot recreate it
        if live_client is not None:
            with suppress(Exception):
                await live_client.close()
        async with lock:
            after = self._store.get_agent(agent_id)
            if after is not None and after.status == AgentStatus.CLOSED:
                self._profile_store.remove_profile(agent_id)
                self._notify_agent_cleanup(agent_id)
        self._notify_agent_waiters(agent_id)
        return updated

    async def reopen_agent(self, agent_id: str) -> AgentSummary:
        lock = self._lock_for(agent_id)
        async with lock:
            rec = self._require_record(agent_id)
            cur = rec.summary
            if cur.status != AgentStatus.CLOSED:
                return cur

            self._build_profile_for(
                agent_id=agent_id,
                name=cur.name,
                cwd=Path(cur.cwd),
                system_prompt=cur.system_prompt,
                exclude_default_components=cur.exclude_default_components,
                tools=cur.tools,
                inherit_mcp=cur.inherit_mcp,
                catalog_refs=cur.catalog_refs,
                mcp_servers=rec.stored_mcp_servers,
                disabled_inherited_mcps=cur.disabled_inherited_mcps,
            )
            updated = self._store.update_agent_runtime(
                agent_id,
                status=AgentStatus.IDLE,
                active_turn_id=None,
                set_active_turn_id=True,
                active_step="已重新激活，等待指令",
                elapsed_ms=0,
            )
            assert updated is not None
            self._publish_agent_updated(updated)
            return updated

    async def delete_agent(self, agent_id: str) -> DeleteAgentResponse:
        lock = self._lock_for(agent_id)
        async with lock:
            cur = self._require_record(agent_id).summary
            # Mark deleted immediately under lock so concurrent sends fail closed and blocked
            # wait_for_turn waiters wake with 404 AGENT_DELETED right away.
            self._deleted_agents.add(agent_id)
            self._notify_agent_waiters(agent_id)
            target = self.snapshot_cancel_target_locked(agent_id, cur, "删除 Agent 前自动中止")

        if target is not None:
            await self.cancel_and_settle_unlocked(agent_id, target)
        await self.cancel_inflight_prewarm_unlocked(agent_id)

        async with lock:
            live_client = self._evict_pool_client(agent_id)
            # Delete DB row FIRST (cascading historical turns/events), THEN publish agent.deleted
            # with agent_id=None so FK stays satisfied and SSE subscribers still receive it.
            self._store.delete_agent(agent_id)
            if self._upload_store is not None:
                self._upload_store.cleanup_agent_uploads(agent_id)
            self._notify_agent_cleanup(agent_id)
            self._event_bus.publish_durable(
                HubEvent(
                    type="agent.deleted",
                    agent_id=None,
                    turn_id=None,
                    payload={"agent_id": agent_id},
                )
            )

        # Terminate agy acp BEFORE removing --gemini-dir so shutdown hooks cannot recreate it
        if live_client is not None:
            with suppress(Exception):
                await live_client.close()
        self._profile_store.remove_profile(agent_id)
        self._notify_agent_waiters(agent_id)
        self._agent_locks.pop(agent_id, None)
        return DeleteAgentResponse(deleted=True, agent_id=agent_id)

    # ------------------------------------------------------------------
    # Turn Dispatch, Cancel, Retry & Wait
    # ------------------------------------------------------------------

    async def send_message(
        self,
        agent_id: str,
        req: SendMessageRequest,
        *,
        expected_session_id: str | None = None,
    ) -> SendMessageResponse:
        lock = self._lock_for(agent_id)
        interrupted_turn_id: str | None = None

        while True:
            async with lock:
                cur = self._require_record(agent_id).summary
                if expected_session_id is not None and cur.active_session_id != expected_session_id:
                    raise HubError(
                        "SESSION_MISMATCH",
                        f"Agent '{agent_id}' active session changed to '{cur.active_session_id}', "
                        f"expected '{expected_session_id}'.",
                        status_code=409,
                        details={
                            "agent_id": agent_id,
                            "expected_session_id": expected_session_id,
                            "active_session_id": cur.active_session_id,
                        },
                    )
                if cur.status == AgentStatus.CLOSED:
                    raise HubError(
                        "AGENT_CLOSED",
                        f"Agent '{agent_id}' is closed. Reopen it with "
                        f"POST /api/agents/{agent_id}/reopen before sending messages.",
                        status_code=409,
                        details={"agent_id": agent_id},
                    )
                # Reject send (even with interrupt=True) while an exclusive MCP prewarm holds slot
                self.assert_no_busy_operation_locked(agent_id)

                has_live_task = self.has_live_task_locked(agent_id)
                if cur.status == AgentStatus.RUNNING and has_live_task:
                    if not req.interrupt:
                        busy_op = (
                            f"turn '{cur.active_turn_id}'"
                            if cur.active_turn_id
                            else "an active operation"
                        )
                        raise HubError(
                            "AGENT_BUSY",
                            f"Agent '{agent_id}' is currently running {busy_op}. "
                            "Pass interrupt=true or cancel the active operation first.",
                            status_code=409,
                            details={"agent_id": agent_id, "active_turn_id": cur.active_turn_id},
                        )
                    target = self.snapshot_cancel_target_locked(
                        agent_id, cur, "被新消息 Interrupt & Send 打断"
                    )
                    assert target is not None
                    if target.turn_id:
                        interrupted_turn_id = target.turn_id
                else:
                    turn_id = new_id("trn")
                    active_sid = cur.active_session_id or ""
                    turn = Turn(
                        turn_id=turn_id,
                        agent_id=agent_id,
                        session_id=active_sid,
                        source=req.source,
                        status=TurnStatus.RUNNING,
                        created_at=utc_now_iso(),
                        wait_command=build_wait_command(agent_id, turn_id),
                        user_prompt=req.prompt,
                    )
                    self._store.create_turn(turn)
                    self._store.update_agent_runtime(
                        agent_id,
                        status=AgentStatus.RUNNING,
                        active_turn_id=turn_id,
                        set_active_turn_id=True,
                        active_step="正在启动回合…",
                        elapsed_ms=0,
                    )
                    self._active_turn_ids[agent_id] = turn_id
                    self._active_started_mono[agent_id] = time.monotonic()
                    cancel_ev = asyncio.Event()
                    self._turn_cancel_events[turn_id] = cancel_ev
                    self._event_bus.publish_durable(
                        HubEvent(
                            type="turn.started",
                            agent_id=agent_id,
                            turn_id=turn_id,
                            payload={
                                "turn": turn.model_dump(mode="json"),
                                "agent_status": AgentStatus.RUNNING.value,
                                "active_step": "正在启动回合…",
                            },
                        )
                    )
                    if turn.session_id:
                        ses = self._store.get_session(agent_id, turn.session_id)
                        if (
                            ses is not None
                            and ses.title in _AUTO_TITLE_PLACEHOLDERS
                            and ses.turn_count == 1
                        ):
                            auto_title = derive_session_title(req.prompt)
                            if auto_title != ses.title:
                                updated_ses = self._store.update_session_title(
                                    agent_id, turn.session_id, auto_title
                                )
                                if updated_ses is not None:
                                    self._event_bus.publish_durable(
                                        HubEvent(
                                            type="session.updated",
                                            agent_id=agent_id,
                                            turn_id=turn_id,
                                            payload={
                                                "session": updated_ses.model_dump(mode="json")
                                            },
                                        )
                                    )
                    self._active_tasks[agent_id] = asyncio.create_task(
                        self._run_turn(agent_id=agent_id, turn=turn, cancel_ev=cancel_ev),
                        name=f"turn-{agent_id}-{turn_id}",
                    )
                    self._notify_pool_changed()
                    break

            await self.cancel_and_settle_unlocked(agent_id, target)

        if not req.wait:
            return SendMessageResponse(
                agent_id=agent_id,
                turn_id=turn.turn_id,
                status=turn.status,
                interrupted_turn_id=interrupted_turn_id,
                timed_out=False,
                wait_command=turn.wait_command,
                turn=turn,
            )

        wait_res = await self.wait_for_turn(
            agent_id, turn_id=turn.turn_id, timeout_sec=req.timeout_sec
        )
        return SendMessageResponse(
            agent_id=agent_id,
            turn_id=wait_res.turn_id,
            status=wait_res.status,
            interrupted_turn_id=interrupted_turn_id,
            timed_out=wait_res.timed_out,
            wait_command=wait_res.wait_command,
            turn=wait_res.turn,
        )

    async def retry_turn(
        self, agent_id: str, turn_id: str, req: RetryTurnRequest
    ) -> SendMessageResponse:
        summary = self._require_record(agent_id).summary
        orig = self._store.get_turn(agent_id, turn_id)
        if orig is None:
            raise HubError(
                "TURN_NOT_FOUND",
                f"Turn '{turn_id}' was not found for agent '{agent_id}'.",
                status_code=404,
                details={"agent_id": agent_id, "turn_id": turn_id},
            )
        if (
            orig.session_id
            and summary.active_session_id
            and orig.session_id != summary.active_session_id
        ):
            raise HubError(
                "SESSION_MISMATCH",
                f"Turn '{turn_id}' belongs to session '{orig.session_id}', "
                f"not active session '{summary.active_session_id}'.",
                status_code=409,
                details={
                    "agent_id": agent_id,
                    "turn_id": turn_id,
                    "turn_session_id": orig.session_id,
                    "active_session_id": summary.active_session_id,
                },
            )
        return await self.send_message(
            agent_id,
            SendMessageRequest(
                prompt=orig.user_prompt,
                source=req.source,
                interrupt=req.interrupt,
                wait=req.wait,
                timeout_sec=req.timeout_sec,
            ),
        )

    async def cancel_agent(
        self, agent_id: str, *, reason: str | None = None
    ) -> CancelAgentResponse:
        lock = self._lock_for(agent_id)
        async with lock:
            cur = self._require_record(agent_id).summary
            if cur.status != AgentStatus.RUNNING:
                return CancelAgentResponse(
                    agent_id=agent_id, cancelled_turn_id=None, status=cur.status
                )
            target = self.snapshot_cancel_target_locked(
                agent_id, cur, reason or "已被人工立即打断"
            )
            if target is None:
                return CancelAgentResponse(
                    agent_id=agent_id, cancelled_turn_id=None, status=cur.status
                )

        await self.cancel_and_settle_unlocked(agent_id, target)
        after = self._store.get_agent(agent_id)
        return CancelAgentResponse(
            agent_id=agent_id,
            cancelled_turn_id=target.turn_id,
            status=after.status if after is not None else AgentStatus.INTERRUPTED,
        )

    async def wait_for_turn(
        self,
        agent_id: str,
        *,
        turn_id: str | None = None,
        timeout_sec: float = 300.0,
    ) -> WaitTurnResponse:
        """Block until target turn reaches terminal state; timeout NEVER cancels turn."""
        agent = self._store.get_agent(agent_id)
        if agent is None:
            code = "AGENT_DELETED" if agent_id in self._deleted_agents else "AGENT_NOT_FOUND"
            raise HubError(
                code,
                f"Agent '{agent_id}' is not available.",
                status_code=404,
                details={"agent_id": agent_id},
            )

        target_turn_id = turn_id or agent.active_turn_id
        if target_turn_id is None:
            latest = self._store.get_latest_turn(agent_id)
            if latest is None:
                raise HubError(
                    "TURN_NOT_FOUND",
                    f"Agent '{agent_id}' has no turns yet.",
                    status_code=404,
                    details={"agent_id": agent_id},
                )
            target_turn_id = latest.turn_id

        initial = self._store.get_turn(agent_id, target_turn_id)
        if initial is None:
            raise HubError(
                "TURN_NOT_FOUND",
                f"Turn '{target_turn_id}' was not found for agent '{agent_id}'.",
                status_code=404,
                details={"agent_id": agent_id, "turn_id": target_turn_id},
            )
        if initial.status in _TERMINAL_TURN_STATUSES:
            return WaitTurnResponse(
                agent_id=agent_id,
                turn_id=initial.turn_id,
                status=initial.status,
                timed_out=False,
                wait_command=initial.wait_command,
                turn=initial,
            )

        wait_ev = asyncio.Event()
        t_set = self._turn_waiters.setdefault(target_turn_id, set())
        a_set = self._agent_waiters.setdefault(agent_id, set())
        t_set.add(wait_ev)
        a_set.add(wait_ev)
        deadline = time.monotonic() + timeout_sec

        try:
            while True:
                if agent_id in self._deleted_agents or self._store.get_agent(agent_id) is None:
                    raise HubError(
                        "AGENT_DELETED",
                        f"Agent '{agent_id}' was deleted while waiting for '{target_turn_id}'.",
                        status_code=404,
                        details={"agent_id": agent_id, "turn_id": target_turn_id},
                    )
                cur_turn = self._store.get_turn(agent_id, target_turn_id)
                if cur_turn is None:
                    raise HubError(
                        "AGENT_DELETED",
                        f"Turn '{target_turn_id}' was removed while waiting.",
                        status_code=404,
                        details={"agent_id": agent_id, "turn_id": target_turn_id},
                    )
                if cur_turn.status in _TERMINAL_TURN_STATUSES:
                    return WaitTurnResponse(
                        agent_id=agent_id,
                        turn_id=cur_turn.turn_id,
                        status=cur_turn.status,
                        timed_out=False,
                        wait_command=cur_turn.wait_command,
                        turn=cur_turn,
                    )

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return WaitTurnResponse(
                        agent_id=agent_id,
                        turn_id=cur_turn.turn_id,
                        status=cur_turn.status,
                        timed_out=True,
                        wait_command=cur_turn.wait_command,
                        turn=cur_turn,
                    )

                wait_ev.clear()
                recheck = self._store.get_turn(agent_id, target_turn_id)
                if (
                    agent_id in self._deleted_agents
                    or (recheck is not None and recheck.status in _TERMINAL_TURN_STATUSES)
                ):
                    continue
                with suppress(TimeoutError):
                    await asyncio.wait_for(wait_ev.wait(), timeout=remaining)
        finally:
            t_set.discard(wait_ev)
            if not t_set:
                self._turn_waiters.pop(target_turn_id, None)
            a_set.discard(wait_ev)
            if not a_set:
                self._agent_waiters.pop(agent_id, None)

    # ------------------------------------------------------------------
    # Internal Cancel Convergence, ACP Session Management & Turn Runner
    # ------------------------------------------------------------------

    async def cancel_and_settle_unlocked(self, agent_id: str, target: CancelTarget) -> None:
        if target.client is not None and target.client.is_alive and target.session_id:
            with suppress(AcpError):
                await target.client.session_cancel(session_id=target.session_id)

        if target.task is None or target.task.done():
            return
        try:
            await asyncio.wait_for(
                asyncio.shield(target.task), timeout=self._cancel_grace_timeout_sec
            )
            return
        except TimeoutError:
            pass

        # Cancel grace expired -> force-kill process group & evict only if it is the pooled client
        pooled = self._acp_pool.get(agent_id)
        kill_client = target.client or pooled
        if kill_client is not None:
            self._evict_pool_client(agent_id, expected=kill_client)
            with suppress(Exception):
                await kill_client.close(force=True)
        if not target.task.done():
            try:
                await asyncio.wait_for(asyncio.shield(target.task), timeout=2.0)
            except TimeoutError:
                target.task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await target.task

    async def _ensure_acp_session(
        self, rec: AgentRecordWithSecrets, turn_id: str
    ) -> tuple[AcpClient, str]:
        agent = rec.summary
        existing = self._acp_pool.get(agent.agent_id)
        if existing is not None and existing.is_alive:
            if agent.conversation_id:
                return existing, agent.conversation_id
            # Reuse prewarmed alive client that has not opened an ACP session yet
            try:
                sid = await existing.session_new(cwd=agent.cwd, mcp_servers=[])
                await existing.session_set_model(session_id=sid, model_id=agent.model)
                updated = self._store.update_agent_runtime(
                    agent.agent_id, conversation_id=sid, set_conversation_id=True
                )
                if updated is not None:
                    self._publish_agent_updated(updated)
                return existing, sid
            except AcpError:
                self._evict_pool_client(agent.agent_id, expected=existing)
                with suppress(Exception):
                    await existing.close()
        elif existing is not None:
            self._evict_pool_client(agent.agent_id, expected=existing)
            with suppress(Exception):
                await existing.close()

        # Refresh isolated profile right before spawning fresh agy acp (captures .agents edits)
        profile_dir = self._build_profile_for(
            agent_id=agent.agent_id,
            name=agent.name,
            cwd=Path(agent.cwd),
            system_prompt=agent.system_prompt,
            exclude_default_components=agent.exclude_default_components,
            tools=agent.tools,
            inherit_mcp=agent.inherit_mcp,
            catalog_refs=agent.catalog_refs,
            mcp_servers=rec.stored_mcp_servers,
            disabled_inherited_mcps=agent.disabled_inherited_mcps,
        )
        client = AcpClient(
            agy_bin=self._agy_bin,
            profile_dir=profile_dir,
            agent_id=agent.agent_id,
            control_rpc_timeout_sec=self._control_rpc_timeout_sec,
            terminate_grace_sec=self._terminate_grace_sec,
            command_override=self._acp_command_override,
        )
        try:
            await client.start()
            await client.initialize()

            if agent.conversation_id:
                try:
                    sid = await client.session_resume(
                        session_id=agent.conversation_id, cwd=agent.cwd, mcp_servers=[]
                    )
                except AcpRpcError as exc:
                    old_sid = agent.conversation_id
                    sid = await client.session_new(cwd=agent.cwd, mcp_servers=[])
                    updated = self._store.update_agent_runtime(
                        agent.agent_id,
                        conversation_id=sid,
                        set_conversation_id=True,
                        active_step="原会话无法恢复，已新建会话继续",
                    )
                    self._event_bus.publish_durable(
                        HubEvent(
                            type="session.recreated",
                            agent_id=agent.agent_id,
                            turn_id=turn_id,
                            payload={
                                "old_conversation_id": old_sid,
                                "new_conversation_id": sid,
                                "reason": str(exc),
                            },
                        )
                    )
                    if updated is not None:
                        self._publish_agent_updated(updated)
            else:
                sid = await client.session_new(cwd=agent.cwd, mcp_servers=[])
                updated = self._store.update_agent_runtime(
                    agent.agent_id, conversation_id=sid, set_conversation_id=True
                )
                if updated is not None:
                    self._publish_agent_updated(updated)

            # ALWAYS enforce model via session/set_model after session/new and session/resume
            await client.session_set_model(session_id=sid, model_id=agent.model)
            self._put_pool_client(agent.agent_id, client)
            return client, sid
        except BaseException:
            # Must catch BaseException (including asyncio.CancelledError) so mid-startup cancel
            # ALWAYS reaps the spawned agy acp process group before re-raising.
            close_task = asyncio.create_task(client.close(force=True))
            with suppress(BaseException):
                await asyncio.shield(close_task)
            raise

    async def _run_turn(self, *, agent_id: str, turn: Turn, cancel_ev: asyncio.Event) -> None:
        started_mono = time.monotonic()
        tool_starts: dict[str, float] = {}
        thinking_start: list[float] = [started_mono]
        final_status = TurnStatus.ERROR
        final_agent_status = AgentStatus.ERROR
        final_step = "回合执行异常"
        final_error: ErrorDetail | None = None
        client: AcpClient | None = None

        def _elapsed_ms() -> int:
            return max(0, int((time.monotonic() - started_mono) * 1000))

        try:
            if cancel_ev.is_set():
                final_status = TurnStatus.CANCELLED
                final_agent_status = AgentStatus.INTERRUPTED
                final_step = self._cancel_reasons.get(turn.turn_id, "回合已被取消")
                return

            rec = self._store.get_agent_with_secrets(agent_id)
            if rec is None:
                return
            pending_seed = (
                self._store.get_pending_compact_summary(turn.session_id)
                if turn.session_id
                else ""
            )
            seed_cleared: list[bool] = [not bool(pending_seed)]

            client, sid = await self._ensure_acp_session(rec, turn.turn_id)

            if cancel_ev.is_set():
                final_status = TurnStatus.CANCELLED
                final_agent_status = AgentStatus.INTERRUPTED
                final_step = self._cancel_reasons.get(turn.turn_id, "回合已被取消")
                return

            acp_prompt_text = (
                build_seeded_prompt(pending_seed, turn.user_prompt)
                if pending_seed
                else turn.user_prompt
            )

            def _on_prompt_update(params: dict[str, Any]) -> None:
                if not seed_cleared[0] and turn.session_id:
                    self._store.clear_pending_compact_summary(turn.session_id)
                    seed_cleared[0] = True
                self._apply_acp_update(
                    agent_id=agent_id,
                    turn=turn,
                    params=params,
                    elapsed_ms=_elapsed_ms(),
                    tool_starts=tool_starts,
                    thinking_start=thinking_start,
                )

            async def _watch_cancel(c: AcpClient, session_id: str) -> None:
                await cancel_ev.wait()
                if c.is_alive:
                    with suppress(AcpError):
                        await c.session_cancel(session_id=session_id)

            watcher = asyncio.create_task(_watch_cancel(client, sid))
            try:
                res = await client.session_prompt(
                    session_id=sid,
                    prompt_text=acp_prompt_text,
                    on_update=_on_prompt_update,
                )
            finally:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher

            if not seed_cleared[0] and turn.session_id:
                self._store.clear_pending_compact_summary(turn.session_id)
                seed_cleared[0] = True

            if res.stop_reason.lower() in ("cancelled", "canceled") or cancel_ev.is_set():
                final_status = TurnStatus.CANCELLED
                final_agent_status = AgentStatus.INTERRUPTED
                final_step = self._cancel_reasons.get(turn.turn_id, f"轮次 {turn.turn_id} 已打断")
            else:
                final_status = TurnStatus.COMPLETED
                final_agent_status = AgentStatus.IDLE
                final_step = f"轮次 {turn.turn_id} 已完成"
        except asyncio.CancelledError:
            final_status = TurnStatus.CANCELLED
            final_agent_status = AgentStatus.INTERRUPTED
            final_step = self._cancel_reasons.get(turn.turn_id, "回合已被取消")
        except AcpError as exc:
            if client is not None:
                self._evict_pool_client(agent_id, expected=client)
            if cancel_ev.is_set():
                final_status = TurnStatus.CANCELLED
                final_agent_status = AgentStatus.INTERRUPTED
                final_step = self._cancel_reasons.get(turn.turn_id, "回合已强制打断")
            else:
                code = (
                    "ACP_PROCESS_EXITED"
                    if isinstance(exc, AcpProcessExitedError)
                    else "ACP_START_FAILED"
                )
                final_status, final_agent_status = TurnStatus.ERROR, AgentStatus.ERROR
                final_step = (
                    "agy 进程异常退出" if code == "ACP_PROCESS_EXITED" else "ACP 协议调用失败"
                )
                final_error = ErrorDetail(code=code, message=str(exc), retryable=True)
        except (HubError, AgySdkError) as exc:
            final_status, final_agent_status = TurnStatus.ERROR, AgentStatus.ERROR
            final_step = f"配置错误: {exc.code}"
            final_error = ErrorDetail(code=exc.code, message=exc.message, retryable=False)
        except Exception as exc:
            final_status, final_agent_status = TurnStatus.ERROR, AgentStatus.ERROR
            final_step = "内部异常"
            final_error = ErrorDetail(code="INTERNAL_ERROR", message=str(exc), retryable=True)
        finally:
            turn.status = final_status
            turn.finished_at = utc_now_iso()
            turn.duration_ms = _elapsed_ms()
            turn.error_detail = final_error
            for th in turn.thinking:
                th.streaming = False
            for tc in turn.tool_calls:
                if tc.status == ToolCallStatus.RUNNING:
                    tc.status = (
                        ToolCallStatus.CANCELLED
                        if final_status == TurnStatus.CANCELLED
                        else ToolCallStatus.ERROR
                    )

            async with self._lock_for(agent_id):
                if self._active_turn_ids.get(agent_id) == turn.turn_id:
                    self._active_turn_ids.pop(agent_id, None)
                if self._active_tasks.get(agent_id) is asyncio.current_task():
                    self._active_tasks.pop(agent_id, None)
                    self._active_started_mono.pop(agent_id, None)
                self._turn_cancel_events.pop(turn.turn_id, None)
                self._cancel_reasons.pop(turn.turn_id, None)

                if agent_id not in self._deleted_agents and self._store.get_agent(agent_id):
                    finalized_turn = project_turn(turn, TraceMode.FULL)
                    self._store.update_turn(finalized_turn)
                    self._store.update_agent_runtime(
                        agent_id,
                        status=final_agent_status,
                        active_turn_id=None,
                        set_active_turn_id=True,
                        active_step=final_step,
                        elapsed_ms=0,
                    )
                    ev_type = (
                        "turn.completed"
                        if final_status == TurnStatus.COMPLETED
                        else (
                            "turn.cancelled"
                            if final_status == TurnStatus.CANCELLED
                            else "turn.error"
                        )
                    )
                    self._event_bus.publish_durable(
                        HubEvent(
                            type=ev_type,
                            agent_id=agent_id,
                            turn_id=finalized_turn.turn_id,
                            payload={
                                "turn": finalized_turn.model_dump(mode="json"),
                                "agent_status": final_agent_status.value,
                                "active_step": final_step,
                            },
                        )
                    )
                self._notify_pool_changed()

            self._notify_turn_waiters(turn.turn_id)

    def _apply_acp_update(
        self,
        *,
        agent_id: str,
        turn: Turn,
        params: dict[str, Any],
        elapsed_ms: int,
        tool_starts: dict[str, float],
        thinking_start: list[float],
    ) -> None:
        ev = parse_acp_update(params)
        if ev is None:
            return
        turn.duration_ms = elapsed_ms

        if ev.kind == "thought_delta":
            delta = ev.text
            if not turn.thinking or not turn.thinking[-1].streaming:
                thinking_start[0] = time.monotonic()
                block = ThinkingBlock(
                    id=f"th_{len(turn.thinking) + 1}",
                    summary=_summarize_thinking(delta),
                    content=delta,
                    streaming=True,
                )
                turn.thinking.append(block)
            else:
                block = turn.thinking[-1]
                block.content += delta
                block.summary = _summarize_thinking(block.content)
                block.duration_ms = max(0, int((time.monotonic() - thinking_start[0]) * 1000))
            self._store.update_turn(turn)
            self._event_bus.publish_ephemeral(
                HubEvent(
                    type="turn.thought_delta",
                    agent_id=agent_id,
                    turn_id=turn.turn_id,
                    payload={
                        "turn_id": turn.turn_id,
                        "thinking_id": block.id,
                        "summary": block.summary,
                        "delta": delta,
                        "duration_ms": block.duration_ms,
                        "streaming": True,
                    },
                )
            )
            return

        if ev.kind == "tool_call":
            for th in turn.thinking:
                th.streaming = False
            tc_id = ev.tool_call_id or f"tc_{len(turn.tool_calls) + 1}"
            name = ev.tool_name or "tool"
            tool_starts[tc_id] = time.monotonic()
            record = project_tool_call(
                ToolCallRecord(
                    id=tc_id,
                    tool_name=name,
                    status=ToolCallStatus(ev.tool_status or "running"),
                    args=ev.tool_args,
                    output=ev.tool_output,
                ),
                strip_body=False,
            )
            turn.tool_calls.append(record)
            step = f"运行工具 {name}"
            self._store.update_turn(turn)
            self._store.update_agent_runtime(agent_id, active_step=step, elapsed_ms=elapsed_ms)
            self._event_bus.publish_durable(
                HubEvent(
                    type="turn.tool_call",
                    agent_id=agent_id,
                    turn_id=turn.turn_id,
                    payload={
                        "turn_id": turn.turn_id,
                        "tool_call": record.model_dump(mode="json"),
                        "active_step": step,
                    },
                )
            )
            return

        if ev.kind == "tool_call_update":
            tc_id = ev.tool_call_id
            target = next((tc for tc in turn.tool_calls if tc.id == tc_id), None)
            if target is None:
                target = ToolCallRecord(
                    id=tc_id or f"tc_{len(turn.tool_calls) + 1}",
                    tool_name=ev.tool_name or "tool",
                )
                turn.tool_calls.append(target)
                tool_starts.setdefault(target.id, time.monotonic())
            if ev.tool_status:
                target.status = ToolCallStatus(ev.tool_status)
            if ev.tool_args:
                target.args = ev.tool_args
            if ev.tool_output:
                target.output = ev.tool_output
            target.duration_ms = max(
                0, int((time.monotonic() - tool_starts.get(target.id, time.monotonic())) * 1000)
            )
            projected_target = project_tool_call(target, strip_body=False)
            target.summary = projected_target.summary
            target.size_bytes = projected_target.size_bytes
            target.detail_loaded = True
            step = f"工具 {target.tool_name} · {target.status.value}"
            self._store.update_turn(turn)
            self._store.update_agent_runtime(agent_id, active_step=step, elapsed_ms=elapsed_ms)
            self._event_bus.publish_durable(
                HubEvent(
                    type="turn.tool_call_update",
                    agent_id=agent_id,
                    turn_id=turn.turn_id,
                    payload={
                        "turn_id": turn.turn_id,
                        "tool_call": target.model_dump(mode="json"),
                        "active_step": step,
                    },
                )
            )
            return

        if ev.kind == "message_delta":
            for th in turn.thinking:
                th.streaming = False
            delta = ev.text
            turn.assistant_markdown += delta
            self._store.update_turn(turn)
            self._event_bus.publish_ephemeral(
                HubEvent(
                    type="turn.message_delta",
                    agent_id=agent_id,
                    turn_id=turn.turn_id,
                    payload={"turn_id": turn.turn_id, "delta": delta},
                )
            )
            return

        if ev.kind == "usage_update":
            agent = self._store.get_agent(agent_id)
            prev = agent.token_usage if agent is not None else TokenUsage()
            next_snap = apply_usage_snapshot(hub_token_usage_to_sdk(prev), ev)
            new_usage = sdk_token_usage_to_hub(next_snap)
            if (ev.input_tokens + ev.output_tokens + ev.thinking_tokens) > 0:
                turn.token_delta.input = ev.input_tokens
                turn.token_delta.output = ev.output_tokens
                turn.token_delta.thinking = ev.thinking_tokens
            self._store.update_turn(turn)
            self._store.update_agent_runtime(agent_id, token_usage=new_usage, elapsed_ms=elapsed_ms)
            self._event_bus.publish_ephemeral(
                HubEvent(
                    type="turn.usage",
                    agent_id=agent_id,
                    turn_id=turn.turn_id,
                    payload={
                        "turn_id": turn.turn_id,
                        "token_usage": new_usage.model_dump(mode="json"),
                        "token_delta": turn.token_delta.model_dump(mode="json"),
                    },
                )
            )
