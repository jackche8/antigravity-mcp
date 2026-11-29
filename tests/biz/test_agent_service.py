"""Business-layer flow, concurrency, cancel/respawn & restart-recovery tests."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from agy_hub.biz.agent_service import AgentService
from agy_hub.biz.preset_service import PresetService
from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    AgentStatus,
    CloneAgentRequest,
    CreateAgentRequest,
    CreatePresetRequest,
    HubError,
    McpCatalogRef,
    McpCatalogSource,
    McpServerInput,
    McpTransport,
    Origin,
    RetryTurnRequest,
    SendMessageRequest,
    SystemPromptMode,
    TurnStatus,
    UpdateAgentRequest,
    UpdatePresetRequest,
)
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_sdk.acp_client import AcpClient
from agy_sdk.catalog import DEFAULT_MODEL
from agy_sdk.errors import AgySdkError, AgyValidationError
from agy_sdk.profile_store import MAX_SYSTEM_PROMPT_BYTES, ProfileStore

FAKE_ACP_SCRIPT = Path(__file__).resolve().parents[1] / "helpers" / "fake_acp.py"


def _make_env(
    tmp_path: Path, *, cancel_grace: float = 2.0
) -> tuple[SQLiteStore, EventBus, ProfileStore, PresetService, AgentService, Path, Path]:
    gemini = tmp_path / "gemini"
    (gemini / "config").mkdir(parents=True)
    (gemini / "config" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "codegraph": {
                        "command": "codegraph",
                        "args": ["serve", "--mcp"],
                        "env": {"SECRET_KEY": "do-not-leak"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    proj = tmp_path / "project_a"
    proj.mkdir()
    (proj / ".git").mkdir()

    store = SQLiteStore(tmp_path / "hub.db")
    bus = EventBus(store)
    profiles = ProfileStore(tmp_path / "profiles", gemini)
    preset_svc = PresetService(store=store, event_bus=bus, global_gemini_dir=gemini)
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
    return store, bus, profiles, preset_svc, agent_svc, gemini, proj


async def _wait_for_event_type(
    bus: EventBus, event_type: str, *, agent_id: str | None = None
) -> None:
    stream = bus.subscribe(agent_id=agent_id)
    try:
        while True:
            ev = await asyncio.wait_for(anext(stream), timeout=5.0)
            if ev.type == event_type:
                return
    finally:
        await stream.aclose()


async def test_preset_merge_and_agent_creation_overrides(tmp_path: Path) -> None:
    _store, _bus, profiles, preset_svc, agent_svc, _gemini, proj = _make_env(tmp_path)
    assert len(preset_svc.seed_defaults()) == 3

    preset = preset_svc.create_preset(
        CreatePresetRequest(
            name="CodeGraph Reviewer",
            description="Uses codegraph + secret custom API",
            model="claude-opus-5-5-high",
            mcp_server_names=["codegraph"],
            mcp_servers=[
                McpServerInput(
                    name="priv_api",
                    transport=McpTransport.HTTP,
                    url="https://priv.local/mcp",
                    headers={"Authorization": "Bearer top-secret"},
                )
            ],
            created_by=Origin.MCP,
        )
    )
    assert preset.created_by == Origin.MCP
    assert "top-secret" not in preset.model_dump_json()

    agent = agent_svc.create_agent(
        CreateAgentRequest(
            cwd=str(proj),
            preset_id=preset.preset_id,
            created_by=Origin.MCP,
        )
    )
    assert agent.model == "claude-opus-5-5-high"
    assert agent.created_by == Origin.MCP
    assert [r.name for r in agent.catalog_refs] == ["codegraph"]
    assert "top-secret" not in agent.model_dump_json()
    assert "do-not-leak" not in agent.model_dump_json()
    assert (profiles.profile_dir(agent.agent_id) / "config" / "mcp_config.json").is_file()

    # Override model explicitly
    override = agent_svc.create_agent(
        CreateAgentRequest(
            name="Pure Override",
            cwd=str(proj),
            preset_id=preset.preset_id,
            model=DEFAULT_MODEL,
            created_by=Origin.HUMAN,
        )
    )
    assert override.model == DEFAULT_MODEL
    await agent_svc.shutdown_all_sessions()


async def test_send_interrupt_busy_closed_reopen_retry_and_wait_timeout(tmp_path: Path) -> None:
    _store, bus, profiles, _preset_svc, agent_svc, _gemini, proj = _make_env(tmp_path)
    agent = agent_svc.create_agent(
        CreateAgentRequest(name="Worker", cwd=str(proj))
    )
    try:
        # 1. Sync turn with tool call
        res1 = await agent_svc.send_message(
            agent.agent_id,
            SendMessageRequest(prompt="[TOOL] analyze", source=Origin.MCP, wait=True),
        )
        assert res1.status == TurnStatus.COMPLETED
        assert res1.timed_out is False
        assert len(res1.turn.tool_calls) == 1
        assert res1.turn.tool_calls[0].tool_name == "read_file"
        assert DEFAULT_MODEL in res1.turn.assistant_markdown
        detail_after_1 = agent_svc.get_agent_detail(agent.agent_id)
        first_sid = detail_after_1.conversation_id
        assert first_sid is not None

        # 2. Start held async turn and wait for its tool_call event (zero sleeps)
        tool_ready = asyncio.create_task(
            _wait_for_event_type(bus, "turn.tool_call", agent_id=agent.agent_id)
        )
        res_hold = await agent_svc.send_message(
            agent.agent_id,
            SendMessageRequest(prompt="[HOLD] stay busy", source=Origin.HUMAN, wait=False),
        )
        assert res_hold.status == TurnStatus.RUNNING
        await tool_ready

        # 3. interrupt=False while running -> 409 AGENT_BUSY
        with pytest.raises(HubError) as busy_exc:
            await agent_svc.send_message(
                agent.agent_id,
                SendMessageRequest(prompt="nope", interrupt=False),
            )
        assert busy_exc.value.code == "AGENT_BUSY"
        assert busy_exc.value.status_code == 409

        # 4. PATCH while running -> 409 AGENT_BUSY
        with pytest.raises(HubError) as patch_busy:
            await agent_svc.update_agent(agent.agent_id, UpdateAgentRequest(name="Nope"))
        assert patch_busy.value.code == "AGENT_BUSY"

        # 5. wait_for_turn timeout returns timed_out=True WITHOUT cancelling the running turn
        wait_to = await agent_svc.wait_for_turn(
            agent.agent_id, turn_id=res_hold.turn_id, timeout_sec=0.05
        )
        assert wait_to.timed_out is True
        assert wait_to.status == TurnStatus.RUNNING
        assert agent_svc.get_agent_detail(agent.agent_id).status == AgentStatus.RUNNING

        # 6. interrupt=True replaces held turn in SAME ACP session
        res_replace = await agent_svc.send_message(
            agent.agent_id,
            SendMessageRequest(
                prompt="replacement task", source=Origin.CLI, interrupt=True, wait=True
            ),
        )
        assert res_replace.interrupted_turn_id == res_hold.turn_id
        assert res_replace.status == TurnStatus.COMPLETED
        assert agent_svc.get_agent_detail(agent.agent_id).conversation_id == first_sid
        msgs = agent_svc.get_messages(agent.agent_id, turn_id=res_hold.turn_id)
        assert msgs.turns[0].status == TurnStatus.CANCELLED

        # 7. close -> profile removed, send fails closed (409 AGENT_CLOSED) -> reopen -> send works
        closed = await agent_svc.close_agent(agent.agent_id)
        assert closed.status == AgentStatus.CLOSED
        assert not profiles.profile_dir(agent.agent_id).exists()
        with pytest.raises(HubError) as closed_exc:
            await agent_svc.send_message(agent.agent_id, SendMessageRequest(prompt="blocked"))
        assert closed_exc.value.code == "AGENT_CLOSED"
        with pytest.raises(HubError) as patch_closed_exc:
            await agent_svc.update_agent(agent.agent_id, UpdateAgentRequest(name="Blocked"))
        assert patch_closed_exc.value.code == "AGENT_CLOSED"
        assert patch_closed_exc.value.status_code == 409
        assert closed_exc.value.status_code == 409

        reopened = await agent_svc.reopen_agent(agent.agent_id)
        assert reopened.status == AgentStatus.IDLE
        assert profiles.profile_dir(agent.agent_id).is_dir()

        # 8. retry_turn creates a NEW turn preserving the original turn in history
        retried = await agent_svc.retry_turn(
            agent.agent_id,
            res_replace.turn_id,
            RetryTurnRequest(source=Origin.HUMAN, wait=True),
        )
        assert retried.turn_id != res_replace.turn_id
        assert retried.turn.user_prompt == "replacement task"
        assert retried.status == TurnStatus.COMPLETED
        all_msgs = agent_svc.get_messages(agent.agent_id, limit=20)
        assert all_msgs.total == 4
    finally:
        await agent_svc.shutdown_all_sessions()


async def test_patch_rules_cwd_immutable_model_live_and_profile_recycle(tmp_path: Path) -> None:
    store, _bus, _profiles, _preset_svc, agent_svc, _gemini, proj = _make_env(tmp_path)
    proj_b = tmp_path / "project_b"
    proj_b.mkdir()
    agent = agent_svc.create_agent(
        CreateAgentRequest(
            name="Editable",
            cwd=str(proj),
            mcp_servers=[
                McpServerInput(
                    name="custom_srv",
                    transport=McpTransport.HTTP,
                    url="https://api.local/mcp",
                    headers={"Authorization": "Bearer keep-secret"},
                )
            ],
        )
    )
    try:
        # Boot live session
        r1 = await agent_svc.send_message(
            agent.agent_id, SendMessageRequest(prompt="turn 1", wait=True)
        )
        assert DEFAULT_MODEL in r1.turn.assistant_markdown
        pid_before = agent_svc._acp_pool[agent.agent_id].pid
        assert pid_before is not None

        # PATCH changing cwd -> 422 CWD_IMMUTABLE
        with pytest.raises(HubError) as cwd_exc:
            await agent_svc.update_agent(agent.agent_id, UpdateAgentRequest(cwd=str(proj_b)))
        assert cwd_exc.value.code == "CWD_IMMUTABLE"
        assert cwd_exc.value.status_code == 422

        # Model-only PATCH updates live session in place via session/set_model (same PID!)
        await agent_svc.update_agent(
            agent.agent_id, UpdateAgentRequest(model="claude-opus-5-5-high")
        )
        assert agent_svc._acp_pool[agent.agent_id].pid == pid_before
        r2 = await agent_svc.send_message(
            agent.agent_id, SendMessageRequest(prompt="turn 2", wait=True)
        )
        assert "claude-opus-5-5-high" in r2.turn.assistant_markdown

        # Prompt+Model+MCP PATCH recycles idle subprocess & preserves omitted custom MCP secrets;
        # next turn MUST enforce new model via session/set_model after session/resume!
        await agent_svc.update_agent(
            agent.agent_id,
            UpdateAgentRequest(
                model="claude-sonnet-5-5-high",
                system_prompt="New strict instructions",
                mcp_servers=[
                    McpServerInput(
                        name="custom_srv",
                        transport=McpTransport.HTTP,
                        url="https://api.local/mcp",
                        headers=None,
                    )
                ],
            ),
        )
        assert agent.agent_id not in agent_svc._acp_pool
        stored = store.get_agent_with_secrets(agent.agent_id)
        assert stored is not None
        assert stored.stored_mcp_servers[0].headers == {"Authorization": "Bearer keep-secret"}

        # Next send spawns fresh subprocess (new PID) + session/resume + session/set_model
        r3 = await agent_svc.send_message(
            agent.agent_id, SendMessageRequest(prompt="turn 3", wait=True)
        )
        assert r3.status == TurnStatus.COMPLETED
        assert "claude-sonnet-5-5-high" in r3.turn.assistant_markdown
        assert agent_svc._acp_pool[agent.agent_id].pid != pid_before

        # Clone into project_b works cleanly and preserves stored secrets without exposing them
        cloned = agent_svc.clone_agent(
            agent.agent_id, CloneAgentRequest(cwd=str(proj_b), created_by=Origin.HUMAN)
        )
        assert cloned.cwd == str(proj_b.resolve())
        assert cloned.turns == []
        assert "keep-secret" not in cloned.model_dump_json()
        cloned_rec = store.get_agent_with_secrets(cloned.agent_id)
        assert cloned_rec is not None
        assert cloned_rec.stored_mcp_servers[0].headers == {"Authorization": "Bearer keep-secret"}
    finally:
        await agent_svc.shutdown_all_sessions()


async def test_concurrent_ten_interrupt_sends_and_post_kill_respawn(tmp_path: Path) -> None:
    store, bus, _profiles, _preset_svc, agent_svc, _gemini, proj = _make_env(
        tmp_path, cancel_grace=0.15
    )
    agent = agent_svc.create_agent(CreateAgentRequest(name="Concurrent", cwd=str(proj)))
    try:
        # 1. 10 simultaneous interrupt=True sends -> zero deadlocks, invariant: <=1 running turn
        responses = await asyncio.gather(
            *[
                agent_svc.send_message(
                    agent.agent_id,
                    SendMessageRequest(prompt=f"burst-{i}", interrupt=True, wait=False),
                )
                for i in range(10)
            ]
        )
        assert len(responses) == 10
        # Wait for whichever turn is still running (or latest) to reach terminal state
        latest_wait = await agent_svc.wait_for_turn(agent.agent_id, timeout_sec=10.0)
        assert latest_wait.status in (TurnStatus.COMPLETED, TurnStatus.CANCELLED)
        # Ensure all 10 turns settled cleanly (zero stuck RUNNING turns)
        all_turns = store.list_turns(agent.agent_id, limit=20)
        assert len(all_turns) == 10
        assert all(t.status != TurnStatus.RUNNING for t in all_turns)
        assert any(t.status == TurnStatus.COMPLETED for t in all_turns)

        # 2. [IGNORE_CANCEL] exceeds cancel grace -> force-kills subprocess, respawns & resumes!
        thought_ev = asyncio.create_task(
            _wait_for_event_type(bus, "turn.thought_delta", agent_id=agent.agent_id)
        )
        hung = await agent_svc.send_message(
            agent.agent_id, SendMessageRequest(prompt="[IGNORE_CANCEL] stuck", wait=False)
        )
        await thought_ev
        old_pid = agent_svc._acp_pool[agent.agent_id].pid

        recovered = await agent_svc.send_message(
            agent.agent_id,
            SendMessageRequest(prompt="after kill", interrupt=True, wait=True),
        )
        assert recovered.interrupted_turn_id == hung.turn_id
        assert recovered.status == TurnStatus.COMPLETED
        assert "after kill" in recovered.turn.assistant_markdown
        assert agent_svc._acp_pool[agent.agent_id].pid != old_pid
    finally:
        await agent_svc.shutdown_all_sessions()


async def test_waiter_broadcast_on_cancel_delete_crash_and_restart_recovery(tmp_path: Path) -> None:
    store, bus, profiles, _preset_svc, agent_svc, gemini, proj = _make_env(tmp_path)
    agent = agent_svc.create_agent(CreateAgentRequest(name="Waiters", cwd=str(proj)))
    try:
        # 1. Multiple waiters woken immediately on cancel_agent
        tool_ev = asyncio.create_task(
            _wait_for_event_type(bus, "turn.tool_call", agent_id=agent.agent_id)
        )
        hold1 = await agent_svc.send_message(
            agent.agent_id, SendMessageRequest(prompt="[HOLD] cancel me", wait=False)
        )
        await tool_ev
        w1 = asyncio.create_task(
            agent_svc.wait_for_turn(agent.agent_id, turn_id=hold1.turn_id, timeout_sec=10.0)
        )
        w2 = asyncio.create_task(
            agent_svc.wait_for_turn(agent.agent_id, turn_id=hold1.turn_id, timeout_sec=10.0)
        )
        cancel_res = await agent_svc.cancel_agent(agent.agent_id, reason="stop now")
        assert cancel_res.cancelled_turn_id == hold1.turn_id
        r1, r2 = await asyncio.gather(w1, w2)
        assert r1.status == TurnStatus.CANCELLED and r2.status == TurnStatus.CANCELLED

        # Idempotent cancel when already idle/interrupted
        noop = await agent_svc.cancel_agent(agent.agent_id)
        assert noop.cancelled_turn_id is None

        # 2. Subprocess crash mid-turn wakes waiter with ERROR and evicts dead client
        crash_res = await agent_svc.send_message(
            agent.agent_id, SendMessageRequest(prompt="[CRASH] boom", wait=True)
        )
        assert crash_res.status == TurnStatus.ERROR
        assert crash_res.turn.error_detail is not None
        assert crash_res.turn.error_detail.code == "ACP_PROCESS_EXITED"
        assert agent.agent_id not in agent_svc._acp_pool

        # 3. [RESUME_FAIL] + Daemon restart recovery -> audited session.recreated event!
        mark_res = await agent_svc.send_message(
            agent.agent_id, SendMessageRequest(prompt="[RESUME_FAIL] mark", wait=True)
        )
        assert mark_res.status == TurnStatus.COMPLETED
        old_sid = agent_svc.get_agent_detail(agent.agent_id).conversation_id
        assert old_sid is not None
        await agent_svc.shutdown_all_sessions()
        assert agent_svc.active_session_count == 0

        # Simulate brand-new Daemon instance against same SQLite store
        agent_svc_restarted = AgentService(
            store=store,
            profile_store=profiles,
            event_bus=bus,
            global_gemini_dir=gemini,
            agy_bin="agy",
            control_rpc_timeout_sec=5.0,
            cancel_grace_timeout_sec=1.0,
            terminate_grace_sec=0.3,
            acp_command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        )
        try:
            post_restart = await agent_svc_restarted.send_message(
                agent.agent_id, SendMessageRequest(prompt="resume after restart", wait=True)
            )
            assert post_restart.status == TurnStatus.COMPLETED
            new_sid = agent_svc_restarted.get_agent_detail(agent.agent_id).conversation_id
            assert new_sid is not None and new_sid != old_sid
            recreated_events = [
                e
                for e in store.list_events_after(0, agent_id=agent.agent_id)
                if e.type == "session.recreated"
            ]
            assert len(recreated_events) == 1
            assert recreated_events[0].payload["old_conversation_id"] == old_sid
            assert recreated_events[0].payload["new_conversation_id"] == new_sid

            # 4. Deleting a running agent wakes blocked waiters with 404 AGENT_DELETED
            # and persists agent.deleted with agent_id=None after FK cascade!
            tool_ev2 = asyncio.create_task(
                _wait_for_event_type(bus, "turn.tool_call", agent_id=agent.agent_id)
            )
            hold2 = await agent_svc_restarted.send_message(
                agent.agent_id, SendMessageRequest(prompt="[HOLD] delete me", wait=False)
            )
            await tool_ev2
            w_del = asyncio.create_task(
                agent_svc_restarted.wait_for_turn(
                    agent.agent_id, turn_id=hold2.turn_id, timeout_sec=10.0
                )
            )
            del_res = await agent_svc_restarted.delete_agent(agent.agent_id)
            assert del_res.deleted is True
            assert not profiles.profile_dir(agent.agent_id).exists()

            with pytest.raises(HubError) as del_wait_exc:
                await w_del
            assert del_wait_exc.value.code == "AGENT_DELETED"
            assert del_wait_exc.value.status_code == 404

            del_events = [e for e in store.list_events_after(0) if e.type == "agent.deleted"]
            assert len(del_events) == 1
            assert del_events[0].agent_id is None
            assert del_events[0].payload == {"agent_id": agent.agent_id}
        finally:
            await agent_svc_restarted.shutdown_all_sessions()
    finally:
        await agent_svc.shutdown_all_sessions()


async def test_cancel_mid_startup_reaps_acp_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling _ensure_acp_session mid-session/new MUST reap the child process group."""
    store, bus, profiles, _preset_svc, _agent_svc, gemini, proj = _make_env(tmp_path)
    hanging_svc = AgentService(
        store=store,
        profile_store=profiles,
        event_bus=bus,
        global_gemini_dir=gemini,
        agy_bin="agy",
        control_rpc_timeout_sec=30.0,
        cancel_grace_timeout_sec=0.1,
        terminate_grace_sec=0.2,
        acp_command_override=[
            sys.executable,
            "-u",
            str(FAKE_ACP_SCRIPT),
            "--hang-method",
            "session/new",
        ],
    )
    agent = hanging_svc.create_agent(CreateAgentRequest(name="MidInitCancel", cwd=str(proj)))

    entered_session_new = asyncio.Event()
    spawned_pids: list[int] = []
    orig_session_new = AcpClient.session_new

    async def _wrapped_session_new(
        self: AcpClient, *, cwd: str, mcp_servers: list[dict[str, Any]] | None = None
    ) -> str:
        if self.pid is not None:
            spawned_pids.append(self.pid)
        entered_session_new.set()
        return await orig_session_new(self, cwd=cwd, mcp_servers=mcp_servers)

    monkeypatch.setattr(AcpClient, "session_new", _wrapped_session_new)
    try:
        await hanging_svc.send_message(
            agent.agent_id, SendMessageRequest(prompt="hang on init", wait=False)
        )
        await asyncio.wait_for(entered_session_new.wait(), timeout=5.0)
        assert len(spawned_pids) == 1
        child_pid = spawned_pids[0]

        # Cancel active task while blocked inside session/new -> BaseException handler reaps child!
        task = hanging_svc._active_tasks[agent.agent_id]
        task.cancel()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=5.0)

        # Verify child process is completely gone (no orphan agy acp left alive)
        alive = True
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            alive = False
        assert not alive, f"Orphan ACP child PID {child_pid} survived mid-startup cancel"
    finally:
        for pid in spawned_pids:
            with suppress(OSError):
                os.killpg(os.getpgid(pid), signal.SIGKILL)
        await hanging_svc.shutdown_all_sessions()


