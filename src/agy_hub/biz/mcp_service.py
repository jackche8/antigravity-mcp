"""Business orchestration for per-Agent MCP lifecycle controls, prewarm & batch reconnect."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path

from agy_hub.biz.agent_service import AgentService, CancelTarget
from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    AgentMcpActionResponse,
    AgentMcpItem,
    AgentMcpListResponse,
    AgentMcpReconnectRequest,
    AgentStatus,
    AgentSummary,
    ErrorBody,
    HubError,
    HubEvent,
    McpActionKind,
    McpBatchFailureItem,
    McpBatchReconnectItem,
    McpBatchReconnectRequest,
    McpBatchReconnectResponse,
    McpBatchResultSummary,
    McpCatalogRef,
    McpCatalogSource,
    McpConnectionState,
    McpMountSourceKind,
    McpReconnectOutcome,
    McpRuntimeAgentItem,
    McpRuntimeGroup,
    McpRuntimeResponse,
    McpServerStored,
    McpToggleRequest,
    McpTransport,
    Origin,
    SendMessageRequest,
    TurnStatus,
    utc_now_iso,
)
from agy_hub.logic.sdk_adapter import (
    hub_catalog_ref_to_sdk,
    hub_mcp_server_to_sdk,
    sdk_error_to_hub_error,
)
from agy_hub.logic.sqlite_store import AgentRecordWithSecrets, SQLiteStore
from agy_sdk.acp_client import AcpClient
from agy_sdk.errors import AcpError, AgySdkError
from agy_sdk.mcp_catalog import (
    ResolvedMcpMount,
    ResolvedMcpPlan,
    is_self_hub_mcp_server,
    resolve_agent_mcp_mounts,
)
from agy_sdk.types import McpServerConfig

logger = logging.getLogger(__name__)

DEFAULT_RESUME_AFTER_MCP_RECONNECT_PROMPT = (
    "MCP 服务已重新连接并完成预热，请基于当前对话上下文继续完成刚才被中断的任务。"
)

_SOURCE_KIND_PRIORITY: dict[McpMountSourceKind, int] = {
    McpMountSourceKind.CATALOG: 0,
    McpMountSourceKind.INHERITED: 1,
    McpMountSourceKind.CUSTOM: 2,
}


def _format_command_summary(server: McpServerConfig | None) -> str:
    if server is None:
        return ""
    if server.transport.value == McpTransport.HTTP.value:
        return (server.url or "").strip()
    parts = [server.command or "", *server.args]
    return " ".join(p for p in parts if p).strip()


def _normalize_optional_cwd(raw_cwd: str | None) -> str | None:
    if raw_cwd is None or not raw_cwd.strip():
        return None
    return str(Path(raw_cwd).expanduser().resolve())


def _trim_batch_summary(
    summary: McpBatchResultSummary,
    visible_agent_ids: set[str],
) -> McpBatchResultSummary | None:
    reconnected = [aid for aid in summary.reconnected_ids if aid in visible_agent_ids]
    resumed = [aid for aid in summary.resumed_ids if aid in visible_agent_ids]
    skipped_running = [aid for aid in summary.skipped_running_ids if aid in visible_agent_ids]
    skipped_closed = [aid for aid in summary.skipped_closed_ids if aid in visible_agent_ids]
    failed = [item for item in summary.failed if item.agent_id in visible_agent_ids]
    if not (reconnected or resumed or skipped_running or skipped_closed or failed):
        return None
    return McpBatchResultSummary(
        timestamp=summary.timestamp,
        interrupt=summary.interrupt,
        reconnected_ids=reconnected,
        resumed_ids=resumed,
        skipped_running_ids=skipped_running,
        skipped_closed_ids=skipped_closed,
        failed=failed,
    )


class McpService:
    """Owns per-Agent MCP start/stop/reconnect, immediate ACP prewarm & batch reconnect runtime."""

    def __init__(
        self,
        *,
        store: SQLiteStore,
        event_bus: EventBus,
        agent_service: AgentService,
        global_gemini_dir: Path,
    ) -> None:
        self._store = store
        self._event_bus = event_bus
        self._agent_service = agent_service
        self._global_gemini_dir = global_gemini_dir

        # In-memory live MCP runtime telemetry (single owner; purged on close/delete)
        self._reconnecting: dict[str, set[str] | None] = {}
        self._connected_at: dict[str, str] = {}
        self._mcp_errors: dict[str, dict[str, ErrorBody]] = {}
        self._agent_errors: dict[str, ErrorBody] = {}
        self._last_batch_results: dict[str, McpBatchResultSummary] = {}

        self._shutting_down = False
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._runtime_broadcast_pending = False

    # ------------------------------------------------------------------
    # Pool & Lifecycle Observers (NEVER read disk inside agent_lock!)
    # ------------------------------------------------------------------

    def on_pool_changed(self) -> None:
        """Non-blocking observer wired to `AgentService.add_on_pool_changed` (zero disk I/O)."""
        if self._shutting_down:
            return
        now = utc_now_iso()
        live_ids = {entry.agent_id for entry in self._agent_service.list_live_acp_entries()}
        for aid in live_ids:
            self._connected_at.setdefault(aid, now)
        for aid in list(self._connected_at):
            if aid not in live_ids:
                self._connected_at.pop(aid, None)
        self._schedule_runtime_broadcast()

    def on_agent_cleanup(self, agent_id: str) -> None:
        """Purge per-Agent in-memory telemetry on close or delete to prevent leaks."""
        self._reconnecting.pop(agent_id, None)
        self._connected_at.pop(agent_id, None)
        self._mcp_errors.pop(agent_id, None)
        self._agent_errors.pop(agent_id, None)
        if not self._shutting_down:
            self._schedule_runtime_broadcast()

    def _schedule_runtime_broadcast(self) -> None:
        """Coalesce async `mcp.runtime_updated` broadcasts outside any held `agent_lock`."""
        if self._shutting_down or self._runtime_broadcast_pending:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._runtime_broadcast_pending = True

        async def _run() -> None:
            try:
                # Yield once so calling lock releases before disk catalog scan runs.
                await asyncio.sleep(0)
                if self._shutting_down:
                    return
                self._runtime_broadcast_pending = False
                runtime = await asyncio.to_thread(self.get_mcps_runtime)
                if not self._shutting_down:
                    self._emit_runtime_updated(runtime)
            except asyncio.CancelledError:
                self._runtime_broadcast_pending = False
                raise
            except Exception:
                self._runtime_broadcast_pending = False
                logger.debug("Deferred mcp.runtime_updated broadcast failed", exc_info=True)

        task = loop.create_task(_run(), name="mcp-runtime-broadcast")
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def shutdown(self) -> None:
        """Suppress broadcasts and cleanly cancel/await background tasks before ACP teardown."""
        self._shutting_down = True
        self._runtime_broadcast_pending = False
        tasks = list(self._background_tasks)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()

    # ------------------------------------------------------------------
    # Single-Source Mount Resolution & Projections
    # ------------------------------------------------------------------

    def _resolve_mounts(
        self,
        *,
        cwd: Path,
        inherit_mcp: bool,
        catalog_refs: Sequence[McpCatalogRef],
        mcp_servers: Sequence[McpServerStored],
        disabled_inherited_mcps: Sequence[str],
        strict: bool,
    ) -> ResolvedMcpPlan:
        try:
            return resolve_agent_mcp_mounts(
                self._global_gemini_dir,
                cwd,
                inherit_mcp=inherit_mcp,
                catalog_refs=[hub_catalog_ref_to_sdk(r) for r in catalog_refs],
                mcp_servers=[hub_mcp_server_to_sdk(s) for s in mcp_servers],
                disabled_inherited_mcps=disabled_inherited_mcps,
                strict=strict,
            )
        except AgySdkError as exc:
            raise sdk_error_to_hub_error(exc) from exc

    def _is_mount_reconnecting(self, agent_id: str, mount: ResolvedMcpMount) -> bool:
        if agent_id not in self._reconnecting:
            return False
        targets = self._reconnecting[agent_id]
        if targets is None:
            return mount.enabled or mount.name in self._mcp_errors.get(agent_id, {})
        return mount.name in targets

    def _project_agent_mcps(
        self,
        rec: AgentRecordWithSecrets,
        *,
        live_pid: int | None,
    ) -> AgentMcpListResponse:
        agent = rec.summary
        agent_id = agent.agent_id
        cwd_path = Path(agent.cwd).expanduser().resolve()
        cwd_missing = not cwd_path.is_dir()
        cwd_err = (
            ErrorBody(
                code="INVALID_CWD",
                message=f"Agent cwd does not exist or is not a directory: {agent.cwd}",
                details={"cwd": agent.cwd},
            )
            if cwd_missing
            else None
        )

        plan = self._resolve_mounts(
            cwd=cwd_path,
            inherit_mcp=agent.inherit_mcp,
            catalog_refs=agent.catalog_refs,
            mcp_servers=rec.stored_mcp_servers,
            disabled_inherited_mcps=agent.disabled_inherited_mcps,
            strict=False,
        )

        err_map = self._mcp_errors.get(agent_id, {})
        conn_ts = self._connected_at.get(agent_id) if live_pid is not None else None
        items: list[AgentMcpItem] = []

        for mount in plan.mounts:
            srv = mount.server
            transport = (
                McpTransport(srv.transport.value) if srv is not None else McpTransport.STDIO
            )
            item_error: ErrorBody | None = None
            if self._is_mount_reconnecting(agent_id, mount):
                conn_state = McpConnectionState.RECONNECTING
            elif mount.blocked_reason is not None:
                conn_state = McpConnectionState.STOPPED
            elif mount.enabled and mount.missing_reason is not None:
                conn_state = McpConnectionState.ERROR
                item_error = ErrorBody(
                    code="MCP_CATALOG_MISSING",
                    message=mount.missing_reason,
                    details={"agent_id": agent_id, "name": mount.name},
                )
            elif mount.name in err_map:
                conn_state = McpConnectionState.ERROR
                item_error = err_map[mount.name]
            elif mount.enabled and cwd_err is not None:
                conn_state = McpConnectionState.ERROR
                item_error = cwd_err
            elif not mount.enabled:
                conn_state = McpConnectionState.STOPPED
            else:
                conn_state = McpConnectionState.ENABLED

            items.append(
                AgentMcpItem(
                    name=mount.name,
                    source_kind=McpMountSourceKind(mount.source_kind),
                    catalog_source=(
                        McpCatalogSource(mount.catalog_source.value)
                        if mount.catalog_source is not None
                        else None
                    ),
                    source_path=mount.source_path,
                    transport=transport,
                    command_summary=_format_command_summary(srv),
                    env_keys=list(srv.env_keys) if srv is not None else [],
                    header_keys=list(srv.header_keys) if srv is not None else [],
                    enabled=mount.enabled,
                    connection_state=conn_state,
                    connected_at=(
                        conn_ts if conn_state == McpConnectionState.ENABLED else None
                    ),
                    last_error=item_error,
                    can_toggle=mount.blocked_reason is None,
                    blocked_reason=mount.blocked_reason,
                )
            )

        agent_last_error = self._agent_errors.get(agent_id) or cwd_err
        return AgentMcpListResponse(
            agent_id=agent_id,
            agent_status=agent.status,
            inherit_mcp=agent.inherit_mcp,
            acp_pid=live_pid,
            conversation_id=agent.conversation_id,
            last_error=agent_last_error,
            mcps=items,
        )

    def _live_pid_for(self, agent_id: str) -> int | None:
        client = self._agent_service.get_live_client_locked(agent_id)
        return client.pid if client is not None else None

    def _emit_mcp_updated(self, view: AgentMcpListResponse) -> None:
        if self._shutting_down:
            return
        self._event_bus.publish_ephemeral(
            HubEvent(
                type="mcp.updated",
                agent_id=view.agent_id,
                turn_id=None,
                payload={"agent_mcps": view.model_dump(mode="json")},
            )
        )

    def _emit_runtime_updated(self, runtime: McpRuntimeResponse) -> None:
        if self._shutting_down:
            return
        self._event_bus.publish_ephemeral(
            HubEvent(
                type="mcp.runtime_updated",
                agent_id=None,
                turn_id=None,
                payload={"runtime": runtime.model_dump(mode="json")},
            )
        )

    def _publish_agent_updated(self, summary: AgentSummary) -> None:
        self._event_bus.publish_durable(
            HubEvent(
                type="agent.updated",
                agent_id=summary.agent_id,
                payload={"agent": summary.model_dump(mode="json")},
            )
        )

    # ------------------------------------------------------------------
    # Read Queries (Graceful Degradation on Missing CWD / Missing Catalog Ref)
    # ------------------------------------------------------------------

    def get_agent_mcps(self, agent_id: str) -> AgentMcpListResponse:
        """Return authoritative redacted MCP view for an Agent (supports CLOSED & degraded)."""
        if self._agent_service.is_deleted(agent_id):
            raise HubError(
                "AGENT_NOT_FOUND",
                f"Agent '{agent_id}' was not found.",
                status_code=404,
                details={"agent_id": agent_id},
            )
        rec = self._store.get_agent_with_secrets(agent_id)
        if rec is None:
            raise HubError(
                "AGENT_NOT_FOUND",
                f"Agent '{agent_id}' was not found.",
                status_code=404,
                details={"agent_id": agent_id},
            )
        return self._project_agent_mcps(rec, live_pid=self._live_pid_for(agent_id))

    def get_mcps_runtime(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        name: str | None = None,
    ) -> McpRuntimeResponse:
        """Aggregate mounted MCPs across scoped Agents with isolated `last_batch_result`."""
        normalized_cwd = _normalize_optional_cwd(cwd)
        clean_name = name.strip() if name and name.strip() else None
        agents = self._store.list_agents(project_id=project_id, cwd=normalized_cwd)
        project_names = {p.project_id: p.name for p in self._store.list_projects()}
        visible_agent_ids = {
            a.agent_id for a in agents if not self._agent_service.is_deleted(a.agent_id)
        }

        grouped_agents: dict[str, list[McpRuntimeAgentItem]] = {}
        group_meta: dict[str, AgentMcpItem] = {}

        for agent in agents:
            if agent.agent_id not in visible_agent_ids:
                continue
            rec = self._store.get_agent_with_secrets(agent.agent_id)
            if rec is None:
                continue
            view = self._project_agent_mcps(rec, live_pid=self._live_pid_for(agent.agent_id))
            proj_name = project_names.get(agent.project_id, "")
            for item in view.mcps:
                if item.blocked_reason is not None:
                    continue
                if clean_name is not None and item.name != clean_name:
                    continue
                grouped_agents.setdefault(item.name, []).append(
                    McpRuntimeAgentItem(
                        agent_id=agent.agent_id,
                        agent_name=agent.name,
                        project_id=agent.project_id,
                        project_name=proj_name,
                        status=agent.status,
                        enabled=item.enabled,
                        connection_state=item.connection_state,
                        last_error=item.last_error,
                    )
                )
                prev_meta = group_meta.get(item.name)
                if prev_meta is None:
                    group_meta[item.name] = item
                else:
                    # Prefer concrete metadata with command_summary & higher-canonical source kind
                    prev_rank = (
                        0 if prev_meta.command_summary else 1,
                        _SOURCE_KIND_PRIORITY.get(prev_meta.source_kind, 9),
                    )
                    cur_rank = (
                        0 if item.command_summary else 1,
                        _SOURCE_KIND_PRIORITY.get(item.source_kind, 9),
                    )
                    if cur_rank < prev_rank:
                        group_meta[item.name] = item

        groups: list[McpRuntimeGroup] = []
        for mcp_name, rows in grouped_agents.items():
            meta = group_meta[mcp_name]
            rows.sort(
                key=lambda r: (
                    0 if r.connection_state == McpConnectionState.ERROR else 1,
                    0 if r.status == AgentStatus.RUNNING else 1,
                    0 if r.enabled else 1,
                    r.agent_name.lower(),
                    r.agent_id,
                )
            )
            closed_count = sum(1 for r in rows if r.status == AgentStatus.CLOSED)
            stopped_count = sum(
                1 for r in rows if r.status != AgentStatus.CLOSED and not r.enabled
            )
            running_count = sum(
                1 for r in rows if r.status == AgentStatus.RUNNING and r.enabled
            )
            idle_count = sum(
                1
                for r in rows
                if r.status in (AgentStatus.IDLE, AgentStatus.INTERRUPTED, AgentStatus.ERROR)
                and r.enabled
            )
            error_count = sum(
                1 for r in rows if r.connection_state == McpConnectionState.ERROR
            )

            raw_batch = self._last_batch_results.get(mcp_name)
            batch_summary = (
                _trim_batch_summary(raw_batch, visible_agent_ids) if raw_batch is not None else None
            )

            groups.append(
                McpRuntimeGroup(
                    name=mcp_name,
                    source_kind=meta.source_kind,
                    catalog_source=meta.catalog_source,
                    transport=meta.transport,
                    command_summary=meta.command_summary,
                    total_agents=len(rows),
                    idle_count=idle_count,
                    running_count=running_count,
                    closed_count=closed_count,
                    stopped_count=stopped_count,
                    error_count=error_count,
                    agents=rows,
                    last_batch_result=batch_summary,
                )
            )

        groups.sort(
            key=lambda g: (
                0 if g.error_count > 0 else 1,
                -g.running_count,
                -g.total_agents,
                g.name.lower(),
            )
        )
        return McpRuntimeResponse(items=groups, total=len(groups))

    # ------------------------------------------------------------------
    # Candidate State Mutation (Pure Validation Before Any Side Effect)
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_candidate_state(
        rec: AgentRecordWithSecrets,
        plan: ResolvedMcpPlan,
        action: McpActionKind,
        mcp_name: str | None,
    ) -> tuple[list[McpCatalogRef], list[McpServerStored], list[str], bool]:
        """Validate target mount & compute next persisted MCP config without mutating input."""
        agent_id = rec.summary.agent_id
        cur_refs = [r.model_copy() for r in rec.summary.catalog_refs]
        cur_mcps = [s.model_copy(deep=True) for s in rec.stored_mcp_servers]
        cur_disabled_inh = list(rec.summary.disabled_inherited_mcps)

        if action == McpActionKind.RECONNECT and mcp_name is None:
            return cur_refs, cur_mcps, cur_disabled_inh, False

        assert mcp_name is not None
        mount = next((m for m in plan.mounts if m.name == mcp_name), None)
        if mount is None:
            raise HubError(
                "MCP_NOT_MOUNTED",
                f"MCP server '{mcp_name}' is not mounted on agent '{agent_id}'.",
                status_code=404,
                details={"agent_id": agent_id, "name": mcp_name},
            )
        if mount.blocked_reason is not None:
            raise HubError(
                "RECURSIVE_MCP_FORBIDDEN",
                f"MCP server '{mcp_name}' is blocked by anti-recursion policy "
                f"({mount.blocked_reason}).",
                status_code=400,
                details={
                    "agent_id": agent_id,
                    "name": mcp_name,
                    "blocked_reason": mount.blocked_reason,
                },
            )

        if action == McpActionKind.RECONNECT:
            if not mount.enabled:
                raise HubError(
                    "MCP_STOPPED",
                    f"MCP server '{mcp_name}' is currently stopped on agent '{agent_id}'; "
                    "start it before reconnecting.",
                    status_code=409,
                    details={"agent_id": agent_id, "name": mcp_name},
                )
            return cur_refs, cur_mcps, cur_disabled_inh, False

        target_enabled = action == McpActionKind.START
        changed = False

        if mount.source_kind == "custom":
            for srv in cur_mcps:
                if srv.name == mcp_name and srv.enabled != target_enabled:
                    srv.enabled = target_enabled
                    changed = True
        elif mount.source_kind == "catalog":
            # Deterministic multi-source convergence: update ALL same-name catalog_refs together
            for ref in cur_refs:
                if ref.name == mcp_name and ref.enabled != target_enabled:
                    ref.enabled = target_enabled
                    changed = True
        elif mount.source_kind == "inherited":
            if target_enabled:
                filtered = [n for n in cur_disabled_inh if n != mcp_name]
                if len(filtered) != len(cur_disabled_inh):
                    cur_disabled_inh = filtered
                    changed = True
            else:
                if mcp_name not in cur_disabled_inh:
                    cur_disabled_inh.append(mcp_name)
                    changed = True

        return cur_refs, cur_mcps, cur_disabled_inh, changed

    # ------------------------------------------------------------------
    # Single-Agent Start / Stop / Reconnect Orchestration
    # ------------------------------------------------------------------

    async def start_agent_mcp(
        self, agent_id: str, req: McpToggleRequest
    ) -> AgentMcpActionResponse:
        return await self._apply_agent_mcp_transition(
            agent_id,
            action=McpActionKind.START,
            mcp_name=req.name,
            interrupt=req.interrupt,
            source=req.source,
            emit_runtime_sse=True,
        )

    async def stop_agent_mcp(
        self, agent_id: str, req: McpToggleRequest
    ) -> AgentMcpActionResponse:
        return await self._apply_agent_mcp_transition(
            agent_id,
            action=McpActionKind.STOP,
            mcp_name=req.name,
            interrupt=req.interrupt,
            source=req.source,
            emit_runtime_sse=True,
        )

    async def reconnect_agent_mcp(
        self, agent_id: str, req: AgentMcpReconnectRequest
    ) -> AgentMcpActionResponse:
        return await self._apply_agent_mcp_transition(
            agent_id,
            action=McpActionKind.RECONNECT,
            mcp_name=req.name,
            interrupt=req.interrupt,
            source=req.source,
            emit_runtime_sse=True,
        )

    async def _apply_agent_mcp_transition(
        self,
        agent_id: str,
        *,
        action: McpActionKind,
        mcp_name: str | None,
        interrupt: bool,
        source: Origin,
        emit_runtime_sse: bool,
    ) -> AgentMcpActionResponse:
        if mcp_name is not None and is_self_hub_mcp_server(mcp_name):
            raise HubError(
                "RECURSIVE_MCP_FORBIDDEN",
                f"Controlling self-referencing MCP server '{mcp_name}' is forbidden.",
                status_code=400,
                details={"agent_id": agent_id, "name": mcp_name},
            )

        lock = self._agent_service.agent_lock(agent_id)
        op_token: str | None = None
        cancel_target: CancelTarget | None = None
        active_session_id_before: str | None = None
        was_running_turn_id: str | None = None

        # Phase A: Read-only preflight under lock BEFORE any cancellation or busy slot claim [B1]
        async with lock:
            if self._shutting_down or self._agent_service.is_shutting_down:
                raise HubError(
                    "HUB_SHUTTING_DOWN",
                    "Hub daemon is shutting down.",
                    status_code=503,
                    details={"agent_id": agent_id},
                )
            if self._agent_service.is_deleted(agent_id):
                raise HubError(
                    "AGENT_NOT_FOUND",
                    f"Agent '{agent_id}' was not found.",
                    status_code=404,
                    details={"agent_id": agent_id},
                )
            rec = self._store.get_agent_with_secrets(agent_id)
            if rec is None:
                raise HubError(
                    "AGENT_NOT_FOUND",
                    f"Agent '{agent_id}' was not found.",
                    status_code=404,
                    details={"agent_id": agent_id},
                )
            cur = rec.summary
            if cur.status == AgentStatus.CLOSED:
                raise HubError(
                    "AGENT_CLOSED",
                    f"Agent '{agent_id}' is closed. Reopen it before controlling MCPs.",
                    status_code=409,
                    details={"agent_id": agent_id},
                )
            # Concurrent exclusive operation (e.g. another MCP prewarm) ALWAYS fails 409 AGENT_BUSY
            self._agent_service.assert_no_busy_operation_locked(agent_id)

            is_running = (
                cur.status == AgentStatus.RUNNING
                or self._agent_service.has_live_task_locked(agent_id)
            )
            if is_running and not interrupt:
                raise HubError(
                    "AGENT_BUSY",
                    f"Agent '{agent_id}' is currently running; pass interrupt=true to interrupt, "
                    "prewarm fresh agy acp, and resume.",
                    status_code=409,
                    details={"agent_id": agent_id, "active_turn_id": cur.active_turn_id},
                )

            # Fail-closed read-only preflight (cwd + mount existence + MCP_STOPPED + disk catalog)
            cwd_path = Path(cur.cwd).expanduser().resolve()
            if not cwd_path.is_dir():
                raise HubError(
                    "INVALID_CWD",
                    f"Agent cwd does not exist or is not a directory: {cur.cwd}",
                    status_code=400,
                    details={"agent_id": agent_id, "cwd": cur.cwd},
                )
            cur_plan = self._resolve_mounts(
                cwd=cwd_path,
                inherit_mcp=cur.inherit_mcp,
                catalog_refs=cur.catalog_refs,
                mcp_servers=rec.stored_mcp_servers,
                disabled_inherited_mcps=cur.disabled_inherited_mcps,
                strict=False,
            )
            cand_refs, cand_mcps, cand_disabled_inh, state_changed = self._compute_candidate_state(
                rec, cur_plan, action, mcp_name
            )
            self._resolve_mounts(
                cwd=cwd_path,
                inherit_mcp=cur.inherit_mcp,
                catalog_refs=cand_refs,
                mcp_servers=cand_mcps,
                disabled_inherited_mcps=cand_disabled_inh,
                strict=True,
            )

            # Idempotent fast-path for non-running start/stop when already clean & in desired state
            if not is_running and action != McpActionKind.RECONNECT and not state_changed:
                has_mcp_err = mcp_name in self._mcp_errors.get(agent_id, {})
                has_agent_err = agent_id in self._agent_errors
                live_client_now = self._agent_service.get_live_client_locked(agent_id)
                if action == McpActionKind.STOP and not has_mcp_err and not has_agent_err:
                    snap = self._project_agent_mcps(
                        rec, live_pid=live_client_now.pid if live_client_now is not None else None
                    )
                    return AgentMcpActionResponse(
                        agent_id=agent_id,
                        action=action,
                        mcp_name=mcp_name,
                        acp_pid=snap.acp_pid,
                        conversation_id=cur.conversation_id,
                        agent_mcps=snap,
                    )
                if (
                    action == McpActionKind.START
                    and not has_mcp_err
                    and not has_agent_err
                    and live_client_now is not None
                ):
                    snap = self._project_agent_mcps(rec, live_pid=live_client_now.pid)
                    return AgentMcpActionResponse(
                        agent_id=agent_id,
                        action=action,
                        mcp_name=mcp_name,
                        acp_pid=snap.acp_pid,
                        conversation_id=cur.conversation_id,
                        agent_mcps=snap,
                    )

            # All preflight checks passed -> claim exclusive busy slot (released in try...finally)
            op_token = self._agent_service.begin_busy_operation_locked(
                agent_id, f"mcp_{action.value}"
            )
            if is_running:
                active_session_id_before = cur.active_session_id
                was_running_turn_id = self._agent_service.get_active_turn_id_locked(agent_id)
                cancel_target = self._agent_service.snapshot_cancel_target_locked(
                    agent_id, cur, f"MCP {action.value} 打断并重连"
                )

        assert op_token is not None
        final_view: AgentMcpListResponse | None = None
        final_pid: int | None = None
        final_conv_id: str | None = None

        try:
            # Phase B: Cancel & settle active turn/operation OUTSIDE agent_lock
            if cancel_target is not None:
                await self._agent_service.cancel_and_settle_unlocked(agent_id, cancel_target)

            # Phase C: Re-acquire lock, re-validate, rebuild profile, persist state, evict old ACP
            old_client: AcpClient | None = None
            updated_rec: AgentRecordWithSecrets
            async with lock:
                if self._shutting_down or self._agent_service.is_shutting_down:
                    raise HubError(
                        "HUB_SHUTTING_DOWN",
                        "Hub daemon is shutting down.",
                        status_code=503,
                        details={"agent_id": agent_id},
                    )
                if self._agent_service.is_deleted(agent_id):
                    raise HubError(
                        "AGENT_NOT_FOUND",
                        f"Agent '{agent_id}' was deleted during MCP transition.",
                        status_code=404,
                        details={"agent_id": agent_id},
                    )
                fresh_rec = self._store.get_agent_with_secrets(agent_id)
                if fresh_rec is None:
                    raise HubError(
                        "AGENT_NOT_FOUND",
                        f"Agent '{agent_id}' was not found.",
                        status_code=404,
                        details={"agent_id": agent_id},
                    )
                fresh_cur = fresh_rec.summary
                if fresh_cur.status == AgentStatus.CLOSED:
                    raise HubError(
                        "AGENT_CLOSED",
                        f"Agent '{agent_id}' was closed during MCP transition.",
                        status_code=409,
                        details={"agent_id": agent_id},
                    )
                if self._agent_service.has_live_task_locked(agent_id):
                    raise HubError(
                        "AGENT_BUSY",
                        f"Agent '{agent_id}' started a new turn during MCP transition.",
                        status_code=409,
                        details={"agent_id": agent_id},
                    )

                fresh_cwd = Path(fresh_cur.cwd).expanduser().resolve()
                if not fresh_cwd.is_dir():
                    raise HubError(
                        "INVALID_CWD",
                        f"Agent cwd does not exist or is not a directory: {fresh_cur.cwd}",
                        status_code=400,
                        details={"agent_id": agent_id, "cwd": fresh_cur.cwd},
                    )
                fresh_plan = self._resolve_mounts(
                    cwd=fresh_cwd,
                    inherit_mcp=fresh_cur.inherit_mcp,
                    catalog_refs=fresh_cur.catalog_refs,
                    mcp_servers=fresh_rec.stored_mcp_servers,
                    disabled_inherited_mcps=fresh_cur.disabled_inherited_mcps,
                    strict=False,
                )
                c_refs, c_mcps, c_disabled_inh, _changed2 = self._compute_candidate_state(
                    fresh_rec, fresh_plan, action, mcp_name
                )
                self._resolve_mounts(
                    cwd=fresh_cwd,
                    inherit_mcp=fresh_cur.inherit_mcp,
                    catalog_refs=c_refs,
                    mcp_servers=c_mcps,
                    disabled_inherited_mcps=c_disabled_inh,
                    strict=True,
                )

                # Fail-closed profile materialization BEFORE DB mutation
                candidate_summary = fresh_cur.model_copy(
                    update={
                        "catalog_refs": c_refs,
                        "mcp_servers": [s.to_public() for s in c_mcps],
                        "disabled_inherited_mcps": c_disabled_inh,
                    }
                )
                candidate_rec = AgentRecordWithSecrets(
                    summary=candidate_summary, stored_mcp_servers=c_mcps
                )
                try:
                    self._agent_service.rebuild_profile_for_agent(candidate_rec)
                except AgySdkError as exc:
                    raise sdk_error_to_hub_error(exc) from exc

                # Persist start/stop immediately & publish durable agent.updated BEFORE prewarm
                if action in (McpActionKind.START, McpActionKind.STOP):
                    persisted = self._store.update_agent_mcp_state(
                        agent_id,
                        catalog_refs=c_refs,
                        mcp_servers=c_mcps,
                        disabled_inherited_mcps=c_disabled_inh,
                    )
                    if persisted is None:
                        raise HubError(
                            "AGENT_NOT_FOUND",
                            f"Agent '{agent_id}' was not found.",
                            status_code=404,
                            details={"agent_id": agent_id},
                        )
                    self._publish_agent_updated(persisted)
                    reloaded = self._store.get_agent_with_secrets(agent_id)
                    assert reloaded is not None
                    updated_rec = reloaded
                else:
                    updated_rec = fresh_rec

                old_client = self._agent_service.pop_live_client_locked(agent_id)
                self._reconnecting[agent_id] = None if mcp_name is None else {mcp_name}
                reconnecting_view = self._project_agent_mcps(updated_rec, live_pid=None)
                self._emit_mcp_updated(reconnecting_view)

            # Phase D: Close old ACP process & immediately prewarm fresh agy acp OUTSIDE lock
            if old_client is not None:
                with suppress(Exception):
                    await old_client.close()

            try:
                new_client = await self._agent_service.spawn_and_prewarm_acp(agent_id, updated_rec)
            except asyncio.CancelledError:
                async with lock:
                    self._reconnecting.pop(agent_id, None)
                raise
            except (AcpError, AgySdkError, HubError, Exception) as exc:
                err_body = ErrorBody(
                    code="MCP_RECONNECT_FAILED",
                    message=f"Failed to prewarm agy acp for agent '{agent_id}': {exc}",
                    details={
                        "agent_id": agent_id,
                        "action": action.value,
                        "mcp_name": mcp_name,
                        "cause": str(exc),
                    },
                )
                err_view: AgentMcpListResponse | None = None
                async with lock:
                    self._reconnecting.pop(agent_id, None)
                    self._connected_at.pop(agent_id, None)
                    if mcp_name is not None:
                        self._mcp_errors.setdefault(agent_id, {})[mcp_name] = err_body
                        if action == McpActionKind.STOP:
                            self._agent_errors[agent_id] = err_body
                    else:
                        self._agent_errors[agent_id] = err_body
                        fail_plan = self._resolve_mounts(
                            cwd=Path(updated_rec.summary.cwd).expanduser().resolve(),
                            inherit_mcp=updated_rec.summary.inherit_mcp,
                            catalog_refs=updated_rec.summary.catalog_refs,
                            mcp_servers=updated_rec.stored_mcp_servers,
                            disabled_inherited_mcps=updated_rec.summary.disabled_inherited_mcps,
                            strict=False,
                        )
                        err_bucket = self._mcp_errors.setdefault(agent_id, {})
                        for m in fail_plan.mounts:
                            if m.enabled and m.blocked_reason is None:
                                err_bucket[m.name] = err_body
                    latest_rec = self._store.get_agent_with_secrets(agent_id)
                    if latest_rec is not None and not self._agent_service.is_deleted(agent_id):
                        err_view = self._project_agent_mcps(latest_rec, live_pid=None)
                        self._emit_mcp_updated(err_view)
                if emit_runtime_sse and not self._shutting_down:
                    self._emit_runtime_updated(self.get_mcps_runtime())
                raise HubError(
                    "MCP_RECONNECT_FAILED",
                    err_body.message,
                    status_code=502,
                    details=dict(err_body.details),
                ) from exc

            # Phase E: Re-acquire lock to install prewarmed live client & clear error state
            should_close_orphan = False
            async with lock:
                self._reconnecting.pop(agent_id, None)
                installed = self._agent_service.install_live_client_locked(agent_id, new_client)
                if not installed:
                    should_close_orphan = True
                else:
                    self._connected_at[agent_id] = utc_now_iso()
                    self._agent_errors.pop(agent_id, None)
                    self._mcp_errors.pop(agent_id, None)
                    final_rec = self._store.get_agent_with_secrets(agent_id) or updated_rec
                    final_pid = new_client.pid
                    final_conv_id = final_rec.summary.conversation_id
                    final_view = self._project_agent_mcps(final_rec, live_pid=final_pid)
                    self._emit_mcp_updated(final_view)

            if should_close_orphan:
                with suppress(Exception):
                    await new_client.close()
                raise HubError(
                    "AGENT_CLOSED",
                    f"Agent '{agent_id}' was closed or deleted while MCP reconnect completed.",
                    status_code=409,
                    details={"agent_id": agent_id},
                )

            if emit_runtime_sse and not self._shutting_down:
                self._emit_runtime_updated(self.get_mcps_runtime())
        finally:
            await self._agent_service.end_busy_operation(agent_id, op_token)

        assert final_view is not None

        # Phase F: AFTER releasing _busy_operations, conditionally auto-resume ONLY when the
        # interrupted turn actually reached TurnStatus.CANCELLED on the same active session [B1].
        interrupted_turn_id: str | None = None
        resumed_turn_id: str | None = None
        if interrupt and was_running_turn_id is not None:
            prev_turn = self._store.get_turn(agent_id, was_running_turn_id)
            if prev_turn is not None and prev_turn.status == TurnStatus.CANCELLED:
                interrupted_turn_id = was_running_turn_id
                cur_after = self._store.get_agent(agent_id)
                if (
                    cur_after is not None
                    and not self._agent_service.is_deleted(agent_id)
                    and cur_after.status != AgentStatus.CLOSED
                    and cur_after.active_session_id == active_session_id_before
                ):
                    try:
                        send_res = await self._agent_service.send_message(
                            agent_id,
                            SendMessageRequest(
                                prompt=DEFAULT_RESUME_AFTER_MCP_RECONNECT_PROMPT,
                                source=source,
                                interrupt=False,
                                wait=False,
                            ),
                            expected_session_id=active_session_id_before,
                        )
                        resumed_turn_id = send_res.turn_id
                        final_view = self.get_agent_mcps(agent_id)
                        self._emit_mcp_updated(final_view)
                        if emit_runtime_sse and not self._shutting_down:
                            self._emit_runtime_updated(self.get_mcps_runtime())
                    except HubError as exc:
                        logger.warning(
                            "Auto-resume after MCP reconnect skipped for %s (%s): %s",
                            agent_id,
                            exc.code,
                            exc.message,
                        )

        return AgentMcpActionResponse(
            agent_id=agent_id,
            action=action,
            mcp_name=mcp_name,
            interrupted_turn_id=interrupted_turn_id,
            resumed_turn_id=resumed_turn_id,
            acp_pid=final_pid,
            conversation_id=final_conv_id,
            agent_mcps=final_view,
        )

    # ------------------------------------------------------------------
    # Batch Reconnect by MCP Name (Scoped & Cross-Project Isolated)
    # ------------------------------------------------------------------

    async def batch_reconnect(
        self, req: McpBatchReconnectRequest
    ) -> McpBatchReconnectResponse:
        """Reconnect all scoped Agents with enabled mount `req.name` (running-safe by default)."""
        if is_self_hub_mcp_server(req.name):
            raise HubError(
                "RECURSIVE_MCP_FORBIDDEN",
                f"Batch reconnecting self-referencing MCP server '{req.name}' is forbidden.",
                status_code=400,
                details={"name": req.name},
            )

        cwd_filter: str | None = None
        if req.cwd is not None:
            resolved_cwd = Path(req.cwd).expanduser().resolve()
            if not resolved_cwd.is_dir():
                raise HubError(
                    "INVALID_CWD",
                    f"Directory does not exist or is not a directory: {req.cwd}",
                    status_code=400,
                    details={"cwd": req.cwd},
                )
            cwd_filter = str(resolved_cwd)

        agents = self._store.list_agents(project_id=req.project_id, cwd=cwd_filter)

        reconnected_ids: list[str] = []
        resumed_ids: list[str] = []
        skipped_running_ids: list[str] = []
        skipped_closed_ids: list[str] = []
        failed: list[McpBatchFailureItem] = []
        results: list[McpBatchReconnectItem] = []

        for agent in agents:
            aid = agent.agent_id
            if self._agent_service.is_deleted(aid):
                continue
            rec = self._store.get_agent_with_secrets(aid)
            if rec is None:
                continue

            plan = self._resolve_mounts(
                cwd=Path(rec.summary.cwd).expanduser().resolve(),
                inherit_mcp=rec.summary.inherit_mcp,
                catalog_refs=rec.summary.catalog_refs,
                mcp_servers=rec.stored_mcp_servers,
                disabled_inherited_mcps=rec.summary.disabled_inherited_mcps,
                strict=False,
            )
            mount = next(
                (
                    m
                    for m in plan.mounts
                    if m.name == req.name and m.enabled and m.blocked_reason is None
                ),
                None,
            )
            if mount is None:
                continue

            if rec.summary.status == AgentStatus.CLOSED:
                skipped_closed_ids.append(aid)
                results.append(
                    McpBatchReconnectItem(
                        agent_id=aid,
                        agent_name=rec.summary.name,
                        outcome=McpReconnectOutcome.SKIPPED,
                        reason="agent_closed",
                    )
                )
                continue

            is_running = (
                rec.summary.status == AgentStatus.RUNNING
                or self._agent_service.has_live_task_locked(aid)
            )
            if req.only_running and not is_running:
                results.append(
                    McpBatchReconnectItem(
                        agent_id=aid,
                        agent_name=rec.summary.name,
                        outcome=McpReconnectOutcome.SKIPPED,
                        reason="only_running_filter",
                    )
                )
                continue

            if is_running and not req.interrupt:
                skipped_running_ids.append(aid)
                results.append(
                    McpBatchReconnectItem(
                        agent_id=aid,
                        agent_name=rec.summary.name,
                        outcome=McpReconnectOutcome.SKIPPED,
                        reason="agent_running",
                    )
                )
                continue

            try:
                action_res = await self._apply_agent_mcp_transition(
                    aid,
                    action=McpActionKind.RECONNECT,
                    mcp_name=req.name,
                    interrupt=req.interrupt,
                    source=req.source,
                    emit_runtime_sse=False,
                )
                if action_res.resumed_turn_id is not None:
                    resumed_ids.append(aid)
                    outcome = McpReconnectOutcome.RESUMED
                    reason = "interrupted_and_resumed"
                else:
                    reconnected_ids.append(aid)
                    outcome = McpReconnectOutcome.RECONNECTED
                    reason = "reconnected"
                results.append(
                    McpBatchReconnectItem(
                        agent_id=aid,
                        agent_name=rec.summary.name,
                        outcome=outcome,
                        reason=reason,
                        acp_pid=action_res.acp_pid,
                        conversation_id=action_res.conversation_id,
                        cancelled_turn_id=action_res.interrupted_turn_id,
                        resumed_turn_id=action_res.resumed_turn_id,
                    )
                )
            except HubError as exc:
                if (
                    exc.code == "AGENT_BUSY"
                    and not req.interrupt
                    and "operation" not in exc.details
                ):
                    skipped_running_ids.append(aid)
                    results.append(
                        McpBatchReconnectItem(
                            agent_id=aid,
                            agent_name=rec.summary.name,
                            outcome=McpReconnectOutcome.SKIPPED,
                            reason="agent_running",
                        )
                    )
                elif exc.code == "AGENT_CLOSED":
                    skipped_closed_ids.append(aid)
                    results.append(
                        McpBatchReconnectItem(
                            agent_id=aid,
                            agent_name=rec.summary.name,
                            outcome=McpReconnectOutcome.SKIPPED,
                            reason="agent_closed",
                        )
                    )
                else:
                    err_body = ErrorBody(
                        code=exc.code,
                        message=exc.message,
                        details=dict(exc.details),
                    )
                    failed.append(
                        McpBatchFailureItem(
                            agent_id=aid,
                            agent_name=rec.summary.name,
                            code=exc.code,
                            message=exc.message,
                            details=dict(exc.details),
                        )
                    )
                    results.append(
                        McpBatchReconnectItem(
                            agent_id=aid,
                            agent_name=rec.summary.name,
                            outcome=McpReconnectOutcome.FAILED,
                            reason=exc.code.lower(),
                            error=err_body,
                        )
                    )
            except Exception as exc:
                err_body = ErrorBody(
                    code="MCP_RECONNECT_FAILED",
                    message=str(exc),
                    details={"agent_id": aid, "name": req.name},
                )
                failed.append(
                    McpBatchFailureItem(
                        agent_id=aid,
                        agent_name=rec.summary.name,
                        code="MCP_RECONNECT_FAILED",
                        message=str(exc),
                        details={"agent_id": aid, "name": req.name},
                    )
                )
                results.append(
                    McpBatchReconnectItem(
                        agent_id=aid,
                        agent_name=rec.summary.name,
                        outcome=McpReconnectOutcome.FAILED,
                        reason="mcp_reconnect_failed",
                        error=err_body,
                    )
                )

        self._last_batch_results[req.name] = McpBatchResultSummary(
            timestamp=utc_now_iso(),
            interrupt=req.interrupt,
            reconnected_ids=list(reconnected_ids),
            resumed_ids=list(resumed_ids),
            skipped_running_ids=list(skipped_running_ids),
            skipped_closed_ids=list(skipped_closed_ids),
            failed=list(failed),
        )

        # Broadcast authoritative global runtime snapshot over SSE, return scoped view to caller
        if not self._shutting_down:
            self._emit_runtime_updated(self.get_mcps_runtime())
        scoped_runtime = self.get_mcps_runtime(project_id=req.project_id, cwd=cwd_filter)

        return McpBatchReconnectResponse(
            name=req.name,
            interrupt=req.interrupt,
            only_running=req.only_running,
            reconnected_ids=reconnected_ids,
            resumed_ids=resumed_ids,
            skipped_running_ids=skipped_running_ids,
            skipped_closed_ids=skipped_closed_ids,
            failed=failed,
            results=results,
            runtime=scoped_runtime,
        )
