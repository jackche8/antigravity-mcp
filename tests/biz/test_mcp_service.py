"""Real-subprocess business tests for McpService: 3-source toggle, prewarm, guards & batch."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from agy_hub.biz import AgentService, CompactService, McpService, SessionService
from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    AgentMcpReconnectRequest,
    AgentStatus,
    CloneAgentRequest,
    CompactSessionRequest,
    CreateAgentRequest,
    HubError,
    McpActionKind,
    McpBatchReconnectRequest,
    McpCatalogRef,
    McpCatalogSource,
    McpConnectionState,
    McpMountSourceKind,
    McpReconnectOutcome,
    McpServerInput,
    McpToggleRequest,
    McpTransport,
    Origin,
    SendMessageRequest,
    TurnStatus,
)
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_sdk.profile_store import ProfileStore

FAKE_ACP_SCRIPT = Path(__file__).resolve().parents[1] / "helpers" / "fake_acp.py"


def _make_mcp_env(tmp_path: Path) -> dict[str, Any]:
    gemini = tmp_path / "gemini"
    (gemini / "config").mkdir(parents=True)
    (gemini / "config" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "codegraph": {
                        "command": "codegraph-bin",
                        "args": ["--v1"],
                        "env": {"SECRET_KEY": "never-leak"},
                    },
                    "agy-hub": {"command": "agy-mcp", "args": []},
                }
            }
        ),
        encoding="utf-8",
    )

    proj_a = tmp_path / "proj_a"
    (proj_a / ".git").mkdir(parents=True)
    (proj_a / ".agents").mkdir()
    (proj_a / ".agents" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "ppwiki": {"command": "ppwiki-bin", "args": ["--ver=1"]},
                }
            }
        ),
        encoding="utf-8",
    )

    proj_b = tmp_path / "proj_b"
    (proj_b / ".git").mkdir(parents=True)
    (proj_b / ".agents").mkdir()
    (proj_b / ".agents" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "ppwiki": {"command": "ppwiki-bin", "args": ["--proj=b"]},
                }
            }
        ),
        encoding="utf-8",
    )

    db_path = tmp_path / "hub.db"
    store = SQLiteStore(db_path)
    bus = EventBus(store)
    profiles = ProfileStore(tmp_path / "profiles", gemini)
    agent_svc = AgentService(
        store=store,
        profile_store=profiles,
        event_bus=bus,
        global_gemini_dir=gemini,
        agy_bin="agy",
        control_rpc_timeout_sec=5.0,
        cancel_grace_timeout_sec=1.5,
        terminate_grace_sec=0.3,
        acp_command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
    )
    compact_svc = CompactService(store=store, event_bus=bus, agent_service=agent_svc)
    session_svc = SessionService(store=store, event_bus=bus, agent_service=agent_svc)
    mcp_svc = McpService(
        store=store,
        event_bus=bus,
        agent_service=agent_svc,
        global_gemini_dir=gemini,
    )
    agent_svc.add_on_pool_changed(mcp_svc.on_pool_changed)
    agent_svc.add_on_agent_cleanup(mcp_svc.on_agent_cleanup)
    return {
        "db_path": db_path,
        "store": store,
        "bus": bus,
        "profiles": profiles,
        "agent_svc": agent_svc,
        "compact_svc": compact_svc,
        "session_svc": session_svc,
        "mcp_svc": mcp_svc,
        "gemini": gemini,
        "proj_a": proj_a,
        "proj_b": proj_b,
    }


def _extract_loaded_mcps(reply_text: str) -> tuple[int, dict[str, Any]]:
    marker = "[MCPS pid="
    assert marker in reply_text, f"Missing [MCPS ...] marker in: {reply_text}"
    tail = reply_text.split(marker, 1)[1]
    pid_part, rest = tail.split(" loaded=", 1)
    json_part = rest.rsplit("]", 1)[0]
    return int(pid_part), json.loads(json_part)


async def _wait_for_hold_active(
    bus: EventBus, agent_svc: AgentService, agent_id: str, prompt: str = "[HOLD] stay running"
) -> str:
    sub = bus.subscribe(agent_id=agent_id)
    try:
        res = await agent_svc.send_message(
            agent_id, SendMessageRequest(prompt=prompt, wait=False)
        )
        while True:
            ev = await asyncio.wait_for(sub.__anext__(), timeout=5.0)
            if ev.type == "turn.tool_call" and ev.turn_id == res.turn_id:
                return res.turn_id
    finally:
        await sub.aclose()


async def test_three_source_toggle_disk_reload_prewarm_and_clone_inheritance(
    tmp_path: Path,
) -> None:
    """All 3 sources toggle + persist, prewarm new PID keeping conv_id, reload disk & clone."""
    env = _make_mcp_env(tmp_path)
    agent_svc: AgentService = env["agent_svc"]
    mcp_svc: McpService = env["mcp_svc"]
    store: SQLiteStore = env["store"]
    proj_a: Path = env["proj_a"]

    try:
        # Create agent mounting all 3 sources:
        # - inherited: codegraph (global) + agy-hub (blocked!)
        # - catalog: ppwiki (project_agy)
        # - custom: my_custom (stdio)
        created = agent_svc.create_agent(
            CreateAgentRequest(
                name="ThreeSourceAgent",
                cwd=str(proj_a),
                inherit_mcp=True,
                catalog_refs=[McpCatalogRef(name="ppwiki", source=McpCatalogSource.PROJECT_AGY)],
                mcp_servers=[
                    McpServerInput(
                        name="my_custom",
                        transport=McpTransport.STDIO,
                        command="custom-bin",
                        args=["--c1"],
                        env={"TOK": "secret-custom"},
                    )
                ],
            )
        )
        aid = created.agent_id

        # 1. Prewarm BEFORE first turn (conversation_id is None) -> first send reuses exact PID!
        pre_rec = await mcp_svc.reconnect_agent_mcp(aid, AgentMcpReconnectRequest(name=None))
        assert pre_rec.acp_pid is not None
        prewarm_pid = pre_rec.acp_pid
        assert pre_rec.conversation_id is None

        first_turn = await agent_svc.send_message(
            aid, SendMessageRequest(prompt="[LIST_MCPS] first", wait=True)
        )
        assert first_turn.status == TurnStatus.COMPLETED
        pid1, loaded1 = _extract_loaded_mcps(first_turn.turn.assistant_markdown)
        assert pid1 == prewarm_pid
        assert set(loaded1.keys()) == {"codegraph", "ppwiki", "my_custom"}
        assert loaded1["ppwiki"]["args"] == ["--ver=1"]

        conv_id = store.get_agent(aid).conversation_id  # type: ignore[union-attr]
        assert conv_id is not None

        # Verify initial GET view exposes all 3 sources + blocked self-hub with can_toggle=False
        view0 = mcp_svc.get_agent_mcps(aid)
        by_name0 = {m.name: m for m in view0.mcps}
        assert by_name0["codegraph"].source_kind == McpMountSourceKind.INHERITED
        assert by_name0["ppwiki"].source_kind == McpMountSourceKind.CATALOG
        assert by_name0["my_custom"].source_kind == McpMountSourceKind.CUSTOM
        assert by_name0["agy-hub"].blocked_reason == "RECURSIVE_MCP_FORBIDDEN"
        assert by_name0["agy-hub"].can_toggle is False
        assert "never-leak" not in view0.model_dump_json()
        assert "secret-custom" not in view0.model_dump_json()

        # 2. Stop each of the 3 sources one by one -> config preserved, new PID prewarmed,
        #    conversation_id preserved!
        stop_inh = await mcp_svc.stop_agent_mcp(aid, McpToggleRequest(name="codegraph"))
        assert stop_inh.action == McpActionKind.STOP
        assert stop_inh.acp_pid is not None and stop_inh.acp_pid != pid1
        assert stop_inh.conversation_id == conv_id
        assert {m.name: m.connection_state for m in stop_inh.agent_mcps.mcps}["codegraph"] == (
            McpConnectionState.STOPPED
        )

        stop_cat = await mcp_svc.stop_agent_mcp(aid, McpToggleRequest(name="ppwiki"))
        assert stop_cat.acp_pid is not None and stop_cat.acp_pid != stop_inh.acp_pid
        assert stop_cat.conversation_id == conv_id

        stop_cus = await mcp_svc.stop_agent_mcp(aid, McpToggleRequest(name="my_custom"))
        assert stop_cus.acp_pid is not None and stop_cus.acp_pid != stop_cat.acp_pid
        assert stop_cus.conversation_id == conv_id

        # All 3 stopped -> profile has inheritMcp: false and {}, zero enabled MCPs loaded
        turn_stopped = await agent_svc.send_message(
            aid, SendMessageRequest(prompt="[LIST_MCPS] all stopped", wait=True)
        )
        pid_stopped, loaded_stopped = _extract_loaded_mcps(turn_stopped.turn.assistant_markdown)
        assert pid_stopped == stop_cus.acp_pid
        assert loaded_stopped == {}
        assert "turn=2" in turn_stopped.turn.assistant_markdown  # conversation_id history intact!

        # Clone inherits disabled_inherited_mcps + stopped catalog/custom refs!
        cloned = agent_svc.clone_agent(aid, CloneAgentRequest(name="ClonedStopped"))
        assert cloned.disabled_inherited_mcps == ["codegraph"]
        assert cloned.catalog_refs[0].enabled is False
        assert cloned.mcp_servers[0].enabled is False

        # Reopen fresh SQLiteStore -> all 3 stopped states survive restart
        reopened_store = SQLiteStore(env["db_path"])
        reloaded_agent = reopened_store.get_agent(aid)
        assert reloaded_agent is not None
        assert reloaded_agent.disabled_inherited_mcps == ["codegraph"]
        assert reloaded_agent.catalog_refs[0].enabled is False
        assert reloaded_agent.mcp_servers[0].enabled is False

        # 3. Edit disk .agents/mcp_config.json (--ver=2) and start ppwiki -> loads --ver=2!
        (proj_a / ".agents" / "mcp_config.json").write_text(
            json.dumps(
                {"mcpServers": {"ppwiki": {"command": "ppwiki-bin", "args": ["--ver=2"]}}}
            ),
            encoding="utf-8",
        )
        start_cat = await mcp_svc.start_agent_mcp(aid, McpToggleRequest(name="ppwiki"))
        assert start_cat.acp_pid is not None and start_cat.acp_pid != pid_stopped
        assert start_cat.conversation_id == conv_id

        turn_v2 = await agent_svc.send_message(
            aid, SendMessageRequest(prompt="[LIST_MCPS] after start", wait=True)
        )
        pid_v2, loaded_v2 = _extract_loaded_mcps(turn_v2.turn.assistant_markdown)
        assert pid_v2 == start_cat.acp_pid
        assert set(loaded_v2.keys()) == {"ppwiki"}
        assert loaded_v2["ppwiki"]["args"] == ["--ver=2"]
        assert "turn=3" in turn_v2.turn.assistant_markdown

        # Edit disk again (--ver=3) & reconnect ppwiki -> hot-reloads --ver=3 with new PID!
        (proj_a / ".agents" / "mcp_config.json").write_text(
            json.dumps(
                {"mcpServers": {"ppwiki": {"command": "ppwiki-bin", "args": ["--ver=3"]}}}
            ),
            encoding="utf-8",
        )
        rec_cat = await mcp_svc.reconnect_agent_mcp(aid, AgentMcpReconnectRequest(name="ppwiki"))
        assert rec_cat.acp_pid is not None and rec_cat.acp_pid != pid_v2
        turn_v3 = await agent_svc.send_message(
            aid, SendMessageRequest(prompt="[LIST_MCPS] after reconnect", wait=True)
        )
        pid_v3, loaded_v3 = _extract_loaded_mcps(turn_v3.turn.assistant_markdown)
        assert pid_v3 == rec_cat.acp_pid
        assert loaded_v3["ppwiki"]["args"] == ["--ver=3"]
        assert "turn=4" in turn_v3.turn.assistant_markdown
    finally:
        await mcp_svc.shutdown()
        await agent_svc.shutdown_all_sessions()


async def test_prewarm_failure_502_stop_retry_recovery_and_error_guards(tmp_path: Path) -> None:
    """__FAIL_MCP__ fails 502 keeping conv_id; stop failure retries cleanly without deadlock."""
    env = _make_mcp_env(tmp_path)
    agent_svc: AgentService = env["agent_svc"]
    mcp_svc: McpService = env["mcp_svc"]
    store: SQLiteStore = env["store"]
    proj_a: Path = env["proj_a"]

    try:
        created = agent_svc.create_agent(
            CreateAgentRequest(
                name="FailGuardAgent",
                cwd=str(proj_a),
                inherit_mcp=False,
                catalog_refs=[McpCatalogRef(name="ppwiki", source=McpCatalogSource.PROJECT_AGY)],
                mcp_servers=[
                    McpServerInput(
                        name="flaky",
                        transport=McpTransport.STDIO,
                        command="__FAIL_MCP__",
                        enabled=False,
                    )
                ],
            )
        )
        aid = created.agent_id
        r1 = await agent_svc.send_message(aid, SendMessageRequest(prompt="seed history", wait=True))
        assert r1.status == TurnStatus.COMPLETED
        conv_id = store.get_agent(aid).conversation_id  # type: ignore[union-attr]
        assert conv_id is not None

        # Error matrix guards
        with pytest.raises(HubError) as not_mounted:
            await mcp_svc.start_agent_mcp(aid, McpToggleRequest(name="does_not_exist"))
        assert not_mounted.value.code == "MCP_NOT_MOUNTED"
        assert not_mounted.value.status_code == 404

        with pytest.raises(HubError) as stopped_rec:
            await mcp_svc.reconnect_agent_mcp(aid, AgentMcpReconnectRequest(name="flaky"))
        assert stopped_rec.value.code == "MCP_STOPPED"
        assert stopped_rec.value.status_code == 409

        with pytest.raises(HubError) as self_err:
            await mcp_svc.start_agent_mcp(aid, McpToggleRequest(name="agy-hub"))
        assert self_err.value.code == "RECURSIVE_MCP_FORBIDDEN"
        assert self_err.value.status_code == 400

        # Starting __FAIL_MCP__ persists enabled=True (durable agent.updated) then fails 502!
        with pytest.raises(HubError) as fail_start:
            await mcp_svc.start_agent_mcp(aid, McpToggleRequest(name="flaky"))
        assert fail_start.value.code == "MCP_RECONNECT_FAILED"
        assert fail_start.value.status_code == 502

        # conversation_id preserved; flaky shows connection_state="error" + last_error
        view_err = mcp_svc.get_agent_mcps(aid)
        assert view_err.conversation_id == conv_id
        assert view_err.acp_pid is None
        flaky_item = next(m for m in view_err.mcps if m.name == "flaky")
        assert flaky_item.enabled is True
        assert flaky_item.connection_state == McpConnectionState.ERROR
        assert flaky_item.last_error is not None
        assert flaky_item.last_error.code == "MCP_RECONNECT_FAILED"

        # Stopping flaky recovers & clears error state
        recovered = await mcp_svc.stop_agent_mcp(aid, McpToggleRequest(name="flaky"))
        assert recovered.acp_pid is not None
        assert recovered.conversation_id == conv_id
        flaky_ok = next(m for m in recovered.agent_mcps.mcps if m.name == "flaky")
        assert flaky_ok.connection_state == McpConnectionState.STOPPED
        assert flaky_ok.last_error is None

        # Simulate stop prewarm failure when stopping last enabled MCP (0 enabled) ->
        # verify NOT deadlocked and whole-Agent reconnect(name=None) recovers!
        orig_spawn = agent_svc.spawn_and_prewarm_acp
        fail_once = {"flag": True}

        async def _flaky_spawn(target_aid: str, rec: Any) -> Any:
            if target_aid == aid and fail_once["flag"]:
                fail_once["flag"] = False
                raise RuntimeError("simulated transient spawn boom")
            return await orig_spawn(target_aid, rec)

        agent_svc.spawn_and_prewarm_acp = _flaky_spawn  # type: ignore[method-assign]
        try:
            with pytest.raises(HubError) as stop_fail:
                await mcp_svc.stop_agent_mcp(aid, McpToggleRequest(name="ppwiki"))
            assert stop_fail.value.code == "MCP_RECONNECT_FAILED"
            assert stop_fail.value.status_code == 502
        finally:
            agent_svc.spawn_and_prewarm_acp = orig_spawn  # type: ignore[method-assign]

        after_stop_fail = mcp_svc.get_agent_mcps(aid)
        assert after_stop_fail.last_error is not None
        pp_err = next(m for m in after_stop_fail.mcps if m.name == "ppwiki")
        assert pp_err.enabled is False
        assert pp_err.connection_state == McpConnectionState.ERROR

        # Retrying whole-Agent reconnect(name=None) with 0 enabled MCPs succeeds & clears errors!
        healed = await mcp_svc.reconnect_agent_mcp(aid, AgentMcpReconnectRequest(name=None))
        assert healed.acp_pid is not None
        assert healed.agent_mcps.last_error is None
        pp_healed = next(m for m in healed.agent_mcps.mcps if m.name == "ppwiki")
        assert pp_healed.connection_state == McpConnectionState.STOPPED
        assert pp_healed.last_error is None

        # Closed Agent: GET /mcps returns 200; mutating actions return 409 AGENT_CLOSED
        await agent_svc.close_agent(aid)
        closed_view = mcp_svc.get_agent_mcps(aid)
        assert closed_view.agent_status == AgentStatus.CLOSED
        with pytest.raises(HubError) as closed_err:
            await mcp_svc.start_agent_mcp(aid, McpToggleRequest(name="ppwiki"))
        assert closed_err.value.code == "AGENT_CLOSED"
        assert closed_err.value.status_code == 409
    finally:
        await mcp_svc.shutdown()
        await agent_svc.shutdown_all_sessions()


async def test_running_protection_preflight_before_cancel_and_conditional_resume(
    tmp_path: Path,
) -> None:
    """Running protection, read-only preflight before cancel, conditional resume & compact."""
    env = _make_mcp_env(tmp_path)
    agent_svc: AgentService = env["agent_svc"]
    compact_svc: CompactService = env["compact_svc"]
    mcp_svc: McpService = env["mcp_svc"]
    bus: EventBus = env["bus"]
    store: SQLiteStore = env["store"]
    proj_a: Path = env["proj_a"]

    try:
        created = agent_svc.create_agent(
            CreateAgentRequest(
                name="RunningAgent",
                cwd=str(proj_a),
                inherit_mcp=False,
                catalog_refs=[McpCatalogRef(name="ppwiki", source=McpCatalogSource.PROJECT_AGY)],
                mcp_servers=[
                    McpServerInput(
                        name="off_srv",
                        transport=McpTransport.STDIO,
                        command="off-bin",
                        enabled=False,
                    )
                ],
            )
        )
        aid = created.agent_id
        hold_tid = await _wait_for_hold_active(bus, agent_svc, aid)
        old_client = agent_svc.get_live_client_locked(aid)
        assert old_client is not None and old_client.pid is not None
        old_pid = old_client.pid

        # 1. Default interrupt=False rejects 409 AGENT_BUSY and does NOT disturb running turn
        with pytest.raises(HubError) as busy_err:
            await mcp_svc.reconnect_agent_mcp(
                aid, AgentMcpReconnectRequest(name="ppwiki", interrupt=False)
            )
        assert busy_err.value.code == "AGENT_BUSY"
        assert busy_err.value.status_code == 409

        # 2. [B1] interrupt=True with invalid target / stopped MCP MUST fail preflight BEFORE
        #    cancelling the running turn!
        with pytest.raises(HubError) as bad_target:
            await mcp_svc.reconnect_agent_mcp(
                aid, AgentMcpReconnectRequest(name="missing_mcp", interrupt=True)
            )
        assert bad_target.value.code == "MCP_NOT_MOUNTED"
        with pytest.raises(HubError) as bad_stopped:
            await mcp_svc.reconnect_agent_mcp(
                aid, AgentMcpReconnectRequest(name="off_srv", interrupt=True)
            )
        assert bad_stopped.value.code == "MCP_STOPPED"
        # Turn MUST still be RUNNING!
        assert store.get_turn(aid, hold_tid).status == TurnStatus.RUNNING  # type: ignore[union-attr]

        # 3. Valid interrupt=True cancels turn, prewarms new PID, preserves conv_id & auto-resumes
        res_int = await mcp_svc.reconnect_agent_mcp(
            aid, AgentMcpReconnectRequest(name="ppwiki", interrupt=True, source=Origin.HUMAN)
        )
        assert res_int.interrupted_turn_id == hold_tid
        assert res_int.resumed_turn_id is not None
        assert res_int.acp_pid is not None and res_int.acp_pid != old_pid
        assert store.get_turn(aid, hold_tid).status == TurnStatus.CANCELLED  # type: ignore[union-attr]

        resumed_wait = await agent_svc.wait_for_turn(
            aid, turn_id=res_int.resumed_turn_id, timeout_sec=5.0
        )
        assert resumed_wait.status == TurnStatus.COMPLETED
        # Auto-resumed turn ran on the EXACT prewarmed PID!
        live_after = agent_svc.get_live_client_locked(aid)
        assert live_after is not None and live_after.pid == res_int.acp_pid

        # 4. [B1] If turn finished COMPLETED right before cancel settled -> NO spurious resume turn!
        hold_tid2 = await _wait_for_hold_active(bus, agent_svc, aid)
        orig_settle = agent_svc.cancel_and_settle_unlocked

        async def _complete_instead_of_cancel(target_aid: str, target: Any) -> None:
            await orig_settle(target_aid, target)
            # Simulate natural completion race right before cancel took effect
            t = store.get_turn(target_aid, hold_tid2)
            assert t is not None
            t.status = TurnStatus.COMPLETED
            store.update_turn(t)

        agent_svc.cancel_and_settle_unlocked = _complete_instead_of_cancel  # type: ignore[method-assign]
        try:
            res_completed_race = await mcp_svc.reconnect_agent_mcp(
                aid, AgentMcpReconnectRequest(name="ppwiki", interrupt=True)
            )
        finally:
            agent_svc.cancel_and_settle_unlocked = orig_settle  # type: ignore[method-assign]
        assert res_completed_race.interrupted_turn_id is None
        assert res_completed_race.resumed_turn_id is None

        # 5. Compacting Agent + interrupt=True -> cancels compact, reconnects, NO resume turn!
        compact_started = asyncio.Event()
        orig_acquire = agent_svc.acquire_acp_for_compact

        async def _slow_compact_acquire(target_aid: str) -> Any:
            compact_started.set()
            await asyncio.Event().wait()
            return await orig_acquire(target_aid)

        agent_svc.acquire_acp_for_compact = _slow_compact_acquire  # type: ignore[method-assign]
        try:
            cmp_res = await compact_svc.compact_session(
                aid, CompactSessionRequest(focus="hold compact", wait=False)
            )
            assert cmp_res.compact_id
            await asyncio.wait_for(compact_started.wait(), timeout=5.0)
            res_cmp = await mcp_svc.reconnect_agent_mcp(
                aid, AgentMcpReconnectRequest(name="ppwiki", interrupt=True)
            )
            assert res_cmp.interrupted_turn_id is None
            assert res_cmp.resumed_turn_id is None
            assert res_cmp.acp_pid is not None
        finally:
            agent_svc.acquire_acp_for_compact = orig_acquire  # type: ignore[method-assign]
    finally:
        await mcp_svc.shutdown()
        await agent_svc.shutdown_all_sessions()


async def test_concurrency_busy_guard_and_inflight_prewarm_zero_orphan_cancel(
    tmp_path: Path,
) -> None:
    """In-flight prewarm enforces 409 AGENT_BUSY & close/delete/shutdown reap child PID cleanly."""
    env = _make_mcp_env(tmp_path)
    agent_svc: AgentService = env["agent_svc"]
    mcp_svc: McpService = env["mcp_svc"]
    proj_a: Path = env["proj_a"]

    held_pids: list[int] = []
    prewarm_entered = asyncio.Event()
    release_gate = asyncio.Event()

    async def _on_tcp_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = await reader.readline()
        if line:
            held_pids.append(int(line.decode("utf-8").strip()))
            prewarm_entered.set()
        try:
            await release_gate.wait()
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(_on_tcp_conn, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])

    try:
        # Helper to create agent with TCP-gated __HOLD_MCP__
        def _mk_hold_agent(label: str) -> str:
            return agent_svc.create_agent(
                CreateAgentRequest(
                    name=label,
                    cwd=str(proj_a),
                    inherit_mcp=False,
                    mcp_servers=[
                        McpServerInput(
                            name="hold_srv",
                            transport=McpTransport.STDIO,
                            command="__HOLD_MCP__",
                            args=[str(port)],
                            enabled=True,
                        )
                    ],
                )
            ).agent_id

        # Case 1: Concurrent reconnect + send(interrupt=True) + batch_reconnect -> 409 AGENT_BUSY,
        #         then close_agent cancels in-flight prewarm & reaps child PID (zero orphan!)
        aid_close = _mk_hold_agent("HoldClose")
        t_rec = asyncio.create_task(
            mcp_svc.reconnect_agent_mcp(aid_close, AgentMcpReconnectRequest(name="hold_srv"))
        )
        await asyncio.wait_for(prewarm_entered.wait(), timeout=5.0)
        assert len(held_pids) == 1
        pid_close = held_pids[0]

        # Concurrent single reconnect -> 409 AGENT_BUSY
        with pytest.raises(HubError) as dup_rec:
            await mcp_svc.reconnect_agent_mcp(
                aid_close, AgentMcpReconnectRequest(name="hold_srv", interrupt=True)
            )
        assert dup_rec.value.code == "AGENT_BUSY"
        assert dup_rec.value.status_code == 409

        # Concurrent send_message(interrupt=True) -> 409 AGENT_BUSY (never interrupts prewarm!)
        with pytest.raises(HubError) as busy_send:
            await agent_svc.send_message(
                aid_close, SendMessageRequest(prompt="blocked", interrupt=True, wait=False)
            )
        assert busy_send.value.code == "AGENT_BUSY"
        assert busy_send.value.status_code == 409

        # Concurrent batch_reconnect records failed(AGENT_BUSY) WITHOUT clearing _reconnecting!
        batch_busy = await mcp_svc.batch_reconnect(
            McpBatchReconnectRequest(name="hold_srv", interrupt=False)
        )
        assert len(batch_busy.failed) == 1
        assert batch_busy.failed[0].agent_id == aid_close
        assert batch_busy.failed[0].code == "AGENT_BUSY"
        view_still_rec = mcp_svc.get_agent_mcps(aid_close)
        assert view_still_rec.mcps[0].connection_state == McpConnectionState.RECONNECTING

        # close_agent cancels in-flight prewarm, reaps PID, cleans profile & purges memory!
        await agent_svc.close_agent(aid_close)
        with pytest.raises((asyncio.CancelledError, HubError)):
            await asyncio.wait_for(t_rec, timeout=5.0)
        with pytest.raises(ProcessLookupError):
            os.kill(pid_close, 0)
        assert not env["profiles"].profile_dir(aid_close).exists()
        assert aid_close not in mcp_svc._reconnecting
        assert aid_close not in mcp_svc._connected_at

        # Case 2: delete_agent cancels in-flight prewarm & reaps child PID (zero orphan!)
        held_pids.clear()
        prewarm_entered.clear()
        aid_del = _mk_hold_agent("HoldDelete")
        t_del_rec = asyncio.create_task(
            mcp_svc.reconnect_agent_mcp(aid_del, AgentMcpReconnectRequest(name="hold_srv"))
        )
        await asyncio.wait_for(prewarm_entered.wait(), timeout=5.0)
        pid_del = held_pids[0]

        await agent_svc.delete_agent(aid_del)
        with pytest.raises((asyncio.CancelledError, HubError)):
            await asyncio.wait_for(t_del_rec, timeout=5.0)
        with pytest.raises(ProcessLookupError):
            os.kill(pid_del, 0)
        assert not env["profiles"].profile_dir(aid_del).exists()
        assert aid_del not in agent_svc._agent_locks

        # Case 3: shutdown_all_sessions cancels in-flight prewarm & reaps child PID!
        held_pids.clear()
        prewarm_entered.clear()
        aid_shut = _mk_hold_agent("HoldShutdown")
        t_shut_rec = asyncio.create_task(
            mcp_svc.reconnect_agent_mcp(aid_shut, AgentMcpReconnectRequest(name="hold_srv"))
        )
        await asyncio.wait_for(prewarm_entered.wait(), timeout=5.0)
        pid_shut = held_pids[0]

        await mcp_svc.shutdown()
        await agent_svc.shutdown_all_sessions()
        with pytest.raises((asyncio.CancelledError, HubError)):
            await asyncio.wait_for(t_shut_rec, timeout=5.0)
        with pytest.raises(ProcessLookupError):
            os.kill(pid_shut, 0)
    finally:
        release_gate.set()
        server.close()
        await server.wait_closed()
        await mcp_svc.shutdown()
        await agent_svc.shutdown_all_sessions()


async def test_batch_reconnect_cross_project_isolation_and_deleted_cwd_degradation(
    tmp_path: Path,
) -> None:
    """Batch reconnect, only_running, cross-project last_batch_result isolation & bad cwd."""
    env = _make_mcp_env(tmp_path)
    agent_svc: AgentService = env["agent_svc"]
    mcp_svc: McpService = env["mcp_svc"]
    bus: EventBus = env["bus"]
    proj_a: Path = env["proj_a"]
    proj_b: Path = env["proj_b"]

    temp_proj = tmp_path / "vanishing_proj"
    (temp_proj / ".git").mkdir(parents=True)
    (temp_proj / ".agents").mkdir()
    (temp_proj / ".agents" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"ppwiki": {"command": "ppwiki-bin", "args": []}}}),
        encoding="utf-8",
    )

    try:
        a_idle = agent_svc.create_agent(
            CreateAgentRequest(
                name="A-Idle",
                cwd=str(proj_a),
                catalog_refs=[McpCatalogRef(name="ppwiki", source=McpCatalogSource.PROJECT_AGY)],
            )
        )
        a_run = agent_svc.create_agent(
            CreateAgentRequest(
                name="A-Run",
                cwd=str(proj_a),
                catalog_refs=[McpCatalogRef(name="ppwiki", source=McpCatalogSource.PROJECT_AGY)],
            )
        )
        a_closed = agent_svc.create_agent(
            CreateAgentRequest(
                name="A-Closed",
                cwd=str(proj_a),
                catalog_refs=[McpCatalogRef(name="ppwiki", source=McpCatalogSource.PROJECT_AGY)],
            )
        )
        a_bad_cwd = agent_svc.create_agent(
            CreateAgentRequest(
                name="A-DeletedCwd",
                cwd=str(temp_proj),
                catalog_refs=[McpCatalogRef(name="ppwiki", source=McpCatalogSource.PROJECT_AGY)],
            )
        )
        b_idle = agent_svc.create_agent(
            CreateAgentRequest(
                name="B-Idle",
                cwd=str(proj_b),
                catalog_refs=[McpCatalogRef(name="ppwiki", source=McpCatalogSource.PROJECT_AGY)],
            )
        )

        await agent_svc.close_agent(a_closed.agent_id)
        await _wait_for_hold_active(bus, agent_svc, a_run.agent_id)
        # Delete temp_proj on disk to verify read-only degradation & batch failed entry!
        shutil.rmtree(temp_proj)

        # Read-only GET /mcps & GET /mcps/runtime MUST NOT 400 on deleted cwd; degrade to error
        bad_view = mcp_svc.get_agent_mcps(a_bad_cwd.agent_id)
        assert bad_view.last_error is not None and bad_view.last_error.code == "INVALID_CWD"
        assert bad_view.mcps[0].connection_state == McpConnectionState.ERROR

        rt_before = mcp_svc.get_mcps_runtime(name="ppwiki")
        assert rt_before.total == 1
        grp = rt_before.items[0]
        assert grp.total_agents == 5
        assert grp.running_count == 1
        assert grp.closed_count == 1
        assert grp.idle_count == 3
        assert grp.stopped_count == 0
        assert grp.error_count == 1

        # 1. Global batch reconnect (interrupt=False): reconnects idle, skips running & closed,
        #    records deleted-cwd into failed without aborting the batch!
        batch_safe = await mcp_svc.batch_reconnect(
            McpBatchReconnectRequest(name="ppwiki", interrupt=False, only_running=False)
        )
        assert set(batch_safe.reconnected_ids) == {a_idle.agent_id, b_idle.agent_id}
        assert batch_safe.skipped_running_ids == [a_run.agent_id]
        assert batch_safe.skipped_closed_ids == [a_closed.agent_id]
        assert [f.agent_id for f in batch_safe.failed] == [a_bad_cwd.agent_id]
        assert batch_safe.failed[0].code == "INVALID_CWD"

        # 2. [B4] Cross-project last_batch_result isolation: querying Proj B MUST NOT leak Proj A!
        rt_proj_b = mcp_svc.get_mcps_runtime(project_id=b_idle.project_id, name="ppwiki")
        assert rt_proj_b.total == 1
        lb_b = rt_proj_b.items[0].last_batch_result
        assert lb_b is not None
        assert lb_b.reconnected_ids == [b_idle.agent_id]
        assert lb_b.skipped_running_ids == []
        assert lb_b.skipped_closed_ids == []
        assert lb_b.failed == []

        # 3. only_running=True + interrupt=True ONLY touches running Agent (keeps idle PID intact!)
        idle_pid_before = agent_svc.get_live_client_locked(a_idle.agent_id).pid  # type: ignore[union-attr]
        batch_run = await mcp_svc.batch_reconnect(
            McpBatchReconnectRequest(
                name="ppwiki",
                interrupt=True,
                only_running=True,
                project_id=a_idle.project_id,
            )
        )
        assert batch_run.resumed_ids == [a_run.agent_id]
        assert batch_run.reconnected_ids == []
        assert agent_svc.get_live_client_locked(a_idle.agent_id).pid == idle_pid_before  # type: ignore[union-attr]

        res_item = next(r for r in batch_run.results if r.agent_id == a_run.agent_id)
        assert res_item.outcome == McpReconnectOutcome.RESUMED
        assert res_item.resumed_turn_id is not None
        wait_resumed = await agent_svc.wait_for_turn(
            a_run.agent_id, turn_id=res_item.resumed_turn_id, timeout_sec=5.0
        )
        assert wait_resumed.status == TurnStatus.COMPLETED

        # Querying Proj B now sees last_batch_result=None (latest batch was Proj A only!)
        rt_proj_b_after = mcp_svc.get_mcps_runtime(project_id=b_idle.project_id, name="ppwiki")
        assert rt_proj_b_after.items[0].last_batch_result is None
    finally:
        await mcp_svc.shutdown()
        await agent_svc.shutdown_all_sessions()