async def test_system_prompt_rules_cwd_normalization_and_anti_recursion(
    tmp_path: Path,
) -> None:
    """Verify system_prompt rule layer, cwd normalization, and all-vector anti-recursion."""
    store, _bus, profiles, preset_svc, agent_svc, gemini, proj = _make_env(tmp_path)
    (gemini / "config" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "codegraph": {"command": "codegraph", "args": ["serve"]},
                    "agy-hub": {"command": "uv", "args": ["run", "agy-agent", "mcp"]},
                }
            }
        ),
        encoding="utf-8",
    )
    (proj / ".agents").mkdir(exist_ok=True)
    (proj / ".agents" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "ppwiki": {"command": "ppwiki", "args": []},
                    "sneaky_hub": {"command": "agy-mcp", "args": []},
                }
            }
        ),
        encoding="utf-8",
    )

    try:
        # 1. system_prompt precedence: explicit > preset > empty (pure native default agent)
        preset_rv = preset_svc.create_preset(
            CreatePresetRequest(name="Reviewer P", system_prompt="Preset reviewer rules.")
        )

        def rules_text(agent_id: str) -> str | None:
            rules = profiles.profile_dir(agent_id) / "GEMINI.md"
            return rules.read_text(encoding="utf-8") if rules.exists() else None

        ag_default = agent_svc.create_agent(CreateAgentRequest(name="Default", cwd=str(proj)))
        assert ag_default.system_prompt == ""
        assert rules_text(ag_default.agent_id) is None

        ag_from_preset = agent_svc.create_agent(
            CreateAgentRequest(name="From Preset", cwd=str(proj), preset_id=preset_rv.preset_id)
        )
        assert ag_from_preset.system_prompt == "Preset reviewer rules."
        assert rules_text(ag_from_preset.agent_id) == "Preset reviewer rules."

        ag_override = agent_svc.create_agent(
            CreateAgentRequest(
                name="Prompt Over Preset",
                cwd=str(proj),
                preset_id=preset_rv.preset_id,
                system_prompt="Own rules.",
            )
        )
        assert rules_text(ag_override.agent_id) == "Own rules."

        ag_cleared = agent_svc.create_agent(CreateAgentRequest(name="Cleared", cwd=str(proj)))
        updated = await agent_svc.update_agent(
            ag_cleared.agent_id, UpdateAgentRequest(system_prompt="Updated rules.")
        )
        assert updated.system_prompt == "Updated rules."
        assert rules_text(ag_cleared.agent_id) == "Updated rules."
        await agent_svc.update_agent(ag_cleared.agent_id, UpdateAgentRequest(system_prompt=""))
        assert rules_text(ag_cleared.agent_id) is None

        # Oversize prompts fail loudly on every create/update path without persisting anything
        oversize = "x" * (MAX_SYSTEM_PROMPT_BYTES + 1)
        with pytest.raises(AgyValidationError) as big_preset:
            preset_svc.create_preset(CreatePresetRequest(name="Too Big", system_prompt=oversize))
        assert big_preset.value.code == "SYSTEM_PROMPT_TOO_LARGE"
        with pytest.raises(AgyValidationError):
            preset_svc.update_preset(
                preset_rv.preset_id, UpdatePresetRequest(system_prompt=oversize)
            )
        assert preset_svc.get_preset(preset_rv.preset_id).system_prompt == "Preset reviewer rules."
        with pytest.raises(AgyValidationError):
            agent_svc.create_agent(
                CreateAgentRequest(name="Too Big", cwd=str(proj), system_prompt=oversize)
            )
        with pytest.raises(AgyValidationError):
            await agent_svc.update_agent(
                ag_cleared.agent_id, UpdateAgentRequest(system_prompt=oversize)
            )
        assert store.get_agent(ag_cleared.agent_id).system_prompt == ""

        # Removed tool-profile fields are rejected loudly instead of silently ignored
        with pytest.raises(ValidationError):
            CreateAgentRequest.model_validate({"cwd": str(proj), "tool_profile": "read_only"})
        with pytest.raises(ValidationError):
            UpdateAgentRequest.model_validate({"tools": ["read_file"]})

        # 2. list_agents normalizes trailing slash and symlink cwd
        link_proj = tmp_path / "proj_symlink"
        link_proj.symlink_to(proj)
        assert agent_svc.list_agents(cwd=f"{proj}/").total == 4
        assert agent_svc.list_agents(cwd=str(link_proj)).total == 4

        # 3. PresetService rejects ALL 3 self-hub vectors with RECURSIVE_MCP_FORBIDDEN (zero rows)
        bad_preset_reqs = [
            CreatePresetRequest(
                name="Bad Name Ref",
                catalog_refs=[McpCatalogRef(name="agy-hub", source=McpCatalogSource.GLOBAL)],
            ),
            CreatePresetRequest(
                name="Bad Renamed Cmd Ref",
                cwd=str(proj),
                catalog_refs=[
                    McpCatalogRef(name="sneaky_hub", source=McpCatalogSource.PROJECT_AGY)
                ],
            ),
            CreatePresetRequest(
                name="Bad Short Name",
                cwd=str(proj),
                mcp_server_names=["sneaky_hub"],
            ),
            CreatePresetRequest(
                name="Bad Disabled Custom",
                mcp_servers=[
                    McpServerInput(
                        name="innocent",
                        command="python",
                        args=["-m", "agy_hub.cli", "mcp"],
                        enabled=False,
                    )
                ],
            ),
        ]
        for bad_req in bad_preset_reqs:
            with pytest.raises(AgySdkError) as exc:
                preset_svc.create_preset(bad_req)
            assert exc.value.code == "RECURSIVE_MCP_FORBIDDEN"
        assert preset_svc.list_presets().total == 1

        # 4. AgentService rejects ALL 3 self-hub vectors on create & update (zero partial rows)
        bad_agent_reqs = [
            CreateAgentRequest(cwd=str(proj), mcp_server_names=["agy-hub"]),
            CreateAgentRequest(
                cwd=str(proj),
                catalog_refs=[
                    McpCatalogRef(name="sneaky_hub", source=McpCatalogSource.PROJECT_AGY)
                ],
            ),
            CreateAgentRequest(
                cwd=str(proj),
                mcp_servers=[McpServerInput(name="x", command="/usr/bin/agy-mcp", enabled=False)],
            ),
        ]
        for bad_ag in bad_agent_reqs:
            with pytest.raises(AgySdkError) as exc:
                agent_svc.create_agent(bad_ag)
            assert exc.value.code == "RECURSIVE_MCP_FORBIDDEN"
        assert agent_svc.list_agents(cwd=str(proj)).total == 4

        with pytest.raises(AgySdkError) as upd_exc:
            await agent_svc.update_agent(
                ag_default.agent_id,
                UpdateAgentRequest(mcp_server_names=["sneaky_hub"]),
            )
        assert upd_exc.value.code == "RECURSIVE_MCP_FORBIDDEN"
    finally:
        await agent_svc.shutdown_all_sessions()


