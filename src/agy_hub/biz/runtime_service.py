"""Business orchestration for `agy` CLI version checks, updates & live ACP process switching."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from contextlib import suppress

from agy_hub.biz.agent_service import AgentService, CancelTarget
from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    AgentStatus,
    ErrorBody,
    HubError,
    HubEvent,
    Origin,
    ProcessActionResponse,
    ProcessSwitchItem,
    ProcessSwitchOutcome,
    RuntimeCheckTrigger,
    RuntimeProcessInfo,
    RuntimeProcessStatus,
    RuntimeSnapshot,
    RuntimeUpdateResponse,
    RuntimeUpdaterState,
    RuntimeUpdateStatus,
    SendMessageRequest,
    utc_now_iso,
)
from agy_hub.logic.sdk_adapter import sdk_error_to_hub_error
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_sdk.acp_client import AcpClient
from agy_sdk.catalog import ModelCatalog
from agy_sdk.errors import AgySdkError
from agy_sdk.runtime import AgyRuntimeClient
from agy_sdk.types import AgyUpdaterState

logger = logging.getLogger(__name__)

DEFAULT_RESUME_AFTER_UPGRADE_PROMPT = (
    "运行环境已自动切换至最新版 agy，请基于当前对话上下文继续完成刚才被中断的任务。"
)


def _sdk_updater_state_to_hub(state: AgyUpdaterState | None) -> RuntimeUpdaterState | None:
    if state is None:
        return None
    return RuntimeUpdaterState(
        success=state.success,
        message=state.message,
        updated_at=state.updated_at,
    )


def _dedupe_ids(agent_ids: Sequence[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for raw in agent_ids:
        cleaned = raw.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            deduped.append(cleaned)
    return deduped


def _is_version_outdated(disk_version: str | None, acp_version: str | None) -> bool:
    """Single null-safe rule for determining whether an ACP process lags behind disk `agy`."""
    return bool(disk_version and acp_version and acp_version != disk_version)


class RuntimeService:
    """Owns live `agy` CLI version probing, single-flight updates & outdated ACP switching."""

    def __init__(
        self,
        *,
        store: SQLiteStore,
        event_bus: EventBus,
        agent_service: AgentService,
        runtime_client: AgyRuntimeClient,
        model_catalog: ModelCatalog,
        auto_update_on_startup: bool = False,
        update_timeout_sec: float = 120.0,
    ) -> None:
        self._store = store
        self._event_bus = event_bus
        self._agent_service = agent_service
        self._runtime_client = runtime_client
        self._model_catalog = model_catalog
        self._auto_update_on_startup = auto_update_on_startup
        self._update_timeout_sec = update_timeout_sec

        self._disk_version: str | None = None
        self._previous_version: str | None = None
        self._executable_path: str | None = None
        self._update_status: RuntimeUpdateStatus = RuntimeUpdateStatus.IDLE
        self._last_check_at: str | None = None
        self._last_check_trigger: RuntimeCheckTrigger | None = None
        self._update_error: ErrorBody | None = None
        self._updater_state: RuntimeUpdaterState | None = None
        self._updating: bool = False
        self._startup_task: asyncio.Task[None] | None = None
        self._shutting_down: bool = False

    def _probe_disk_state(self) -> None:
        """Synchronously refresh live disk version, binary path, and updater status."""
        self._disk_version = self._runtime_client.get_disk_version()
        self._executable_path = self._runtime_client.get_executable_path()
        self._updater_state = _sdk_updater_state_to_hub(self._runtime_client.get_updater_state())

    async def get_disk_version(self) -> str | None:
        """Live-probe disk `agy --version` (authoritative source shared by `/api/meta`)."""
        version = await asyncio.to_thread(self._runtime_client.get_disk_version)
        self._disk_version = version
        return version

    def build_snapshot_cached(self) -> RuntimeSnapshot:
        """Build authoritative `RuntimeSnapshot` from cached disk metadata & live ACP pool."""
        entries = self._agent_service.list_live_acp_entries()
        project_names = (
            {p.project_id: p.name for p in self._store.list_projects()} if entries else {}
        )

        processes: list[RuntimeProcessInfo] = []
        for entry in entries:
            agent = self._store.get_agent(entry.agent_id)
            if agent is None or self._agent_service.is_deleted(entry.agent_id):
                continue
            status = (
                RuntimeProcessStatus.RUNNING if entry.is_running else RuntimeProcessStatus.IDLE
            )
            processes.append(
                RuntimeProcessInfo(
                    agent_id=agent.agent_id,
                    agent_name=agent.name,
                    project_id=agent.project_id,
                    project_name=project_names.get(agent.project_id, ""),
                    pid=entry.pid,
                    acp_version=entry.server_version,
                    is_outdated=_is_version_outdated(self._disk_version, entry.server_version),
                    status=status,
                    elapsed_ms=entry.live_elapsed_ms if entry.is_running else 0,
                    last_activity_at=agent.last_activity_at,
                )
            )

        # Deterministic sort: outdated running -> outdated idle -> current running -> current idle,
        # tie-broken by last_activity_at DESC then agent_id ASC.
        processes.sort(key=lambda item: item.agent_id)
        processes.sort(key=lambda item: item.last_activity_at, reverse=True)
        processes.sort(
            key=lambda item: (
                0 if item.is_outdated else 1,
                0 if item.status == RuntimeProcessStatus.RUNNING else 1,
            )
        )

        outdated_idle_count = sum(
            1
            for item in processes
            if item.is_outdated and item.status == RuntimeProcessStatus.IDLE
        )
        outdated_running_count = sum(
            1
            for item in processes
            if item.is_outdated and item.status == RuntimeProcessStatus.RUNNING
        )
        return RuntimeSnapshot(
            disk_version=self._disk_version,
            previous_version=self._previous_version,
            executable_path=self._executable_path,
            auto_update_on_startup=self._auto_update_on_startup,
            update_status=self._update_status,
            last_check_at=self._last_check_at,
            last_check_trigger=self._last_check_trigger,
            update_error=self._update_error,
            updater_state=self._updater_state,
            total_processes=len(processes),
            outdated_count=outdated_idle_count + outdated_running_count,
            outdated_idle_count=outdated_idle_count,
            outdated_running_count=outdated_running_count,
            processes=processes,
        )

    async def get_snapshot(self) -> RuntimeSnapshot:
        """Probe disk `agy` version live and return the aggregated `RuntimeSnapshot`."""
        await asyncio.to_thread(self._probe_disk_state)
        return self.build_snapshot_cached()

    def broadcast_snapshot(self) -> None:
        """Emit zero-blocking ephemeral `runtime.updated` SSE event unless shutting down."""
        if self._shutting_down:
            return
        snap = self.build_snapshot_cached()
        self._event_bus.publish_ephemeral(
            HubEvent(
                type="runtime.updated",
                agent_id=None,
                turn_id=None,
                payload={"runtime": snap.model_dump(mode="json")},
            )
        )

    def start_startup_check(self) -> asyncio.Task[None] | None:
        """Launch non-blocking background `agy update` check during daemon lifespan startup."""
        if self._shutting_down or not self._auto_update_on_startup:
            return None
        if self._startup_task is not None and not self._startup_task.done():
            return self._startup_task
        self._startup_task = asyncio.create_task(
            self._run_startup_check(),
            name="agy-runtime-startup-update",
        )
        return self._startup_task

    async def _run_startup_check(self) -> None:
        await self.check_and_update(trigger=RuntimeCheckTrigger.STARTUP)

    async def shutdown(self) -> None:
        """Suppress broadcasts and cancel any in-flight startup update cleanly before ACP close."""
        self._shutting_down = True
        task = self._startup_task
        self._startup_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def check_and_update(
        self,
        *,
        trigger: RuntimeCheckTrigger = RuntimeCheckTrigger.MANUAL,
    ) -> RuntimeUpdateResponse:
        """Run single-flight `agy update`, refresh catalog on version change, & recycle idle old."""
        if self._updating:
            if trigger == RuntimeCheckTrigger.MANUAL:
                raise HubError(
                    "UPDATE_IN_PROGRESS",
                    "An agy CLI update check is already in progress.",
                    status_code=409,
                )
            return RuntimeUpdateResponse(
                changed=False,
                previous_version=self._previous_version,
                current_version=self._disk_version,
                recycled_count=0,
                recycled_results=[],
                runtime=self.build_snapshot_cached(),
            )

        self._updating = True
        self._update_status = RuntimeUpdateStatus.UPDATING
        self._last_check_trigger = trigger
        self._update_error = None
        self.broadcast_snapshot()

        try:
            try:
                result = await self._runtime_client.run_update_async(
                    timeout_sec=self._update_timeout_sec
                )
            except asyncio.CancelledError:
                if self._update_status == RuntimeUpdateStatus.UPDATING:
                    self._update_status = RuntimeUpdateStatus.IDLE
                raise
            except AgySdkError as exc:
                hub_err = sdk_error_to_hub_error(exc)
                with suppress(Exception):
                    await asyncio.to_thread(self._probe_disk_state)
                self._last_check_at = utc_now_iso()
                self._update_status = RuntimeUpdateStatus.ERROR
                self._update_error = ErrorBody(
                    code=hub_err.code,
                    message=hub_err.message,
                    details=dict(hub_err.details),
                )
                self._updating = False
                self.broadcast_snapshot()
                if trigger == RuntimeCheckTrigger.MANUAL:
                    raise hub_err from exc
                logger.warning(
                    "Background agy startup update failed (%s): %s",
                    hub_err.code,
                    hub_err.message,
                )
                return RuntimeUpdateResponse(
                    changed=False,
                    previous_version=self._previous_version,
                    current_version=self._disk_version,
                    recycled_count=0,
                    recycled_results=[],
                    runtime=self.build_snapshot_cached(),
                )
            except Exception as exc:
                with suppress(Exception):
                    await asyncio.to_thread(self._probe_disk_state)
                self._last_check_at = utc_now_iso()
                self._update_status = RuntimeUpdateStatus.ERROR
                self._update_error = ErrorBody(
                    code="AGY_UPDATE_FAILED",
                    message=f"Unexpected error during agy update: {exc}",
                    details={"cause": str(exc)},
                )
                self._updating = False
                self.broadcast_snapshot()
                if trigger == RuntimeCheckTrigger.MANUAL:
                    raise HubError(
                        "AGY_UPDATE_FAILED",
                        f"Unexpected error during agy update: {exc}",
                        status_code=502,
                        details={"cause": str(exc)},
                    ) from exc
                logger.warning("Background agy startup update raised unexpected error: %s", exc)
                return RuntimeUpdateResponse(
                    changed=False,
                    previous_version=self._previous_version,
                    current_version=self._disk_version,
                    recycled_count=0,
                    recycled_results=[],
                    runtime=self.build_snapshot_cached(),
                )

            self._disk_version = result.current_version
            self._executable_path = result.executable_path
            self._last_check_at = result.checked_at
            self._updater_state = _sdk_updater_state_to_hub(
                await asyncio.to_thread(self._runtime_client.get_updater_state)
            )
            if result.changed:
                self._previous_version = result.previous_version
                self._update_status = RuntimeUpdateStatus.UPDATED
                with suppress(Exception):
                    await asyncio.to_thread(self._model_catalog.get_models, force_refresh=True)
            else:
                self._update_status = RuntimeUpdateStatus.UP_TO_DATE
            self._update_error = None

            recycle_res = await self.recycle_idle_processes(agent_ids=None, _internal=True)
            self._updating = False
            self.broadcast_snapshot()
            return RuntimeUpdateResponse(
                changed=result.changed,
                previous_version=result.previous_version,
                current_version=result.current_version,
                recycled_count=recycle_res.recycled_count,
                recycled_results=recycle_res.results,
                runtime=self.build_snapshot_cached(),
            )
        finally:
            self._updating = False

    async def recycle_idle_processes(
        self,
        *,
        agent_ids: Sequence[str] | None = None,
        _internal: bool = False,
    ) -> ProcessActionResponse:
        """Close idle outdated pooled ACP processes while preserving `conversation_id`."""
        if not _internal and self._updating:
            raise HubError(
                "UPDATE_IN_PROGRESS",
                "Cannot recycle processes while an agy CLI update is in progress.",
                status_code=409,
            )

        if not _internal:
            await asyncio.to_thread(self._probe_disk_state)

        if agent_ids is None:
            snap = self.build_snapshot_cached()
            targets = [
                proc.agent_id
                for proc in snap.processes
                if proc.is_outdated and proc.status == RuntimeProcessStatus.IDLE
            ]
            is_single = False
        else:
            targets = _dedupe_ids(agent_ids)
            is_single = len(targets) == 1

        results: list[ProcessSwitchItem] = []
        for aid in targets:
            if is_single:
                results.append(await self._recycle_single_agent(aid, is_single=True))
                continue
            try:
                results.append(await self._recycle_single_agent(aid, is_single=False))
            except Exception as exc:
                results.append(
                    ProcessSwitchItem(
                        agent_id=aid,
                        outcome=ProcessSwitchOutcome.FAILED,
                        reason="unexpected_error",
                        error=ErrorBody(
                            code="PROCESS_RECYCLE_FAILED",
                            message=str(exc),
                            details={"agent_id": aid},
                        ),
                    )
                )

        if not _internal:
            self.broadcast_snapshot()
        return self._build_action_response(results)

    async def _recycle_single_agent(self, aid: str, *, is_single: bool) -> ProcessSwitchItem:
        evicted: AcpClient | None = None
        agent_name = ""
        prev_ver: str | None = None
        prev_pid: int | None = None

        async with self._agent_service.agent_lock(aid):
            try:
                cur = self._agent_service.assert_not_running_locked(aid)
            except HubError as exc:
                if is_single:
                    raise
                if exc.code == "AGENT_NOT_FOUND":
                    return ProcessSwitchItem(
                        agent_id=aid,
                        outcome=ProcessSwitchOutcome.SKIPPED,
                        reason="agent_not_found",
                    )
                if exc.code == "AGENT_BUSY":
                    agent = self._store.get_agent(aid)
                    live = self._agent_service.get_live_client_locked(aid)
                    return ProcessSwitchItem(
                        agent_id=aid,
                        agent_name=agent.name if agent is not None else "",
                        outcome=ProcessSwitchOutcome.SKIPPED,
                        reason="agent_running",
                        previous_version=live.server_version if live is not None else None,
                        previous_pid=live.pid if live is not None else None,
                    )
                return ProcessSwitchItem(
                    agent_id=aid,
                    outcome=ProcessSwitchOutcome.FAILED,
                    reason=exc.code.lower(),
                    error=ErrorBody(
                        code=exc.code,
                        message=exc.message,
                        details=dict(exc.details),
                    ),
                )

            agent_name = cur.name
            live_client = self._agent_service.get_live_client_locked(aid)
            if live_client is None:
                return ProcessSwitchItem(
                    agent_id=aid,
                    agent_name=agent_name,
                    outcome=ProcessSwitchOutcome.SKIPPED,
                    reason="no_live_process",
                )

            prev_ver = live_client.server_version
            prev_pid = live_client.pid
            if not _is_version_outdated(self._disk_version, prev_ver):
                reason = (
                    "already_current"
                    if (self._disk_version and prev_ver)
                    else "version_unknown"
                )
                return ProcessSwitchItem(
                    agent_id=aid,
                    agent_name=agent_name,
                    outcome=ProcessSwitchOutcome.SKIPPED,
                    reason=reason,
                    previous_version=prev_ver,
                    previous_pid=prev_pid,
                )

            evicted = self._agent_service.pop_live_client_locked(aid, expected=live_client)

        if evicted is not None:
            try:
                await evicted.close()
            except Exception as exc:
                if is_single:
                    raise HubError(
                        "PROCESS_RECYCLE_FAILED",
                        f"Failed to terminate ACP process for agent '{aid}': {exc}",
                        status_code=500,
                        details={"agent_id": aid, "pid": prev_pid},
                    ) from exc
                return ProcessSwitchItem(
                    agent_id=aid,
                    agent_name=agent_name,
                    outcome=ProcessSwitchOutcome.FAILED,
                    reason="close_failed",
                    previous_version=prev_ver,
                    previous_pid=prev_pid,
                    error=ErrorBody(
                        code="PROCESS_RECYCLE_FAILED",
                        message=str(exc),
                        details={"agent_id": aid, "pid": prev_pid},
                    ),
                )

        return ProcessSwitchItem(
            agent_id=aid,
            agent_name=agent_name,
            outcome=ProcessSwitchOutcome.RECYCLED,
            reason="recycled_idle",
            previous_version=prev_ver,
            previous_pid=prev_pid,
        )

    async def interrupt_and_resume_processes(
        self,
        *,
        agent_ids: Sequence[str] | None = None,
        source: Origin = Origin.HUMAN,
    ) -> ProcessActionResponse:
        """Interrupt running outdated ACP processes, terminate old binary, & resume on new."""
        if self._updating:
            raise HubError(
                "UPDATE_IN_PROGRESS",
                "Cannot interrupt and resume processes while an agy CLI update is in progress.",
                status_code=409,
            )

        await asyncio.to_thread(self._probe_disk_state)

        if agent_ids is None:
            snap = self.build_snapshot_cached()
            targets = [
                proc.agent_id
                for proc in snap.processes
                if proc.is_outdated and proc.status == RuntimeProcessStatus.RUNNING
            ]
            is_single = False
        else:
            targets = _dedupe_ids(agent_ids)
            is_single = len(targets) == 1

        results: list[ProcessSwitchItem] = []
        for aid in targets:
            if is_single:
                results.append(
                    await self._interrupt_and_resume_single_agent(
                        aid, is_single=True, source=source
                    )
                )
                continue
            try:
                results.append(
                    await self._interrupt_and_resume_single_agent(
                        aid, is_single=False, source=source
                    )
                )
            except Exception as exc:
                results.append(
                    ProcessSwitchItem(
                        agent_id=aid,
                        outcome=ProcessSwitchOutcome.FAILED,
                        reason="unexpected_error",
                        error=ErrorBody(
                            code="PROCESS_SWITCH_FAILED",
                            message=str(exc),
                            details={"agent_id": aid},
                        ),
                    )
                )

        self.broadcast_snapshot()
        return self._build_action_response(results)

    async def _interrupt_and_resume_single_agent(
        self,
        aid: str,
        *,
        is_single: bool,
        source: Origin,
    ) -> ProcessSwitchItem:
        lock = self._agent_service.agent_lock(aid)
        evicted_idle: AcpClient | None = None
        cancel_target: CancelTarget | None = None
        live_client: AcpClient | None = None
        agent_name = ""
        prev_ver: str | None = None
        prev_pid: int | None = None
        active_session_id_before: str | None = None

        async with lock:
            cur = self._store.get_agent(aid)
            if cur is None or self._agent_service.is_deleted(aid):
                if is_single:
                    raise HubError(
                        "AGENT_NOT_FOUND",
                        f"Agent '{aid}' was not found.",
                        status_code=404,
                        details={"agent_id": aid},
                    )
                return ProcessSwitchItem(
                    agent_id=aid,
                    outcome=ProcessSwitchOutcome.SKIPPED,
                    reason="agent_not_found",
                )

            agent_name = cur.name
            active_session_id_before = cur.active_session_id
            if self._agent_service.is_busy_operation_locked(aid):
                if is_single:
                    self._agent_service.assert_no_busy_operation_locked(aid)
                live_busy = self._agent_service.get_live_client_locked(aid)
                return ProcessSwitchItem(
                    agent_id=aid,
                    agent_name=agent_name,
                    outcome=ProcessSwitchOutcome.SKIPPED,
                    reason="agent_busy_operation",
                    previous_version=live_busy.server_version if live_busy is not None else None,
                    previous_pid=live_busy.pid if live_busy is not None else None,
                )
            live_client = self._agent_service.get_live_client_locked(aid)
            if live_client is None:
                return ProcessSwitchItem(
                    agent_id=aid,
                    agent_name=agent_name,
                    outcome=ProcessSwitchOutcome.SKIPPED,
                    reason="no_live_process",
                )

            prev_ver = live_client.server_version
            prev_pid = live_client.pid
            if not _is_version_outdated(self._disk_version, prev_ver):
                reason = (
                    "already_current"
                    if (self._disk_version and prev_ver)
                    else "version_unknown"
                )
                return ProcessSwitchItem(
                    agent_id=aid,
                    agent_name=agent_name,
                    outcome=ProcessSwitchOutcome.SKIPPED,
                    reason=reason,
                    previous_version=prev_ver,
                    previous_pid=prev_pid,
                )

            cancel_target = self._agent_service.snapshot_cancel_target_locked(
                aid, cur, "切换新版 agy 自动打断并续跑"
            )
            if cancel_target is None:
                evicted_idle = self._agent_service.pop_live_client_locked(
                    aid, expected=live_client
                )

        if cancel_target is None:
            if evicted_idle is not None:
                with suppress(Exception):
                    await evicted_idle.close()
            return ProcessSwitchItem(
                agent_id=aid,
                agent_name=agent_name,
                outcome=ProcessSwitchOutcome.RECYCLED,
                reason="became_idle_before_interrupt",
                previous_version=prev_ver,
                previous_pid=prev_pid,
            )

        cancelled_turn_id = cancel_target.turn_id
        await self._agent_service.cancel_and_settle_unlocked(aid, cancel_target)

        evicted_after_cancel: AcpClient | None = None
        post_cancel_item: ProcessSwitchItem | None = None
        async with lock:
            evicted_after_cancel = self._agent_service.pop_live_client_locked(
                aid, expected=live_client
            )
            after = self._store.get_agent(aid)
            if after is None or self._agent_service.is_deleted(aid):
                post_cancel_item = ProcessSwitchItem(
                    agent_id=aid,
                    agent_name=agent_name,
                    outcome=ProcessSwitchOutcome.RECYCLED,
                    reason="agent_deleted_during_interrupt",
                    previous_version=prev_ver,
                    previous_pid=prev_pid,
                    cancelled_turn_id=cancelled_turn_id,
                )
            elif after.status == AgentStatus.CLOSED:
                post_cancel_item = ProcessSwitchItem(
                    agent_id=aid,
                    agent_name=after.name,
                    outcome=ProcessSwitchOutcome.RECYCLED,
                    reason="agent_closed_during_interrupt",
                    previous_version=prev_ver,
                    previous_pid=prev_pid,
                    cancelled_turn_id=cancelled_turn_id,
                )
            elif after.active_session_id != active_session_id_before:
                post_cancel_item = ProcessSwitchItem(
                    agent_id=aid,
                    agent_name=after.name,
                    outcome=ProcessSwitchOutcome.RECYCLED,
                    reason="session_changed_during_interrupt",
                    previous_version=prev_ver,
                    previous_pid=prev_pid,
                    cancelled_turn_id=cancelled_turn_id,
                )
            elif cancelled_turn_id is None:
                post_cancel_item = ProcessSwitchItem(
                    agent_id=aid,
                    agent_name=after.name,
                    outcome=ProcessSwitchOutcome.RECYCLED,
                    reason="cancelled_compact_no_resume",
                    previous_version=prev_ver,
                    previous_pid=prev_pid,
                    cancelled_turn_id=None,
                )
            else:
                try:
                    self._agent_service.assert_not_running_locked(aid)
                except HubError as busy_exc:
                    post_cancel_item = ProcessSwitchItem(
                        agent_id=aid,
                        agent_name=after.name,
                        outcome=ProcessSwitchOutcome.RECYCLED,
                        reason="new_turn_started_during_interrupt",
                        previous_version=prev_ver,
                        previous_pid=prev_pid,
                        cancelled_turn_id=cancelled_turn_id,
                        error=ErrorBody(
                            code=busy_exc.code,
                            message=busy_exc.message,
                            details=dict(busy_exc.details),
                        ),
                    )

        if evicted_after_cancel is not None:
            with suppress(Exception):
                await evicted_after_cancel.close()

        if post_cancel_item is not None:
            return post_cancel_item

        try:
            send_res = await self._agent_service.send_message(
                aid,
                SendMessageRequest(
                    prompt=DEFAULT_RESUME_AFTER_UPGRADE_PROMPT,
                    source=source,
                    interrupt=False,
                    wait=False,
                ),
                expected_session_id=active_session_id_before,
            )
        except HubError as exc:
            return ProcessSwitchItem(
                agent_id=aid,
                agent_name=agent_name,
                outcome=ProcessSwitchOutcome.FAILED,
                reason=exc.code.lower(),
                previous_version=prev_ver,
                previous_pid=prev_pid,
                cancelled_turn_id=cancelled_turn_id,
                error=ErrorBody(
                    code=exc.code,
                    message=exc.message,
                    details=dict(exc.details),
                ),
            )

        return ProcessSwitchItem(
            agent_id=aid,
            agent_name=agent_name,
            outcome=ProcessSwitchOutcome.RESUMED,
            reason="interrupted_and_resumed",
            previous_version=prev_ver,
            previous_pid=prev_pid,
            cancelled_turn_id=cancelled_turn_id,
            resumed_turn_id=send_res.turn_id,
        )

    def _build_action_response(self, results: list[ProcessSwitchItem]) -> ProcessActionResponse:
        return ProcessActionResponse(
            results=results,
            recycled_count=sum(
                1 for item in results if item.outcome == ProcessSwitchOutcome.RECYCLED
            ),
            resumed_count=sum(
                1 for item in results if item.outcome == ProcessSwitchOutcome.RESUMED
            ),
            skipped_count=sum(
                1 for item in results if item.outcome == ProcessSwitchOutcome.SKIPPED
            ),
            failed_count=sum(
                1 for item in results if item.outcome == ProcessSwitchOutcome.FAILED
            ),
            runtime=self.build_snapshot_cached(),
        )
