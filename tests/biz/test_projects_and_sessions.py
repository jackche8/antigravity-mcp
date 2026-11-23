"""Business-layer flow tests for ProjectService, SessionService, single-lock pool & uploads."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from agy_hub.biz.agent_service import AgentService
from agy_hub.biz.project_service import ProjectService
from agy_hub.biz.session_service import SessionService
from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    AgentStatus,
    CloneAgentRequest,
    CreateAgentRequest,
    CreateSessionRequest,
    EnsureProjectRequest,
    HubError,
    RetryTurnRequest,
    SendMessageRequest,
    TurnStatus,
    UpdateAgentRequest,
    UpdateProjectRequest,
)
from agy_hub.logic.sqlite_store import SQLiteStore
from agy_hub.logic.upload_store import UploadStore
from agy_sdk.profile_store import ProfileStore

FAKE_ACP_SCRIPT = Path(__file__).resolve().parents[1] / "helpers" / "fake_acp.py"


def _make_services(
    tmp_path: Path,
) -> tuple[SQLiteStore, EventBus, UploadStore, ProjectService, AgentService, SessionService, Path]:
    gemini = tmp_path / "gemini"
    (gemini / "config").mkdir(parents=True)
    (gemini / "config" / "mcp_config.json").write_text('{"mcpServers":{}}', encoding="utf-8")
    proj = tmp_path / "proj_alpha"
    (proj / ".git").mkdir(parents=True)

    store = SQLiteStore(tmp_path / "hub.db")
    bus = EventBus(store)
    profiles = ProfileStore(tmp_path / "profiles", gemini)
    uploads = UploadStore(tmp_path / "uploads")
    proj_svc = ProjectService(store=store, event_bus=bus)
    agent_svc = AgentService(
        store=store,
        profile_store=profiles,
        event_bus=bus,
        global_gemini_dir=gemini,
        control_rpc_timeout_sec=5.0,
        cancel_grace_timeout_sec=1.0,
        acp_command_override=[sys.executable, "-u", str(FAKE_ACP_SCRIPT)],
        upload_store=uploads,
    )
    ses_svc = SessionService(store=store, event_bus=bus, agent_service=agent_svc)
    return store, bus, uploads, proj_svc, agent_svc, ses_svc, proj


async def test_project_service_crud_idempotent_rename_and_non_empty_guard(tmp_path: Path) -> None:
    store, _bus, _uploads, proj_svc, agent_svc, _ses_svc, proj_a = _make_services(tmp_path)
    proj_b = tmp_path / "proj_beta"
    proj_b.mkdir()

    # 1. Invalid cwd -> 400 INVALID_CWD
    with pytest.raises(HubError) as bad_cwd:
        proj_svc.ensure_project(EnsureProjectRequest(cwd=str(tmp_path / "missing")))
    assert bad_cwd.value.code == "INVALID_CWD" and bad_cwd.value.status_code == 400

    # 2. Create project -> created=True + project.created event
    ens1 = proj_svc.ensure_project(EnsureProjectRequest(cwd=str(proj_a), name="Alpha"))
    assert ens1.created is True and ens1.project.name == "Alpha"
    pid = ens1.project.project_id

    # 3. Rename project -> project.updated; same cwd allowed, different cwd -> 422 CWD_IMMUTABLE
    renamed = proj_svc.update_project(
        pid, UpdateProjectRequest(name="Alpha Custom", cwd=str(proj_a))
    )
    assert renamed.name == "Alpha Custom"
    with pytest.raises(HubError) as cwd_imm:
        proj_svc.update_project(pid, UpdateProjectRequest(cwd=str(proj_b)))
    assert cwd_imm.value.code == "CWD_IMMUTABLE" and cwd_imm.value.status_code == 422

    # 4. Idempotent ensure_project MUST return created=False and MUST NOT overwrite renamed name!
    ens2 = proj_svc.ensure_project(EnsureProjectRequest(cwd=str(proj_a), name="Attempt Overwrite"))
    assert ens2.created is False
    assert ens2.project.project_id == pid
    assert ens2.project.name == "Alpha Custom"

    # 5. Create agent by project_id only (cwd omitted) + mismatch guard
    with pytest.raises(HubError) as mismatch:
        agent_svc.create_agent(CreateAgentRequest(project_id=pid, cwd=str(proj_b)))
    assert mismatch.value.code == "CWD_PROJECT_MISMATCH" and mismatch.value.status_code == 422

    agt = agent_svc.create_agent(CreateAgentRequest(project_id=pid, name="Proj Agent"))
    assert agt.project_id == pid and Path(agt.cwd) == proj_a.resolve()
    assert agt.session_count == 1 and agt.active_session_title == "新对话"

    # 6. Deleting non-empty project fails 409 PROJECT_NOT_EMPTY
    with pytest.raises(HubError) as non_empty:
        proj_svc.delete_project(pid)
    assert non_empty.value.code == "PROJECT_NOT_EMPTY" and non_empty.value.status_code == 409

    # 7. Clone agent to proj_b auto-ensures proj_b & emits project.created
    cloned = agent_svc.clone_agent(agt.agent_id, CloneAgentRequest(cwd=str(proj_b)))
    assert cloned.project_id != pid and cloned.session_count == 1

    # 8. Delete agent -> project now empty -> delete_project succeeds + project.deleted event
    await agent_svc.delete_agent(agt.agent_id)
    del_res = proj_svc.delete_project(pid)
    assert del_res.deleted is True and del_res.project_id == pid
    ev_types = [e.type for e in store.list_events_after(0)]
    assert {"project.created", "project.updated", "project.deleted"} <= set(ev_types)

    with pytest.raises(HubError) as not_found:
        proj_svc.delete_project(pid)
    assert not_found.value.code == "PROJECT_NOT_FOUND" and not_found.value.status_code == 404


async def test_sessions_pool_eviction_auto_title_retry_mismatch_and_upload_cleanup(
    tmp_path: Path,
) -> None:
    store, bus, uploads, _proj_svc, agent_svc, ses_svc, proj = _make_services(tmp_path)

    agt = agent_svc.create_agent(CreateAgentRequest(cwd=str(proj), name="Multi Ses"))
    aid = agt.agent_id
    ses1_id = agt.active_session_id
    assert ses1_id is not None

    try:
        # 1. Turn 1 auto-titles "新对话" from prompt (<=40 chars) & emits session.updated
        r1 = await agent_svc.send_message(
            aid,
            SendMessageRequest(prompt="排查 session pool 逐出逻辑并核对历史隔离", wait=True),
        )
        assert r1.status == TurnStatus.COMPLETED
        assert r1.turn.session_id == ses1_id
        d1 = agent_svc.get_agent_detail(aid)
        assert d1.active_session_title == "排查 session pool 逐出逻辑并核对历史隔离"
        assert d1.conversation_id is not None
        assert aid in agent_svc._acp_pool and agent_svc._acp_pool[aid].is_alive
        first_pid = agent_svc._acp_pool[aid].pid
        ev_types = [e.type for e in store.list_events_after(0, agent_id=aid)]
        assert "session.updated" in ev_types

        # 2. Interrupt turn -> agent becomes INTERRUPTED; create_session evicts pool & resets IDLE!
        ev_stream = bus.subscribe(agent_id=aid)
        hold_res = await agent_svc.send_message(
            aid, SendMessageRequest(prompt="[HOLD] wait before cancel", wait=False)
        )
        try:
            async with asyncio.timeout(5.0):
                async for ev in ev_stream:
                    if ev.type == "turn.tool_call":
                        break
        finally:
            await ev_stream.aclose()
        # While RUNNING, create_session & delete_session fail closed 409 AGENT_BUSY
        with pytest.raises(HubError) as busy_create:
            await ses_svc.create_session(aid, CreateSessionRequest(title="Blocked"))
        assert busy_create.value.code == "AGENT_BUSY" and busy_create.value.status_code == 409
        with pytest.raises(HubError) as busy_del:
            await ses_svc.delete_session(aid, ses1_id)
        assert busy_del.value.code == "AGENT_BUSY" and busy_del.value.status_code == 409

        await agent_svc.cancel_agent(aid)
        assert agent_svc.get_agent_detail(aid).status == AgentStatus.INTERRUPTED

        ses2 = await ses_svc.create_session(aid, CreateSessionRequest(title="Clean Thread"))
        assert ses2.is_active is True and ses2.title == "Clean Thread"
        # Pool MUST be evicted on create_session and status reset to IDLE
        assert aid not in agent_svc._acp_pool
        d2 = agent_svc.get_agent_detail(aid)
        assert d2.status == AgentStatus.IDLE
        assert d2.active_session_id == ses2.session_id
        assert d2.session_count == 2
        assert d2.turns == []
        assert d2.conversation_id is None

        # Empty new session: /wait (turn_id=None) MUST return 404 TURN_NOT_FOUND!
        with pytest.raises(HubError) as empty_wait:
            await agent_svc.wait_for_turn(aid)
        assert empty_wait.value.code == "TURN_NOT_FOUND" and empty_wait.value.status_code == 404

        # Cross-session retry_turn MUST fail closed with 409 SESSION_MISMATCH!
        with pytest.raises(HubError) as mismatch_retry:
            await agent_svc.retry_turn(aid, r1.turn_id, RetryTurnRequest(wait=False))
        assert mismatch_retry.value.code == "SESSION_MISMATCH"
        assert mismatch_retry.value.status_code == 409

        # Explicit turn_id still readable via get_messages; explicit session_id reads ses1 turns
        m_turn = agent_svc.get_messages(aid, turn_id=hold_res.turn_id)
        assert m_turn.total == 1 and m_turn.turns[0].turn_id == hold_res.turn_id
        m_ses1 = agent_svc.get_messages(aid, session_id=ses1_id)
        assert m_ses1.session_id == ses1_id and m_ses1.total == 2

        # Send a turn in ses2 -> spawns fresh ACP process (different PID from ses1)
        r2 = await agent_svc.send_message(aid, SendMessageRequest(prompt="hello ses2", wait=True))
        assert r2.status == TurnStatus.COMPLETED
        assert aid in agent_svc._acp_pool
        ses2_pid = agent_svc._acp_pool[aid].pid
        assert ses2_pid != first_pid

        # 3. activate_session back to ses1 MUST evict live ses2 ACP client from pool!
        detail_back = await ses_svc.activate_session(aid, ses1_id)
        assert detail_back.active_session_id == ses1_id
        assert aid not in agent_svc._acp_pool
        assert len(detail_back.turns) == 2

        # Search sessions by keyword in title and turn text
        found_ses2 = ses_svc.list_sessions(aid, q="hello ses2")
        assert [s.session_id for s in found_ses2.items] == [ses2.session_id]

        # Deleting active session rejected 409 SESSION_ACTIVE; deleting inactive ses2 succeeds
        with pytest.raises(HubError) as active_del:
            await ses_svc.delete_session(aid, ses1_id)
        assert active_del.value.code == "SESSION_ACTIVE" and active_del.value.status_code == 409

        del_ses2 = await ses_svc.delete_session(aid, ses2.session_id)
        assert del_ses2.deleted is True and store.get_turn(aid, r2.turn_id) is None

        # 4. PATCH on CLOSED agent fails 409 AGENT_CLOSED; create_session on CLOSED fails too
        await agent_svc.close_agent(aid)
        with pytest.raises(HubError) as patch_closed:
            await agent_svc.update_agent(aid, UpdateAgentRequest(name="Blocked"))
        assert patch_closed.value.code == "AGENT_CLOSED" and patch_closed.value.status_code == 409
        with pytest.raises(HubError) as ses_closed:
            await ses_svc.create_session(aid, CreateSessionRequest())
        assert ses_closed.value.code == "AGENT_CLOSED" and ses_closed.value.status_code == 409

        # 5. delete_agent cleans up agent's uploaded attachment directory
        await agent_svc.reopen_agent(aid)
        up_dir = uploads.agent_dir(aid)
        up_dir.mkdir(parents=True, exist_ok=True)
        (up_dir / "note.txt").write_text("temp", encoding="utf-8")
        assert up_dir.exists()
        await agent_svc.delete_agent(aid)
        assert not up_dir.exists()

        # Confirm durable session SSE events were published
        all_ev = [e.type for e in store.list_events_after(0)]
        assert "agent.deleted" in all_ev
    finally:
        await agent_svc.shutdown_all_sessions()