async def test_every_acp_spawn_rebuilds_old_custom_agent_profile_layout(tmp_path: Path) -> None:
    """Profiles written for `--agent` launches are converted before any `agy acp` spawn."""
    store, _bus, profiles, _preset_svc, agent_svc, gemini, proj = _make_env(tmp_path)
    (gemini / "GEMINI.md").write_text("You are the supervisor.", encoding="utf-8")
    (gemini / "AGENTS.md").write_text("Global AGENTS rules.", encoding="utf-8")
    agent = agent_svc.create_agent(
        CreateAgentRequest(name="Legacy", cwd=str(proj), system_prompt="Legacy rules.")
    )
    prof = profiles.profile_dir(agent.agent_id)

    def plant_old_layout() -> None:
        (prof / "GEMINI.md").unlink()
        (prof / "GEMINI.md").symlink_to(gemini / "GEMINI.md")
        (prof / "AGENTS.md").symlink_to(gemini / "AGENTS.md")
        agents_dir = prof / "config" / "agents"
        agents_dir.mkdir(exist_ok=True)
        (agents_dir / f"{agent.agent_id}.md").write_text("---\nname: legacy\n---\n", "utf-8")

    def assert_new_layout() -> None:
        assert not (prof / "GEMINI.md").is_symlink()
        assert (prof / "GEMINI.md").read_text(encoding="utf-8") == "Legacy rules."
        assert not (prof / "AGENTS.md").exists() and not (prof / "AGENTS.md").is_symlink()
        custom_md = prof / "config" / "agents" / f"{agent.agent_id}.md"
        assert custom_md.is_file()
        custom_text = custom_md.read_text(encoding="utf-8")
        assert f"name: {agent.agent_id}\n" in custom_text
        assert "excludeDefaultComponents: true\n" in custom_text
        assert custom_text.endswith("---\nLegacy rules.\n")

    try:
        # Turn path (_ensure_acp_session)
        plant_old_layout()
        res = await agent_svc.send_message(
            agent.agent_id, SendMessageRequest(prompt="hello", wait=True)
        )
        assert res.status == TurnStatus.COMPLETED
        assert_new_layout()

        # Prewarm path used by MCP start/stop/reconnect (spawn_and_prewarm_acp)
        plant_old_layout()
        rec = store.get_agent_with_secrets(agent.agent_id)
        assert rec is not None
        client = await agent_svc.spawn_and_prewarm_acp(agent.agent_id, rec)
        try:
            assert "--agent" not in client.build_argv()
            assert_new_layout()
        finally:
            await client.close(force=True)

        # Compaction path (acquire_acp_for_compact with no live client)
        evicted = agent_svc.pop_live_client_locked(agent.agent_id)
        if evicted is not None:
            await evicted.close(force=True)
        plant_old_layout()
        handle = await agent_svc.acquire_acp_for_compact(agent.agent_id)
        try:
            assert handle.is_ephemeral
            assert_new_layout()
        finally:
            await handle.client.close(force=True)

        assert (gemini / "GEMINI.md").read_text(encoding="utf-8") == "You are the supervisor."
    finally:
        await agent_svc.shutdown_all_sessions()


