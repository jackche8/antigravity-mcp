"""Business orchestration for in-place Hub session compaction coordinated via AgentService."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from agy_hub.biz.agent_service import AgentService, CompactAcpHandle
from agy_hub.logic.compact_prompt import (
    build_compact_prompt,
    build_fallback_compact_prompt,
    estimate_tokens,
)
from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    AgentStatus,
    CompactCheckpoint,
    CompactSessionRequest,
    CompactSessionResponse,
    CompactStatus,
    ErrorBody,
    HubError,
    HubEvent,
    TokenUsage,
    new_id,
    utc_now_iso,
)
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_sdk.acp_client import AcpClient, parse_acp_update
from agy_sdk.errors import AcpError, AcpProcessExitedError, AgySdkError


@dataclass(frozen=True)
class _CompactOutcome:
    status: CompactStatus
    checkpoint: CompactCheckpoint | None = None
    error: HubError | None = None


class CompactService:
    """Orchestrates in-place session compaction under AgentService's single lock & cancel table."""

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

    async def compact_session(
        self, agent_id: str, req: CompactSessionRequest
    ) -> CompactSessionResponse:
        """Start (or await) an in-place compaction checkpoint for the agent's active session."""
        done_ev = asyncio.Event() if req.wait else None
        outcome_box: list[_CompactOutcome] | None = [] if req.wait else None

        async with self._agent_service.agent_lock(agent_id):
            cur = self._agent_service.assert_idle_and_open_locked(agent_id)
            session_id = cur.active_session_id
            if not session_id:
                raise HubError(
                    "SESSION_NOT_FOUND",
                    f"Agent '{agent_id}' has no active session to compact.",
                    status_code=404,
                    details={"agent_id": agent_id},
                )

            state = self._store.get_session_compact_state(agent_id, session_id)
            if state.total_turns == 0 or state.latest_turn_id is None:
                raise HubError(
                    "COMPACT_EMPTY_SESSION",
                    f"Session '{session_id}' has no turns to compact.",
                    status_code=409,
                    details={"agent_id": agent_id, "session_id": session_id},
                )
            if state.uncovered_turns == 0:
                raise HubError(
                    "ALREADY_COMPACTED",
                    f"Session '{session_id}' has no new turns since the last compaction.",
                    status_code=409,
                    details={
                        "agent_id": agent_id,
                        "session_id": session_id,
                        "last_compact_id": (
                            state.last_compact.compact_id if state.last_compact else None
                        ),
                    },
                )

            compact_id = new_id("cmp")
            focus = req.focus or ""
            covered_turns = state.uncovered_turns
            after_turn_id = state.latest_turn_id
            tokens_before = (
                cur.token_usage.input + cur.token_usage.output + cur.token_usage.thinking
            )
            token_limit = cur.token_usage.limit
            start_step = "正在压缩上下文…"

            self._store.update_agent_runtime(
                agent_id,
                status=AgentStatus.RUNNING,
                active_turn_id=None,
                set_active_turn_id=True,
                active_step=start_step,
                elapsed_ms=0,
            )
            cancel_ev = asyncio.Event()
            task = asyncio.create_task(
                self._run_compact(
                    agent_id=agent_id,
                    session_id=session_id,
                    compact_id=compact_id,
                    after_turn_id=after_turn_id,
                    covered_turns=covered_turns,
                    focus=focus,
                    tokens_before=tokens_before,
                    token_limit=token_limit,
                    cancel_ev=cancel_ev,
                    done_ev=done_ev,
                    outcome_box=outcome_box,
                ),
                name=f"compact-{agent_id}-{compact_id}",
            )
            self._agent_service.register_active_operation_locked(agent_id, task, cancel_ev)
            self._event_bus.publish_durable(
                HubEvent(
                    type="session.compact_started",
                    agent_id=agent_id,
                    turn_id=None,
                    payload={
                        "compact_id": compact_id,
                        "session_id": session_id,
                        "focus": focus,
                        "covered_turns": covered_turns,
                        "tokens_before": tokens_before,
                        "agent_status": AgentStatus.RUNNING.value,
                        "active_step": start_step,
                    },
                )
            )

        if not req.wait or done_ev is None or outcome_box is None:
            return CompactSessionResponse(
                agent_id=agent_id,
                session_id=session_id,
                compact_id=compact_id,
                status=CompactStatus.RUNNING,
                timed_out=False,
                checkpoint=None,
            )

        try:
            await asyncio.wait_for(done_ev.wait(), timeout=req.timeout_sec)
        except TimeoutError:
            return CompactSessionResponse(
                agent_id=agent_id,
                session_id=session_id,
                compact_id=compact_id,
                status=CompactStatus.RUNNING,
                timed_out=True,
                checkpoint=None,
            )

        outcome = outcome_box[0]
        if outcome.error is not None:
            raise outcome.error
        return CompactSessionResponse(
            agent_id=agent_id,
            session_id=session_id,
            compact_id=compact_id,
            status=outcome.status,
            timed_out=False,
            checkpoint=outcome.checkpoint,
        )

    async def _run_compact(
        self,
        *,
        agent_id: str,
        session_id: str,
        compact_id: str,
        after_turn_id: str,
        covered_turns: int,
        focus: str,
        tokens_before: int,
        token_limit: int,
        cancel_ev: asyncio.Event,
        done_ev: asyncio.Event | None,
        outcome_box: list[_CompactOutcome] | None,
    ) -> None:
        current_task = asyncio.current_task()
        assert current_task is not None

        handle: CompactAcpHandle | None = None
        evicted_pooled: AcpClient | None = None
        outcome: _CompactOutcome | None = None

        async def _settle_cancelled(default_reason: str) -> _CompactOutcome:
            async with self._agent_service.agent_lock(agent_id):
                reason = self._agent_service.get_active_cancel_reason(agent_id, default_reason)
                self._agent_service.clear_active_operation_locked(agent_id, current_task)
                if (
                    not self._agent_service.is_deleted(agent_id)
                    and self._store.get_agent(agent_id) is not None
                ):
                    updated = self._store.update_agent_runtime(
                        agent_id,
                        status=AgentStatus.INTERRUPTED,
                        active_turn_id=None,
                        set_active_turn_id=True,
                        active_step=reason,
                        elapsed_ms=0,
                    )
                    if updated is not None:
                        self._event_bus.publish_durable(
                            HubEvent(
                                type="session.compact_cancelled",
                                agent_id=agent_id,
                                turn_id=None,
                                payload={
                                    "compact_id": compact_id,
                                    "session_id": session_id,
                                    "reason": reason,
                                    "agent": updated.model_dump(mode="json"),
                                },
                            )
                        )
            return _CompactOutcome(status=CompactStatus.CANCELLED, checkpoint=None)

        async def _settle_failed(
            *,
            cause_code: str,
            message: str,
            step_label: str,
            evict_pooled: bool,
        ) -> _CompactOutcome:
            nonlocal evicted_pooled
            error_details: dict[str, Any] = {
                "agent_id": agent_id,
                "session_id": session_id,
                "compact_id": compact_id,
                "cause": cause_code,
            }
            error_body = ErrorBody(code="COMPACT_FAILED", message=message, details=error_details)
            async with self._agent_service.agent_lock(agent_id):
                self._agent_service.clear_active_operation_locked(agent_id, current_task)
                if evict_pooled:
                    evicted_pooled = self._agent_service.pop_live_client_locked(agent_id)
                if (
                    not self._agent_service.is_deleted(agent_id)
                    and self._store.get_agent(agent_id) is not None
                ):
                    updated = self._store.update_agent_runtime(
                        agent_id,
                        status=AgentStatus.ERROR,
                        active_turn_id=None,
                        set_active_turn_id=True,
                        active_step=step_label,
                        elapsed_ms=0,
                    )
                    if updated is not None:
                        self._event_bus.publish_durable(
                            HubEvent(
                                type="session.compact_failed",
                                agent_id=agent_id,
                                turn_id=None,
                                payload={
                                    "compact_id": compact_id,
                                    "session_id": session_id,
                                    "error": error_body.model_dump(mode="json"),
                                    "agent": updated.model_dump(mode="json"),
                                },
                            )
                        )
            return _CompactOutcome(
                status=CompactStatus.CANCELLED,
                checkpoint=None,
                error=HubError("COMPACT_FAILED", message, status_code=502, details=error_details),
            )

        try:
            if cancel_ev.is_set() or self._agent_service.is_deleted(agent_id):
                outcome = await _settle_cancelled("上下文压缩已被取消")
                return

            handle = await self._agent_service.acquire_acp_for_compact(agent_id)

            async with self._agent_service.agent_lock(agent_id):
                self._agent_service.bind_active_operation_acp_locked(
                    agent_id, current_task, handle.client, handle.acp_session_id
                )
                cancelled_after_acquire = cancel_ev.is_set() or self._agent_service.is_deleted(
                    agent_id
                )
            if cancelled_after_acquire:
                outcome = await _settle_cancelled("上下文压缩已被取消")
                return

            if handle.is_fallback:
                last_compact, uncovered = self._store.get_uncovered_turns(agent_id, session_id)
                prompt_text = build_fallback_compact_prompt(
                    uncovered,
                    prior_summary=(
                        last_compact.summary_markdown if last_compact is not None else None
                    ),
                    focus=focus,
                )
            else:
                prompt_text = build_compact_prompt(focus=focus)

            chunks: list[str] = []

            def _on_update(params: dict[str, Any]) -> None:
                ev = parse_acp_update(params)
                if ev is not None and ev.kind == "message_delta" and ev.text:
                    chunks.append(ev.text)

            async def _watch_cancel(c: AcpClient, acp_sid: str) -> None:
                await cancel_ev.wait()
                if c.is_alive:
                    with suppress(AcpError):
                        await c.session_cancel(session_id=acp_sid)

            watcher = asyncio.create_task(_watch_cancel(handle.client, handle.acp_session_id))
            try:
                res = await handle.client.session_prompt(
                    session_id=handle.acp_session_id,
                    prompt_text=prompt_text,
                    on_update=_on_update,
                )
            finally:
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher

            if res.stop_reason.lower() in ("cancelled", "canceled") or cancel_ev.is_set():
                outcome = await _settle_cancelled("上下文压缩已被取消")
                return

            summary_markdown = "".join(chunks).strip()
            if not summary_markdown:
                outcome = await _settle_failed(
                    cause_code="COMPACT_EMPTY_SUMMARY",
                    message="上下文压缩返回空摘要，原会话未变更。",
                    step_label="上下文压缩失败：模型返回空摘要",
                    evict_pooled=False,
                )
                return

            tokens_after = estimate_tokens(summary_markdown)
            new_usage = TokenUsage(
                input=tokens_after,
                output=0,
                thinking=0,
                limit=token_limit,
            )
            checkpoint = CompactCheckpoint(
                compact_id=compact_id,
                agent_id=agent_id,
                session_id=session_id,
                after_turn_id=after_turn_id,
                covered_turns=covered_turns,
                focus=focus,
                tokens_before=tokens_before,
                tokens_after=tokens_after,
                summary_markdown=summary_markdown,
                created_at=utc_now_iso(),
            )
            done_step = f"已完成上下文压缩（覆盖 {covered_turns} 轮）"

            # Re-verify cancel/delete/active_session atomically under agent_lock right before commit
            async with self._agent_service.agent_lock(agent_id):
                latest_agent = self._store.get_agent(agent_id)
                if (
                    cancel_ev.is_set()
                    or self._agent_service.is_deleted(agent_id)
                    or latest_agent is None
                    or latest_agent.active_session_id != session_id
                ):
                    abort_reason = self._agent_service.get_active_cancel_reason(
                        agent_id, "上下文压缩在提交前已取消"
                    )
                    self._agent_service.clear_active_operation_locked(agent_id, current_task)
                    if not self._agent_service.is_deleted(agent_id) and latest_agent is not None:
                        updated = self._store.update_agent_runtime(
                            agent_id,
                            status=AgentStatus.INTERRUPTED,
                            active_turn_id=None,
                            set_active_turn_id=True,
                            active_step=abort_reason,
                            elapsed_ms=0,
                        )
                        if updated is not None:
                            self._event_bus.publish_durable(
                                HubEvent(
                                    type="session.compact_cancelled",
                                    agent_id=agent_id,
                                    turn_id=None,
                                    payload={
                                        "compact_id": compact_id,
                                        "session_id": session_id,
                                        "reason": abort_reason,
                                        "agent": updated.model_dump(mode="json"),
                                    },
                                )
                            )
                    outcome = _CompactOutcome(status=CompactStatus.CANCELLED, checkpoint=None)
                    return

                saved_checkpoint, compact_count, updated_agent = (
                    self._store.commit_session_compact(
                        checkpoint=checkpoint,
                        pending_compact_summary=summary_markdown,
                        new_token_usage=new_usage,
                        active_step=done_step,
                    )
                )
                evicted_pooled = self._agent_service.pop_live_client_locked(agent_id)
                self._agent_service.clear_active_operation_locked(agent_id, current_task)
                self._event_bus.publish_durable(
                    HubEvent(
                        type="session.compacted",
                        agent_id=agent_id,
                        turn_id=None,
                        payload={
                            "session_id": session_id,
                            "checkpoint": saved_checkpoint.model_dump(mode="json"),
                            "token_usage": new_usage.model_dump(mode="json"),
                            "compact_count": compact_count,
                            "agent": updated_agent.model_dump(mode="json"),
                        },
                    )
                )
                outcome = _CompactOutcome(
                    status=CompactStatus.COMPLETED, checkpoint=saved_checkpoint
                )
        except asyncio.CancelledError:
            outcome = await _settle_cancelled("上下文压缩已被取消")
        except AcpError as exc:
            if cancel_ev.is_set():
                outcome = await _settle_cancelled("上下文压缩已强制打断")
            else:
                cause = (
                    "ACP_PROCESS_EXITED"
                    if isinstance(exc, AcpProcessExitedError)
                    else "ACP_START_FAILED"
                )
                step_label = (
                    "上下文压缩失败：agy 进程异常退出"
                    if cause == "ACP_PROCESS_EXITED"
                    else "上下文压缩失败：ACP 协议调用失败"
                )
                outcome = await _settle_failed(
                    cause_code=cause,
                    message=str(exc),
                    step_label=step_label,
                    evict_pooled=bool(handle is not None and not handle.is_ephemeral),
                )
        except (HubError, AgySdkError) as exc:
            outcome = await _settle_failed(
                cause_code=exc.code,
                message=exc.message,
                step_label=f"上下文压缩失败：{exc.code}",
                evict_pooled=False,
            )
        except Exception as exc:
            outcome = await _settle_failed(
                cause_code="INTERNAL_ERROR",
                message=str(exc),
                step_label="上下文压缩失败：内部异常",
                evict_pooled=False,
            )
        finally:
            # Close ephemeral and evicted ACP subprocesses strictly OUTSIDE agent_lock
            to_close: list[AcpClient] = []
            if handle is not None and handle.is_ephemeral:
                to_close.append(handle.client)
            if evicted_pooled is not None and all(evicted_pooled is not c for c in to_close):
                to_close.append(evicted_pooled)
            for client in to_close:
                with suppress(Exception):
                    await client.close()

            if outcome_box is not None:
                outcome_box.append(
                    outcome
                    if outcome is not None
                    else _CompactOutcome(status=CompactStatus.CANCELLED, checkpoint=None)
                )
            if done_ev is not None:
                done_ev.set()
