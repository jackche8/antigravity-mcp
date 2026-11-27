"""Business-layer tests for live context usage drops & RuntimeService version switching."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from agy_hub.biz import AgentService, CompactService, RuntimeService, SessionService
from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    CompactSessionRequest,
    CreateAgentRequest,
    CreateSessionRequest,
    HubError,
    HubEvent,
    Origin,
    ProcessSwitchOutcome,
    RuntimeCheckTrigger,
    RuntimeProcessStatus,
    RuntimeUpdateStatus,
    SendMessageRequest,
    TurnStatus,
)
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_sdk.catalog import ModelCatalog
from agy_sdk.profile_store import ProfileStore
from agy_sdk.runtime import AgyRuntimeClient

FAKE_ACP_SCRIPT = Path(__file__).resolve().parents[1] / "helpers" / "fake_acp.py"


def _make_runtime_env(
    tmp_path: Path,
    *,
    initial_version: str = "1.5.16",
    auto_update_on_startup: bool = False,
    update_runner: Any | None = None,
) -> dict[str, Any]:
    gemini = tmp_path / "gemini"
    (gemini / "config").mkdir(parents=True)
    (gemini / "config" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {}}), encoding="utf-8"
    )
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".git").mkdir()

    ver_file = tmp_path / "agy_version.txt"
    ver_file.write_text(initial_version, encoding="utf-8")

    model_calls = [0]

    def _catalog_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        if "models" in cmd:
            model_calls[0] += 1
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "Available models:\n"
                    "  gemini-4-neon-xhigh (default)\n"
                    "  claude-opus-5-5-high\n"
                ),
                stderr="",
            )
        raise AssertionError(f"Unexpected ModelCatalog command: {cmd}")

    def _default_runtime_runner(
        cmd: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            txt = ver_file.read_text(encoding="utf-8").strip() if ver_file.is_file() else ""
            if not txt:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="missing")
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{txt}\n", stderr="")
        if "update" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="Already up to date.\n", stderr="")
        raise AssertionError(f"Unexpected AgyRuntimeClient command: {cmd}")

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
        cancel_grace_timeout_sec=1.5,
        terminate_grace_sec=0.3,
        acp_command_override=[
            sys.executable,
            "-u",
            str(FAKE_ACP_SCRIPT),
            "--version-file",
            str(ver_file),
        ],
    )
    compact_svc = CompactService(store=store, event_bus=bus, agent_service=agent_svc)
    session_svc = SessionService(store=store, event_bus=bus, agent_service=agent_svc)
    catalog = ModelCatalog("agy", runner=_catalog_runner)
    runtime_client = AgyRuntimeClient(
        "agy",
        global_gemini_dir=gemini,
        runner=update_runner or _default_runtime_runner,
        which=lambda _bin: "/usr/local/bin/agy",
    )
    runtime_svc = RuntimeService(
        store=store,
        event_bus=bus,
        agent_service=agent_svc,
        runtime_client=runtime_client,
        model_catalog=catalog,
        auto_update_on_startup=auto_update_on_startup,
        update_timeout_sec=5.0,
    )
    agent_svc.add_on_pool_changed(runtime_svc.broadcast_snapshot)

    return {
        "store": store,
        "bus": bus,
        "agent_svc": agent_svc,
        "compact_svc": compact_svc,
        "session_svc": session_svc,
        "catalog": catalog,
        "runtime_client": runtime_client,
        "runtime_svc": runtime_svc,
        "ver_file": ver_file,
        "proj": proj,
        "gemini": gemini,
        "model_calls": model_calls,
    }


async def _wait_for_hold_active(
    bus: EventBus,
    agent_svc: AgentService,
    agent_id: str,
    prompt: str = "[HOLD] stay busy",
) -> str:
    """Start a `[HOLD]` turn and wait deterministically until ACP tool_call is live."""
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


async def test_agent_service_usage_drop_and_zero_placeholder(tmp_path: Path) -> None:
    env = _make_runtime_env(tmp_path)
    store: SQLiteStore = env["store"]
    bus: EventBus = env["bus"]
    agent_svc: AgentService = env["agent_svc"]
    proj: Path = env["proj"]

    try:
        created = agent_svc.create_agent(CreateAgentRequest(name="UsageDropAgent", cwd=str(proj)))
        aid = created.agent_id
        sid = created.active_session_id
        assert sid is not None

        # Subscribe before sending to capture live ephemeral `turn.usage` SSE events
        usage_events: list[HubEvent] = []
        sub = bus.subscribe(agent_id=aid)
        try:
            res_drop = await agent_svc.send_message(
                aid, SendMessageRequest(prompt="[USAGE_DROP] trigger auto-compact", wait=True)
            )
            assert res_drop.status == TurnStatus.COMPLETED

            while True:
                ev = await asyncio.wait_for(sub.__anext__(), timeout=2.0)
                if ev.type == "turn.usage":
                    usage_events.append(ev)
                if ev.type == "turn.completed" and ev.turn_id == res_drop.turn_id:
                    break

            # 1. Verify SSE carried both 530000 and the downward drop to 53700
            seen_inputs = [ev.payload["token_usage"]["input"] for ev in usage_events]
            assert 530000 in seen_inputs
            assert seen_inputs[-1] == 53700

            # 2. Verify SQLite agent/session rows and get_agent_detail reflect 53700/1048576
            agent_after_drop = store.get_agent(aid)
            assert agent_after_drop is not None
            assert agent_after_drop.token_usage.input == 53700
            assert agent_after_drop.token_usage.output == 0
            assert agent_after_drop.token_usage.thinking == 0
            assert agent_after_drop.token_usage.limit == 1048576

            ses_after_drop = store.get_session(aid, sid)
            assert ses_after_drop is not None
            assert ses_after_drop.token_usage.input == 53700
            assert ses_after_drop.token_usage.limit == 1048576

            detail_after_drop = agent_svc.get_agent_detail(aid)
            assert detail_after_drop.token_usage.input == 53700
            assert detail_after_drop.token_usage.limit == 1048576

            # 3. Subsequent zero placeholder (`used=0, size=1048576`) preserves 53700
            res_zero = await agent_svc.send_message(
                aid, SendMessageRequest(prompt="[USAGE_ZERO] placeholder", wait=True)
            )
            assert res_zero.status == TurnStatus.COMPLETED
            agent_after_zero = store.get_agent(aid)
            assert agent_after_zero is not None
            assert agent_after_zero.token_usage.input == 53700
            assert agent_after_zero.token_usage.limit == 1048576
            assert agent_svc.get_agent_detail(aid).token_usage.input == 53700
        finally:
            await sub.aclose()
    finally:
        await agent_svc.shutdown_all_sessions()


async def test_runtime_startup_auto_update_and_single_flight(tmp_path: Path) -> None:
    update_entered = threading.Event()
    release_update = threading.Event()
    mode = {"behavior": "upgrade"}

    ver_file_ref: list[Path] = []

    def _controlled_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        ver_file = ver_file_ref[0]
        if "--version" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=f"{ver_file.read_text(encoding='utf-8').strip()}\n", stderr=""
            )
        if "update" in cmd:
            behavior = mode["behavior"]
            if behavior == "upgrade":
                update_entered.set()
                assert release_update.wait(timeout=5.0)
                ver_file.write_text("1.5.17", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="Updated to 1.5.17\n", stderr="")
            if behavior == "fail":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="network unreachable")
            if behavior == "timeout":
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)
        raise AssertionError(f"Unexpected cmd: {cmd}")

    env = _make_runtime_env(
        tmp_path,
        initial_version="1.5.16",
        auto_update_on_startup=True,
        update_runner=_controlled_runner,
    )
    ver_file_ref.append(env["ver_file"])

    store: SQLiteStore = env["store"]
    bus: EventBus = env["bus"]
    agent_svc: AgentService = env["agent_svc"]
    runtime_svc: RuntimeService = env["runtime_svc"]
    proj: Path = env["proj"]
    model_calls: list[int] = env["model_calls"]

    try:
        # Prepare 1 idle outdated agent + 1 running outdated agent on 1.5.16
        idle_ag = agent_svc.create_agent(CreateAgentRequest(name="IdleOld", cwd=str(proj)))
        run_ag = agent_svc.create_agent(CreateAgentRequest(name="RunningOld", cwd=str(proj)))

        t1 = await agent_svc.send_message(
            idle_ag.agent_id, SendMessageRequest(prompt="warm idle", wait=True)
        )
        assert t1.status == TurnStatus.COMPLETED
        idle_conv_before = store.get_agent(idle_ag.agent_id)
        assert idle_conv_before is not None and idle_conv_before.conversation_id is not None

        await _wait_for_hold_active(bus, agent_svc, run_ag.agent_id)

        # Subscribe to global SSE to assert `runtime.updated` transitions deterministically
        runtime_events: list[dict[str, Any]] = []
        sub = bus.subscribe()
        try:
            startup_task = runtime_svc.start_startup_check()
            assert startup_task is not None
            await asyncio.to_thread(update_entered.wait, 5.0)

            # While startup update is in flight:
            # 1. Manual update, external recycle, and interrupt-resume ALL fail closed 409
            with pytest.raises(HubError) as dup_upd:
                await runtime_svc.check_and_update(trigger=RuntimeCheckTrigger.MANUAL)
            assert dup_upd.value.status_code == 409
            assert dup_upd.value.code == "UPDATE_IN_PROGRESS"

            with pytest.raises(HubError) as mid_rec:
                await runtime_svc.recycle_idle_processes()
            assert mid_rec.value.status_code == 409
            assert mid_rec.value.code == "UPDATE_IN_PROGRESS"

            with pytest.raises(HubError) as mid_int:
                await runtime_svc.interrupt_and_resume_processes()
            assert mid_int.value.status_code == 409
            assert mid_int.value.code == "UPDATE_IN_PROGRESS"

            # Duplicate startup check skips cleanly without raising
            dup_startup = await runtime_svc.check_and_update(trigger=RuntimeCheckTrigger.STARTUP)
            assert dup_startup.changed is False

            # Release startup update -> 1.5.17
            release_update.set()
            await asyncio.wait_for(startup_task, timeout=5.0)

            # Catalog refreshed on version change; idle outdated recycled while running stayed
            assert model_calls[0] == 1
            snap = await runtime_svc.get_snapshot()
            assert snap.disk_version == "1.5.17"
            assert snap.previous_version == "1.5.16"
            assert snap.update_status == RuntimeUpdateStatus.UPDATED
            assert snap.last_check_trigger == RuntimeCheckTrigger.STARTUP
            assert snap.update_error is None
            assert snap.total_processes == 1
            assert snap.outdated_count == 1
            assert snap.outdated_idle_count == 0
            assert snap.outdated_running_count == 1
            assert snap.processes[0].agent_id == run_ag.agent_id
            assert snap.processes[0].acp_version == "1.5.16"
            assert snap.processes[0].is_outdated is True
            assert snap.processes[0].status == RuntimeProcessStatus.RUNNING
            assert snap.processes[0].elapsed_ms >= 0

            # Idle agent's conversation_id was preserved in SQLite despite process eviction
            idle_after = store.get_agent(idle_ag.agent_id)
            assert idle_after is not None
            assert idle_after.conversation_id == idle_conv_before.conversation_id
            assert agent_svc.get_live_client_locked(idle_ag.agent_id) is None

            # Manual update error (502) and timeout (504) fail loud & retain ERROR state
            mode["behavior"] = "fail"
            with pytest.raises(HubError) as fail_exc:
                await runtime_svc.check_and_update(trigger=RuntimeCheckTrigger.MANUAL)
            assert fail_exc.value.status_code == 502
            assert fail_exc.value.code == "AGY_UPDATE_FAILED"
            err_snap = runtime_svc.build_snapshot_cached()
            assert err_snap.update_status == RuntimeUpdateStatus.ERROR
            assert err_snap.update_error is not None
            assert err_snap.update_error.code == "AGY_UPDATE_FAILED"

            mode["behavior"] = "timeout"
            with pytest.raises(HubError) as to_exc:
                await runtime_svc.check_and_update(trigger=RuntimeCheckTrigger.MANUAL)
            assert to_exc.value.status_code == 504
            assert to_exc.value.code == "AGY_UPDATE_TIMEOUT"
            to_snap = runtime_svc.build_snapshot_cached()
            assert to_snap.update_status == RuntimeUpdateStatus.ERROR
            assert to_snap.update_error is not None
            assert to_snap.update_error.code == "AGY_UPDATE_TIMEOUT"

            while True:
                ev = await asyncio.wait_for(sub.__anext__(), timeout=2.0)
                if ev.type == "runtime.updated":
                    rt_payload = ev.payload["runtime"]
                    runtime_events.append(rt_payload)
                    err_obj = rt_payload.get("update_error") or {}
                    if err_obj.get("code") == "AGY_UPDATE_TIMEOUT":
                        break

            seen_statuses = [item["update_status"] for item in runtime_events]
            assert "updating" in seen_statuses
            assert "updated" in seen_statuses
            assert "error" in seen_statuses
        finally:
            await sub.aclose()
    finally:
        await runtime_svc.shutdown()
        await agent_svc.shutdown_all_sessions()


async def test_runtime_recycle_and_interrupt_resume_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _make_runtime_env(tmp_path, initial_version="1.5.16", auto_update_on_startup=False)
    store: SQLiteStore = env["store"]
    bus: EventBus = env["bus"]
    agent_svc: AgentService = env["agent_svc"]
    compact_svc: CompactService = env["compact_svc"]
    session_svc: SessionService = env["session_svc"]
    runtime_svc: RuntimeService = env["runtime_svc"]
    ver_file: Path = env["ver_file"]
    proj: Path = env["proj"]

    try:
        # 1. Create 4 agents to verify deterministic sort order & null-safe is_outdated
        old_idle = agent_svc.create_agent(CreateAgentRequest(name="OldIdle", cwd=str(proj)))
        old_run = agent_svc.create_agent(CreateAgentRequest(name="OldRun", cwd=str(proj)))
        cur_idle = agent_svc.create_agent(CreateAgentRequest(name="CurIdle", cwd=str(proj)))
        cur_run = agent_svc.create_agent(CreateAgentRequest(name="CurRun", cwd=str(proj)))

        # Boot old_idle & old_run on 1.5.16
        await agent_svc.send_message(
            old_idle.agent_id, SendMessageRequest(prompt="old idle warm", wait=True)
        )
        old_run_tid = await _wait_for_hold_active(bus, agent_svc, old_run.agent_id)
        old_run_client = agent_svc.get_live_client_locked(old_run.agent_id)
        assert old_run_client is not None
        old_run_pid = old_run_client.pid

        # Upgrade disk version to 1.5.17, then boot cur_idle & cur_run on 1.5.17
        ver_file.write_text("1.5.17", encoding="utf-8")
        await agent_svc.send_message(
            cur_idle.agent_id, SendMessageRequest(prompt="cur idle warm", wait=True)
        )
        await _wait_for_hold_active(bus, agent_svc, cur_run.agent_id)

        snap = await runtime_svc.get_snapshot()
        assert snap.disk_version == "1.5.17"
        assert snap.total_processes == 4
        assert snap.outdated_count == 2
        assert snap.outdated_idle_count == 1
        assert snap.outdated_running_count == 1
        assert [p.agent_id for p in snap.processes] == [
            old_run.agent_id,
            old_idle.agent_id,
            cur_run.agent_id,
            cur_idle.agent_id,
        ]

        # Null-safe check: when disk_version is unreadable (None), is_outdated=False & counts=0
        ver_file.write_text("", encoding="utf-8")
        unknown_snap = await runtime_svc.get_snapshot()
        assert unknown_snap.disk_version is None
        assert unknown_snap.outdated_count == 0
        assert all(p.is_outdated is False for p in unknown_snap.processes)
        ver_file.write_text("1.5.17", encoding="utf-8")

        # 2. Single recycle errors: 404 unknown, 409 running
        with pytest.raises(HubError) as not_found_exc:
            await runtime_svc.recycle_idle_processes(agent_ids=["agt_missing"])
        assert not_found_exc.value.status_code == 404
        assert not_found_exc.value.code == "AGENT_NOT_FOUND"

        with pytest.raises(HubError) as busy_exc:
            await runtime_svc.recycle_idle_processes(agent_ids=[old_run.agent_id])
        assert busy_exc.value.status_code == 409
        assert busy_exc.value.code == "AGENT_BUSY"

        # Batch recycle skips running, current, and missing without failing
        skip_batch = await runtime_svc.recycle_idle_processes(
            agent_ids=[old_run.agent_id, cur_idle.agent_id, "agt_missing"]
        )
        assert skip_batch.recycled_count == 0
        assert skip_batch.skipped_count == 3
        assert [r.reason for r in skip_batch.results] == [
            "agent_running",
            "already_current",
            "agent_not_found",
        ]

        # 3. Single recycle on idle outdated preserves conversation_id; next turn boots 1.5.17
        old_idle_before = store.get_agent(old_idle.agent_id)
        assert old_idle_before is not None and old_idle_before.conversation_id is not None
        rec_one = await runtime_svc.recycle_idle_processes(agent_ids=[old_idle.agent_id])
        assert rec_one.recycled_count == 1
        assert rec_one.results[0].outcome == ProcessSwitchOutcome.RECYCLED
        assert rec_one.results[0].previous_version == "1.5.16"
        assert store.get_agent(old_idle.agent_id).conversation_id == old_idle_before.conversation_id  # type: ignore[union-attr]

        after_rec_turn = await agent_svc.send_message(
            old_idle.agent_id, SendMessageRequest(prompt="resume on new version", wait=True)
        )
        assert after_rec_turn.status == TurnStatus.COMPLETED
        new_idle_client = agent_svc.get_live_client_locked(old_idle.agent_id)
        assert new_idle_client is not None and new_idle_client.server_version == "1.5.17"

        # 4. Batch interrupt-and-resume picks ONLY initially running outdated (not idle outdated)
        ver_file.write_text("1.5.16", encoding="utf-8")
        idle_only_old = agent_svc.create_agent(
            CreateAgentRequest(name="IdleOnlyOld", cwd=str(proj))
        )
        await agent_svc.send_message(
            idle_only_old.agent_id, SendMessageRequest(prompt="stay idle on 1.5.16", wait=True)
        )
        ver_file.write_text("1.5.17", encoding="utf-8")

        batch_int = await runtime_svc.interrupt_and_resume_processes(source=Origin.CLI)
        assert batch_int.resumed_count == 1
        assert len(batch_int.results) == 1
        item = batch_int.results[0]
        assert item.agent_id == old_run.agent_id
        assert item.outcome == ProcessSwitchOutcome.RESUMED
        assert item.cancelled_turn_id == old_run_tid
        assert item.resumed_turn_id is not None

        resumed_wait = await agent_svc.wait_for_turn(
            old_run.agent_id, turn_id=item.resumed_turn_id, timeout_sec=5.0
        )
        assert resumed_wait.status == TurnStatus.COMPLETED
        new_run_client = agent_svc.get_live_client_locked(old_run.agent_id)
        assert new_run_client is not None
        assert new_run_client.server_version == "1.5.17"
        assert new_run_client.pid != old_run_pid
        assert store.get_turn(old_run.agent_id, old_run_tid).status == TurnStatus.CANCELLED  # type: ignore[union-attr]
        # Idle outdated agent was untouched (still 1 turn, still 1.5.16)
        assert agent_svc.get_messages(idle_only_old.agent_id).total == 1

        # 5. Race: explicit interrupt-resume on already-idle process -> RECYCLED, 0 fake turns
        idle_race_res = await runtime_svc.interrupt_and_resume_processes(
            agent_ids=[idle_only_old.agent_id]
        )
        assert idle_race_res.recycled_count == 1
        assert idle_race_res.resumed_count == 0
        assert idle_race_res.results[0].outcome == ProcessSwitchOutcome.RECYCLED
        assert idle_race_res.results[0].reason == "became_idle_before_interrupt"
        assert agent_svc.get_live_client_locked(idle_only_old.agent_id) is None
        assert agent_svc.get_messages(idle_only_old.agent_id).total == 1

        # 6. Running /compact target -> cancels compact, closes old ACP, 0 new turns
        ver_file.write_text("1.5.16", encoding="utf-8")
        cmp_ag = agent_svc.create_agent(CreateAgentRequest(name="CompactOld", cwd=str(proj)))
        await agent_svc.send_message(
            cmp_ag.agent_id, SendMessageRequest(prompt="seed before compact", wait=True)
        )
        ver_file.write_text("1.5.17", encoding="utf-8")

        bound_ev = asyncio.Event()
        orig_bind = agent_svc.bind_active_operation_acp_locked

        def _spy_bind(*args: Any, **kwargs: Any) -> None:
            orig_bind(*args, **kwargs)
            bound_ev.set()

        monkeypatch.setattr(agent_svc, "bind_active_operation_acp_locked", _spy_bind)
        await compact_svc.compact_session(
            cmp_ag.agent_id, CompactSessionRequest(focus="[HOLD]", wait=False)
        )
        await asyncio.wait_for(bound_ev.wait(), timeout=5.0)
        monkeypatch.setattr(agent_svc, "bind_active_operation_acp_locked", orig_bind)

        cmp_int = await runtime_svc.interrupt_and_resume_processes(agent_ids=[cmp_ag.agent_id])
        assert cmp_int.recycled_count == 1
        assert cmp_int.resumed_count == 0
        assert cmp_int.results[0].outcome == ProcessSwitchOutcome.RECYCLED
        assert cmp_int.results[0].reason == "cancelled_compact_no_resume"
        assert cmp_int.results[0].cancelled_turn_id is None
        assert agent_svc.get_live_client_locked(cmp_ag.agent_id) is None
        assert agent_svc.get_messages(cmp_ag.agent_id).total == 1

        # 7. expected_session_id 409 SESSION_MISMATCH + batch per-item failure resilience
        with pytest.raises(HubError) as mismatch_exc:
            await agent_svc.send_message(
                old_idle.agent_id,
                SendMessageRequest(prompt="wrong session guard", wait=False),
                expected_session_id="ses_wrong_id",
            )
        assert mismatch_exc.value.status_code == 409
        assert mismatch_exc.value.code == "SESSION_MISMATCH"

        # Batch of 2 running outdated agents: switch session on agent 1 right before send_message
        # -> agent 1 records FAILED(session_mismatch), agent 2 STILL succeeds with RESUMED!
        ver_file.write_text("1.5.16", encoding="utf-8")
        batch_a = agent_svc.create_agent(CreateAgentRequest(name="BatchRaceA", cwd=str(proj)))
        batch_b = agent_svc.create_agent(CreateAgentRequest(name="BatchRaceB", cwd=str(proj)))
        await _wait_for_hold_active(bus, agent_svc, batch_a.agent_id)
        await _wait_for_hold_active(bus, agent_svc, batch_b.agent_id)
        ver_file.write_text("1.5.17", encoding="utf-8")

        orig_send = agent_svc.send_message
        injected = {"done": False}

        async def _switch_session_before_send(
            agent_id: str,
            req: SendMessageRequest,
            *,
            expected_session_id: str | None = None,
        ) -> Any:
            if agent_id == batch_a.agent_id and not injected["done"]:
                injected["done"] = True
                await session_svc.create_session(
                    batch_a.agent_id, CreateSessionRequest(title="Raced Session")
                )
            return await orig_send(agent_id, req, expected_session_id=expected_session_id)

        monkeypatch.setattr(agent_svc, "send_message", _switch_session_before_send)
        batch_res = await runtime_svc.interrupt_and_resume_processes(
            agent_ids=[batch_a.agent_id, batch_b.agent_id]
        )
        assert batch_res.failed_count == 1
        assert batch_res.resumed_count == 1
        by_id = {r.agent_id: r for r in batch_res.results}
        assert by_id[batch_a.agent_id].outcome == ProcessSwitchOutcome.FAILED
        assert by_id[batch_a.agent_id].error is not None
        assert by_id[batch_a.agent_id].error.code == "SESSION_MISMATCH"
        assert by_id[batch_b.agent_id].outcome == ProcessSwitchOutcome.RESUMED
        assert by_id[batch_b.agent_id].resumed_turn_id is not None
        wait_b = await agent_svc.wait_for_turn(
            batch_b.agent_id, turn_id=by_id[batch_b.agent_id].resumed_turn_id, timeout_sec=5.0
        )
        assert wait_b.status == TurnStatus.COMPLETED
    finally:
        await runtime_svc.shutdown()
        await agent_svc.shutdown_all_sessions()


async def test_busy_operations_guards_runtime_switch_and_send_interrupt(tmp_path: Path) -> None:
    """_busy_operations blocks recycle, interrupt-resume, and send(interrupt=True) with 409."""
    env = _make_runtime_env(tmp_path, initial_version="1.5.16")
    agent_svc: AgentService = env["agent_svc"]
    runtime_svc: RuntimeService = env["runtime_svc"]
    ver_file: Path = env["ver_file"]
    proj: Path = env["proj"]

    try:
        created = agent_svc.create_agent(CreateAgentRequest(name="BusyGuardAgent", cwd=str(proj)))
        aid = created.agent_id
        r1 = await agent_svc.send_message(aid, SendMessageRequest(prompt="warm up", wait=True))
        assert r1.status == TurnStatus.COMPLETED
        ver_file.write_text("1.5.17", encoding="utf-8")

        async with agent_svc.agent_lock(aid):
            token = agent_svc.begin_busy_operation_locked(aid, "mcp_reconnect")
        try:
            # 1. send_message EVEN with interrupt=True MUST fail 409 AGENT_BUSY
            with pytest.raises(HubError) as send_exc:
                await agent_svc.send_message(
                    aid, SendMessageRequest(prompt="try interrupt", interrupt=True, wait=False)
                )
            assert send_exc.value.code == "AGENT_BUSY"
            assert send_exc.value.status_code == 409

            # 2. Single recycle fails 409 AGENT_BUSY
            with pytest.raises(HubError) as rec_exc:
                await runtime_svc.recycle_idle_processes(agent_ids=[aid])
            assert rec_exc.value.code == "AGENT_BUSY"
            assert rec_exc.value.status_code == 409

            # 3. Single interrupt-resume fails 409 AGENT_BUSY; batch skips cleanly
            with pytest.raises(HubError) as ir_exc:
                await runtime_svc.interrupt_and_resume_processes(agent_ids=[aid])
            assert ir_exc.value.code == "AGENT_BUSY"
            assert ir_exc.value.status_code == 409

            batch_ir = await runtime_svc.interrupt_and_resume_processes(
                agent_ids=[aid, "agt_nonexistent"]
            )
            by_id = {item.agent_id: item for item in batch_ir.results}
            assert by_id[aid].outcome == ProcessSwitchOutcome.SKIPPED
            assert by_id[aid].reason == "agent_busy_operation"
        finally:
            await agent_svc.end_busy_operation(aid, token)

        # Once released, recycle succeeds normally
        ok_rec = await runtime_svc.recycle_idle_processes(agent_ids=[aid])
        assert ok_rec.recycled_count == 1
    finally:
        await runtime_svc.shutdown()
        await agent_svc.shutdown_all_sessions()