async def test_global_system_prompt_mode_controls_acp_agent_flag(tmp_path: Path) -> None:
    """Global system_prompt_mode toggles `--agent <id>` on newly spawned ACP clients."""
    store, _bus, _profiles, _preset_svc, agent_svc, _gemini, proj = _make_env(tmp_path)
    agent = agent_svc.create_agent(
        CreateAgentRequest(name="ModeAgent", cwd=str(proj), system_prompt="Custom persona.")
    )
    empty_agent = agent_svc.create_agent(
        CreateAgentRequest(name="EmptyAgent", cwd=str(proj), system_prompt="")
    )
    rec = store.get_agent_with_secrets(agent.agent_id)
    empty_rec = store.get_agent_with_secrets(empty_agent.agent_id)
    assert rec is not None and empty_rec is not None

    try:
        # Global replace -> non-empty prompt spawns with `--agent <id>`, empty prompt omits it
        store.set_system_prompt_mode(SystemPromptMode.REPLACE)
        client_rep = await agent_svc.spawn_and_prewarm_acp(agent.agent_id, rec)
        try:
            argv_rep = client_rep.build_argv()
            assert argv_rep[-2:] == ["--agent", agent.agent_id]
        finally:
            await client_rep.close(force=True)

        client_empty = await agent_svc.spawn_and_prewarm_acp(empty_agent.agent_id, empty_rec)
        try:
            assert "--agent" not in client_empty.build_argv()
        finally:
            await client_empty.close(force=True)

        # Switch back to append -> next spawn omits `--agent`
        store.set_system_prompt_mode(SystemPromptMode.APPEND)
        client_app = await agent_svc.spawn_and_prewarm_acp(agent.agent_id, rec)
        try:
            assert "--agent" not in client_app.build_argv()
        finally:
            await client_app.close(force=True)
    finally:
        await agent_svc.shutdown_all_sessions()
