"""Business-layer tests for lightweight trace projection, fast model switch & /compact."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agy_hub.biz.agent_service import AgentService
from agy_hub.biz.compact_service import CompactService
from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    AgentStatus,
    CompactSessionRequest,
    CompactStatus,
    CreateAgentRequest,
    HubError,
    McpServerInput,
    McpTransport,
    Origin,
    SendMessageRequest,
    ThinkingBlock,
    ToolCallRecord,
    ToolCallStatus,
    TraceMode,
    Turn,
    TurnStatus,
    UpdateAgentRequest,
    build_wait_command,
    new_id,
    utc_now_iso,
)
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_sdk.acp_client import AcpClient
from agy_sdk.errors import AgySdkError
from agy_sdk.profile_store import ProfileStore
from agy_sdk.types import AcpPromptResult

FAKE_ACP_SCRIPT = Path(__file__).resolve().parents[1] / "helpers" / "fake_acp.py"


def _make_env(
    tmp_path: Path, *, cancel_grace: float = 1.5
) -> tuple[SQLiteStore, EventBus, ProfileStore, AgentService, CompactService, Path, Path]:
    gemini = tmp_path / "gemini"
    (gemini / "config").mkdir(parents=True)
    (gemini / "config" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {}}), encoding="utf-8"
    )
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".git").mkdir()

    store = SQLiteStore(tmp_path / "hub.db")
    bus = EventBus(store)
    profiles = ProfileStore(tmp_path / "profiles", gemini)
    agent_svc = AgentService(
        store=store,
        profile_store=profiles,
        event_bus=bus,
        global_gemini_dir=gemini,
        agy_bin="agy",
        control_rpc_timeout_sec=5.0,
        cancel_grace_timeout_sec=cancel_grace,
        terminate_grace_sec=0.3,
        acp_command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
    )
    compact_svc = CompactService(store=store, event_bus=bus, agent_service=agent_svc)
    return store, bus, profiles, agent_svc, compact_svc, gemini, proj


async def test_model_only_patch_skips_profile_rebuild_and_returns_zero_turns(
    tmp_path: Path,
) -> None:
    _store, _bus, _profiles, agent_svc, _compact_svc, _gemini, proj = _make_env(tmp_path)
    try:
        created = agent_svc.create_agent(CreateAgentRequest(name="FastSwitch", cwd=str(proj)))
        aid = created.agent_id

        r1 = await agent_svc.send_message(aid, SendMessageRequest(prompt="turn 1", wait=True))
        r2 = await agent_svc.send_message(aid, SendMessageRequest(prompt="turn 2", wait=True))
        assert r1.status == TurnStatus.COMPLETED and r2.status == TurnStatus.COMPLETED

        live_before = agent_svc._acp_pool[aid]
        pid_before = live_before.pid
        assert pid_before is not None

        build_calls = 0
        orig_build = agent_svc._build_profile_for

        def _counting_build(*args: Any, **kwargs: Any) -> Path:
            nonlocal build_calls
            build_calls += 1
            return orig_build(*args, **kwargs)

        agent_svc._build_profile_for = _counting_build  # type: ignore[method-assign]

        # 1. Model-only PATCH skips disk profile rewrite, hot-switches live ACP, returns 0 turns
        patched = await agent_svc.update_agent(
            aid, UpdateAgentRequest(model="claude-opus-5-5-high")
        )
        assert build_calls == 0
        assert patched.model == "claude-opus-5-5-high"
        assert patched.turns == []
        assert patched.compacts == []
        assert patched.total_turns == 2
        assert patched.has_more_turns is True
        assert patched.remaining_turns == 2
        assert agent_svc._acp_pool[aid] is live_before
        assert agent_svc._acp_pool[aid].pid == pid_before

        r3 = await agent_svc.send_message(aid, SendMessageRequest(prompt="after switch", wait=True))
        assert r3.status == TurnStatus.COMPLETED
        assert "[claude-opus-5-5-high|" in r3.turn.assistant_markdown

        # 2. Name PATCH also skips the profile rewrite (the name is not part of the profile)
        await agent_svc.update_agent(aid, UpdateAgentRequest(name="FastSwitch Renamed"))
        assert build_calls == 0

        # 3. MCP PATCH still runs anti-recursion validation (fails closed RECURSIVE_MCP_FORBIDDEN)
        with pytest.raises(AgySdkError) as rec_exc:
            await agent_svc.update_agent(
                aid,
                UpdateAgentRequest(
                    mcp_servers=[
                        McpServerInput(
                            name="self_loop",
                            transport=McpTransport.STDIO,
                            command="agy-agent",
                            args=["mcp"],
                        )
                    ]
                ),
            )
        assert rec_exc.value.code == "RECURSIVE_MCP_FORBIDDEN"
    finally:
        await agent_svc.shutdown_all_sessions()


async def test_lightweight_summary_projection_cursor_pagination_and_mcp_compat(
    tmp_path: Path,
) -> None:
    store, _bus, _profiles, agent_svc, _compact_svc, _gemini, proj = _make_env(tmp_path)
    try:
        created = agent_svc.create_agent(CreateAgentRequest(name="HeavyTrace", cwd=str(proj)))
        aid = created.agent_id
        sid = created.active_session_id
        assert sid is not None

        # Seed 15 heavy historical turns (each ~20 KiB thinking + tool output)
        heavy_thought = "深度分析推理过程 " + ("A" * 8192)
        heavy_output = "Tool output payload " + ("Z" * 12288)
        seeded_ids: list[str] = []
        for idx in range(1, 16):
            tid = new_id("trn")
            seeded_ids.append(tid)
            store.create_turn(
                Turn(
                    turn_id=tid,
                    agent_id=aid,
                    session_id=sid,
                    source=Origin.HUMAN,
                    status=TurnStatus.COMPLETED,
                    created_at=utc_now_iso(),
                    finished_at=utc_now_iso(),
                    duration_ms=120,
                    wait_command=build_wait_command(aid, tid),
                    user_prompt=f"historical prompt #{idx}",
                    thinking=[
                        ThinkingBlock(
                            id="th_1",
                            summary="分析阶段",
                            content=heavy_thought,
                            duration_ms=40,
                        )
                    ],
                    tool_calls=[
                        ToolCallRecord(
                            id="tc_1",
                            tool_name="read_file",
                            status=ToolCallStatus.OK,
                            duration_ms=25,
                            args='{"path": "src/app.py"}',
                            output=heavy_output,
                        )
                    ],
                    assistant_markdown=f"answer #{idx}",
                )
            )

        # Plus 1 real [TOOL] turn through fake_acp -> verify live/terminal SSE projection fields
        live_res = await agent_svc.send_message(
            aid, SendMessageRequest(prompt="[TOOL] live trace check", wait=True)
        )
        assert live_res.status == TurnStatus.COMPLETED
        assert live_res.turn.tool_calls[0].summary != ""
        assert live_res.turn.tool_calls[0].size_bytes > 0
        assert live_res.turn.tool_calls[0].detail_loaded is True

        events = store.list_events_after(0, agent_id=aid)
        tool_evs = [e for e in events if e.type in ("turn.tool_call", "turn.tool_call_update")]
        assert len(tool_evs) >= 2
        for ev in tool_evs:
            tc_payload = ev.payload["tool_call"]
            assert tc_payload["summary"] != ""
            assert tc_payload["size_bytes"] > 0
            assert tc_payload["detail_loaded"] is True

        # 1. Default get_agent_detail -> latest 10 turns in SUMMARY mode & >= 90% size drop
        summary_detail = agent_svc.get_agent_detail(aid)
        full_detail = agent_svc.get_agent_detail(aid, turn_limit=50, trace_mode=TraceMode.FULL)
        assert len(summary_detail.turns) == 10
        assert summary_detail.total_turns == 16
        assert summary_detail.has_more_turns is True
        assert summary_detail.remaining_turns == 6
        assert summary_detail.oldest_turn_id == seeded_ids[6]
        assert summary_detail.turns[0].thinking[0].content == ""
        assert summary_detail.turns[0].thinking[0].detail_loaded is False
        assert summary_detail.turns[0].thinking[0].size_bytes == len(heavy_thought.encode("utf-8"))
        assert summary_detail.turns[0].tool_calls[0].output == ""
        assert summary_detail.turns[0].tool_calls[0].args == ""
        assert summary_detail.turns[0].tool_calls[0].detail_loaded is False
        assert summary_detail.turns[0].tool_calls[0].summary == "src/app.py"

        summary_bytes = len(summary_detail.model_dump_json().encode("utf-8"))
        full_bytes = len(full_detail.model_dump_json().encode("utf-8"))
        assert (1.0 - summary_bytes / full_bytes) >= 0.90

        # 2. Cursor pagination fetches remaining 6 older turns chronologically
        older = agent_svc.get_messages(
            aid,
            before_turn_id=summary_detail.oldest_turn_id,
            limit=10,
            trace_mode=TraceMode.SUMMARY,
        )
        assert [t.turn_id for t in older.turns] == seeded_ids[:6]
        assert older.has_more is False
        assert older.remaining_turns == 0
        assert older.oldest_turn_id == seeded_ids[0]
        assert older.turns[0].tool_calls[0].detail_loaded is False

        # 3. On-demand single-turn FULL fetch restores complete content & sets detail_loaded=True
        single = agent_svc.get_messages(aid, turn_id=seeded_ids[0], trace_mode=TraceMode.FULL)
        assert len(single.turns) == 1
        assert single.turns[0].thinking[0].content == heavy_thought
        assert single.turns[0].thinking[0].detail_loaded is True
        assert single.turns[0].tool_calls[0].output == heavy_output
        assert single.turns[0].tool_calls[0].detail_loaded is True
        assert single.turns[0].tool_calls[0].size_bytes > len(heavy_output)

        # 4. Invalid pagination combos & unknown cursor fail closed (400 / 404)
        with pytest.raises(HubError) as conflict1:
            agent_svc.get_messages(aid, turn_id=seeded_ids[0], before_turn_id=seeded_ids[5])
        assert conflict1.value.status_code == 400 and conflict1.value.code == "INVALID_PAGINATION"

        with pytest.raises(HubError) as conflict2:
            agent_svc.get_messages(aid, before_turn_id=seeded_ids[5], offset=1)
        assert conflict2.value.status_code == 400 and conflict2.value.code == "INVALID_PAGINATION"

        with pytest.raises(HubError) as missing_cur:
            agent_svc.get_messages(aid, before_turn_id="trn_nonexistent")
        assert missing_cur.value.status_code == 404 and missing_cur.value.code == "TURN_NOT_FOUND"

        # 5. MCP backward compatibility when trace_mode=None: include_trace True->FULL, False->NONE
        mcp_full = agent_svc.get_messages(aid, limit=2, include_trace=True)
        assert mcp_full.turns[0].thinking[0].content == heavy_thought
        mcp_none = agent_svc.get_messages(aid, limit=2, include_trace=False)
        assert mcp_none.turns[0].thinking == [] and mcp_none.turns[0].tool_calls == []
    finally:
        await agent_svc.shutdown_all_sessions()


async def test_compact_lifecycle_seeded_next_turn_and_restart_persistence(tmp_path: Path) -> None:
    store, _bus, _profiles, agent_svc, compact_svc, gemini, proj = _make_env(tmp_path)
    try:
        created = agent_svc.create_agent(CreateAgentRequest(name="CompactAgent", cwd=str(proj)))
        aid = created.agent_id
        sid = created.active_session_id
        assert sid is not None

        # 1. Empty session -> 409 COMPACT_EMPTY_SESSION
        with pytest.raises(HubError) as empty_exc:
            await compact_svc.compact_session(aid, CompactSessionRequest(wait=True))
        assert empty_exc.value.status_code == 409
        assert empty_exc.value.code == "COMPACT_EMPTY_SESSION"

        # 2. Closed agent -> 409 AGENT_CLOSED
        await agent_svc.close_agent(aid)
        with pytest.raises(HubError) as closed_exc:
            await compact_svc.compact_session(aid, CompactSessionRequest(wait=True))
        assert closed_exc.value.status_code == 409 and closed_exc.value.code == "AGENT_CLOSED"
        await agent_svc.reopen_agent(aid)

        # 3. Execute 2 turns -> fake_acp accumulates usage to 120/60/20 (total 200)
        t1 = await agent_svc.send_message(aid, SendMessageRequest(prompt="建立方案架构", wait=True))
        t2 = await agent_svc.send_message(aid, SendMessageRequest(prompt="锁定接口契约", wait=True))
        assert t1.status == TurnStatus.COMPLETED and t2.status == TurnStatus.COMPLETED

        before_agent = store.get_agent(aid)
        assert before_agent is not None
        old_conv_id = before_agent.conversation_id
        assert old_conv_id is not None
        assert (
            before_agent.token_usage.input
            + before_agent.token_usage.output
            + before_agent.token_usage.thinking
            == 200
        )

        # 4. In-place compact (wait=True) -> atomic commit, old ACP evicted, exact SSE payloads
        cmp_res = await compact_svc.compact_session(
            aid, CompactSessionRequest(focus="保留API契约", wait=True)
        )
        assert cmp_res.status == CompactStatus.COMPLETED
        assert cmp_res.timed_out is False
        assert cmp_res.checkpoint is not None
        cp = cmp_res.checkpoint
        assert cp.covered_turns == 2
        assert cp.after_turn_id == t2.turn_id
        assert cp.focus == "保留API契约"
        assert cp.tokens_before == 200
        assert cp.tokens_after > 0
        assert "保留API契约" in cp.summary_markdown

        after_agent = store.get_agent(aid)
        assert after_agent is not None
        assert after_agent.status == AgentStatus.IDLE
        assert after_agent.active_turn_id is None
        assert after_agent.conversation_id is None
        assert aid not in agent_svc._acp_pool
        assert after_agent.token_usage.input == cp.tokens_after
        assert after_agent.token_usage.output == 0
        assert store.get_pending_compact_summary(sid) == cp.summary_markdown
        ses = store.get_session(aid, sid)
        assert ses is not None and ses.compact_count == 1

        # Verify exact durable SSE event payloads
        all_evs = store.list_events_after(0, agent_id=aid)
        started_ev = next(e for e in all_evs if e.type == "session.compact_started")
        assert set(started_ev.payload.keys()) == {
            "compact_id",
            "session_id",
            "focus",
            "covered_turns",
            "tokens_before",
            "agent_status",
            "active_step",
        }
        assert started_ev.payload["agent_status"] == "running"
        compacted_ev = next(e for e in all_evs if e.type == "session.compacted")
        assert set(compacted_ev.payload.keys()) == {
            "session_id",
            "checkpoint",
            "token_usage",
            "compact_count",
            "agent",
        }
        assert compacted_ev.payload["compact_count"] == 1

        # 5. Immediate duplicate compact -> 409 ALREADY_COMPACTED
        with pytest.raises(HubError) as dup_exc:
            await compact_svc.compact_session(aid, CompactSessionRequest(wait=True))
        assert dup_exc.value.status_code == 409 and dup_exc.value.code == "ALREADY_COMPACTED"

        # 6. Next turn starts new ACP, injects seed once, keeps turn.user_prompt clean,
        #    and first usage_update overwrites estimated baseline (60/30/10 replaces tokens_after)
        t3 = await agent_svc.send_message(aid, SendMessageRequest(prompt="继续下一步", wait=True))
        assert t3.status == TurnStatus.COMPLETED
        assert t3.turn.user_prompt == "继续下一步"
        assert "<compacted_context_summary>" not in t3.turn.user_prompt
        assert "<compacted_context_summary>" in t3.turn.assistant_markdown
        assert cp.summary_markdown[:25] in t3.turn.assistant_markdown
        assert store.get_pending_compact_summary(sid) == ""

        post_t3 = store.get_agent(aid)
        assert post_t3 is not None
        assert post_t3.conversation_id is not None and post_t3.conversation_id != old_conv_id
        # fake_acp turn 1 emits 60/30/10; even though tokens_after > 60, baseline was replaced!
        assert cp.tokens_after > 60
        assert post_t3.token_usage.input == 60
        assert post_t3.token_usage.output == 30
        assert post_t3.token_usage.thinking == 10

        # 7. Subsequent turn must NOT re-inject seed
        t4 = await agent_svc.send_message(aid, SendMessageRequest(prompt="普通后续轮", wait=True))
        assert t4.status == TurnStatus.COMPLETED
        assert "<compacted_context_summary>" not in t4.turn.assistant_markdown

        # 8. Second compact + simulated daemon restart -> checkpoint & seed survive cleanly
        cmp2 = await compact_svc.compact_session(aid, CompactSessionRequest(wait=True))
        assert cmp2.checkpoint is not None and cmp2.checkpoint.covered_turns == 2
        await agent_svc.shutdown_all_sessions()

        store2 = SQLiteStore(tmp_path / "hub.db")
        bus2 = EventBus(store2)
        profiles2 = ProfileStore(tmp_path / "profiles", gemini)
        agent_svc2 = AgentService(
            store=store2,
            profile_store=profiles2,
            event_bus=bus2,
            global_gemini_dir=gemini,
            agy_bin="agy",
            control_rpc_timeout_sec=5.0,
            cancel_grace_timeout_sec=1.5,
            terminate_grace_sec=0.3,
            acp_command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        )
        try:
            detail_after_restart = agent_svc2.get_agent_detail(aid)
            assert len(detail_after_restart.compacts) == 2
            assert store2.get_pending_compact_summary(sid) == cmp2.checkpoint.summary_markdown

            t5 = await agent_svc2.send_message(
                aid, SendMessageRequest(prompt="重启后首轮", wait=True)
            )
            assert t5.status == TurnStatus.COMPLETED
            assert t5.turn.user_prompt == "重启后首轮"
            assert "<compacted_context_summary>" in t5.turn.assistant_markdown
            assert store2.get_pending_compact_summary(sid) == ""
        finally:
            await agent_svc2.shutdown_all_sessions()
    finally:
        await agent_svc.shutdown_all_sessions()


async def test_compact_concurrency_cancel_failure_empty_summary_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _bus, _profiles, agent_svc, compact_svc, _gemini, proj = _make_env(tmp_path)
    try:
        created = agent_svc.create_agent(CreateAgentRequest(name="CompactEdge", cwd=str(proj)))
        aid = created.agent_id
        sid = created.active_session_id
        assert sid is not None

        # Turn 1 marks fake_acp session with [RESUME_FAIL] for later fallback testing
        t1 = await agent_svc.send_message(
            aid, SendMessageRequest(prompt="[RESUME_FAIL] 初始上下文记录", wait=True)
        )
        assert t1.status == TurnStatus.COMPLETED
        snap_before = store.get_agent(aid)
        assert snap_before is not None
        orig_conv_id = snap_before.conversation_id
        orig_usage = snap_before.token_usage.model_copy()

        # Helper hook to wait deterministically (zero sleep) until ACP is bound to active op
        bound_ev = asyncio.Event()
        orig_bind = agent_svc.bind_active_operation_acp_locked

        def _spy_bind(*args: Any, **kwargs: Any) -> None:
            orig_bind(*args, **kwargs)
            bound_ev.set()

        agent_svc.bind_active_operation_acp_locked = _spy_bind  # type: ignore[method-assign]

        # 1. Start [HOLD] compact -> active_turn_id=None, 409 busy, & clean cancel (0 DB diff)
        bound_ev.clear()
        hold_res = await compact_svc.compact_session(
            aid, CompactSessionRequest(focus="[HOLD]", wait=False)
        )
        assert hold_res.status == CompactStatus.RUNNING
        await asyncio.wait_for(bound_ev.wait(), timeout=5.0)

        running_agent = store.get_agent(aid)
        assert running_agent is not None
        assert running_agent.status == AgentStatus.RUNNING
        assert running_agent.active_turn_id is None

        with pytest.raises(HubError) as busy_cmp:
            await compact_svc.compact_session(aid, CompactSessionRequest(wait=False))
        assert busy_cmp.value.status_code == 409 and busy_cmp.value.code == "AGENT_BUSY"

        with pytest.raises(HubError) as busy_send:
            await agent_svc.send_message(aid, SendMessageRequest(prompt="blocked", interrupt=False))
        assert busy_send.value.status_code == 409 and busy_send.value.code == "AGENT_BUSY"

        cancel_res = await agent_svc.cancel_agent(aid, reason="用户点击停止")
        assert cancel_res.cancelled_turn_id is None
        assert cancel_res.status == AgentStatus.INTERRUPTED

        after_cancel = store.get_agent(aid)
        assert after_cancel is not None
        assert after_cancel.conversation_id == orig_conv_id
        assert after_cancel.token_usage == orig_usage
        assert store.list_session_compacts(aid, session_id=sid) == []
        assert store.get_pending_compact_summary(sid) == ""
        cancel_evs = [
            e
            for e in store.list_events_after(0, agent_id=aid)
            if e.type == "session.compact_cancelled"
        ]
        assert len(cancel_evs) == 1
        assert set(cancel_evs[0].payload.keys()) == {"compact_id", "session_id", "reason", "agent"}
        assert cancel_evs[0].payload["reason"] == "用户点击停止"

        # 2. Interrupt & Send during [HOLD] compact -> interrupted_turn_id=None & clean turn
        bound_ev.clear()
        await compact_svc.compact_session(aid, CompactSessionRequest(focus="[HOLD]", wait=False))
        await asyncio.wait_for(bound_ev.wait(), timeout=5.0)
        int_send = await agent_svc.send_message(
            aid, SendMessageRequest(prompt="打断压缩继续聊", interrupt=True, wait=True)
        )
        assert int_send.interrupted_turn_id is None
        assert int_send.status == TurnStatus.COMPLETED
        assert store.list_session_compacts(aid, session_id=sid) == []

        # 3. Mid-flight ACP crash ([CRASH]) -> 502 COMPACT_FAILED + SSE failed + 0 DB diff
        pre_crash = store.get_agent(aid)
        assert pre_crash is not None
        with pytest.raises(HubError) as crash_exc:
            await compact_svc.compact_session(
                aid, CompactSessionRequest(focus="[CRASH]", wait=True)
            )
        assert crash_exc.value.status_code == 502 and crash_exc.value.code == "COMPACT_FAILED"
        post_crash = store.get_agent(aid)
        assert post_crash is not None
        assert post_crash.status == AgentStatus.ERROR
        assert post_crash.conversation_id == pre_crash.conversation_id
        assert post_crash.token_usage == pre_crash.token_usage
        assert store.list_session_compacts(aid, session_id=sid) == []
        failed_evs = [
            e
            for e in store.list_events_after(0, agent_id=aid)
            if e.type == "session.compact_failed"
        ]
        assert len(failed_evs) == 1
        assert set(failed_evs[0].payload.keys()) == {"compact_id", "session_id", "error", "agent"}
        assert failed_evs[0].payload["error"]["code"] == "COMPACT_FAILED"

        # 4. Empty / whitespace summary -> 502 COMPACT_FAILED + zero DB mutation
        orig_session_prompt = AcpClient.session_prompt

        async def _blank_prompt(
            self: AcpClient,
            *,
            session_id: str,
            prompt_text: str,
            on_update: Callable[[dict[str, Any]], None] | None = None,
        ) -> AcpPromptResult:
            if on_update is not None:
                on_update(
                    {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "   \n\t  "},
                        },
                    }
                )
            return AcpPromptResult(stop_reason="end_turn", raw_result={})

        monkeypatch.setattr(AcpClient, "session_prompt", _blank_prompt)
        try:
            with pytest.raises(HubError) as blank_exc:
                await compact_svc.compact_session(aid, CompactSessionRequest(wait=True))
            assert blank_exc.value.status_code == 502 and blank_exc.value.code == "COMPACT_FAILED"
            assert store.list_session_compacts(aid, session_id=sid) == []
        finally:
            monkeypatch.setattr(AcpClient, "session_prompt", orig_session_prompt)

        # 5. Non-mutating fallback ([RESUME_FAIL] + evicted pool):
        #    (a) Cancelling ephemeral fallback compact emits NO session.recreated & keeps conv_id
        evicted = agent_svc.pop_live_client_locked(aid)
        if evicted is not None:
            await evicted.close()
        assert aid not in agent_svc._acp_pool

        bound_ev.clear()
        await compact_svc.compact_session(aid, CompactSessionRequest(focus="[HOLD]", wait=False))
        await asyncio.wait_for(bound_ev.wait(), timeout=5.0)
        ephemeral_client, _ephemeral_sid = agent_svc._active_operation_acp[aid]
        fb_cancel = await agent_svc.cancel_agent(aid, reason="取消回退压缩")
        assert fb_cancel.cancelled_turn_id is None
        assert not ephemeral_client.is_alive
        assert store.get_agent(aid) is not None
        assert store.get_agent(aid).conversation_id == orig_conv_id  # type: ignore[union-attr]
        assert not any(
            e.type == "session.recreated" for e in store.list_events_after(0, agent_id=aid)
        )

        #    (b) Successful fallback compact summarizes from SQLite turns without session.recreated
        fb_res = await compact_svc.compact_session(
            aid, CompactSessionRequest(focus="保留回退记录", wait=True)
        )
        assert fb_res.status == CompactStatus.COMPLETED
        assert fb_res.checkpoint is not None
        assert "<conversation_turns>" in fb_res.checkpoint.summary_markdown
        assert "初始上下文记录" in fb_res.checkpoint.summary_markdown
        assert "打断压缩继续聊" in fb_res.checkpoint.summary_markdown
        assert not any(
            e.type == "session.recreated" for e in store.list_events_after(0, agent_id=aid)
        )
    finally:
        await agent_svc.shutdown_all_sessions()
