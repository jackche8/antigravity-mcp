"""Live end-to-end smoke test against real local `agy 1.5.14` (opt-in via --live-agy)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from agy_hub.biz.agent_service import AgentService
from agy_hub.logic.catalog import DEFAULT_MODEL
from agy_hub.logic.event_bus import EventBus
from agy_hub.logic.models import (
    CreateAgentRequest,
    McpCatalogRef,
    McpCatalogSource,
    Origin,
    SendMessageRequest,
    TurnStatus,
)
from agy_hub.logic.profile_store import ProfileStore
from agy_hub.logic.sqlite_store import SQLiteStore

REPO_ROOT = Path(__file__).resolve().parents[2]


def _snapshot_dir(path: Path) -> dict[str, bytes | str]:
    snap: dict[str, bytes | str] = {}
    if not path.is_dir():
        return snap
    for p in sorted(path.iterdir()):
        if p.is_file() and not p.is_symlink():
            snap[p.name] = p.read_bytes()
        elif p.is_dir():
            snap[p.name] = f"dir:{sorted(c.name for c in p.iterdir())}"
    return snap


async def test_live_agy_isolated_multiturn_resume_and_zero_pollution(tmp_path: Path) -> None:
    agy_bin = shutil.which("agy")
    if agy_bin is None:
        pytest.skip("agy CLI not found on PATH")

    global_gemini = Path.home() / ".gemini"
    global_cfg_before = _snapshot_dir(global_gemini / "config")
    ws_mcp_path = REPO_ROOT / ".agents" / "mcp_config.json"
    ws_mcp_before = ws_mcp_path.read_bytes() if ws_mcp_path.is_file() else None

    store = SQLiteStore(tmp_path / "live.db")
    bus = EventBus(store)
    profiles = ProfileStore(tmp_path / "profiles", global_gemini)
    svc = AgentService(
        store=store,
        profile_store=profiles,
        event_bus=bus,
        global_gemini_dir=global_gemini,
        agy_bin=agy_bin,
        control_rpc_timeout_sec=30.0,
        cancel_grace_timeout_sec=5.0,
    )
    try:
        # 1. Pure-chat zero-tool isolated agent with default gemini-4-neon-xhigh
        agent = svc.create_agent(
            CreateAgentRequest(
                name="Live Smoke Pure Chat",
                cwd=str(REPO_ROOT),
                model=DEFAULT_MODEL,
                exclude_default_components=True,
                system_prompt=(
                    "You are a terse verification assistant. "
                    "Reply ONLY with the exact token requested, nothing else."
                ),
                tools=[],
                inherit_mcp=False,
                created_by=Origin.HUMAN,
            )
        )
        assert agent.model == DEFAULT_MODEL

        # Turn 1
        r1 = await svc.send_message(
            agent.agent_id,
            SendMessageRequest(
                prompt="Reply with exact token: AGY_LIVE_ONE",
                source=Origin.HUMAN,
                wait=True,
                timeout_sec=90.0,
            ),
        )
        assert r1.status == TurnStatus.COMPLETED
        assert "AGY_LIVE_ONE" in r1.turn.assistant_markdown
        sid = svc.get_agent_detail(agent.agent_id).conversation_id
        assert sid is not None

        # Turn 2 in SAME persistent session remembering Turn 1
        r2 = await svc.send_message(
            agent.agent_id,
            SendMessageRequest(
                prompt="Repeat the exact token you replied in the previous turn.",
                source=Origin.HUMAN,
                wait=True,
                timeout_sec=90.0,
            ),
        )
        assert r2.status == TurnStatus.COMPLETED
        assert "AGY_LIVE_ONE" in r2.turn.assistant_markdown
        assert svc.get_agent_detail(agent.agent_id).conversation_id == sid

        # 2. Restart AgentService -> verify session/resume + session/set_model on real agy 1.5.14
        await svc.shutdown_all_sessions()
        svc2 = AgentService(
            store=store,
            profile_store=profiles,
            event_bus=bus,
            global_gemini_dir=global_gemini,
            agy_bin=agy_bin,
            control_rpc_timeout_sec=30.0,
            cancel_grace_timeout_sec=5.0,
        )
        try:
            r3 = await svc2.send_message(
                agent.agent_id,
                SendMessageRequest(
                    prompt="Reply with exact token: AGY_LIVE_RESUMED",
                    source=Origin.CLI,
                    wait=True,
                    timeout_sec=90.0,
                ),
            )
            assert r3.status == TurnStatus.COMPLETED
            assert "AGY_LIVE_RESUMED" in r3.turn.assistant_markdown
            assert svc2.get_agent_detail(agent.agent_id).conversation_id == sid

            # 3. Verify CASE D_disabled_override against real repo .agents/mcp_config.json (ppwiki)
            if (global_gemini / "config" / "mcp_config.json").is_file() and ws_mcp_before:
                global_mcps = json.loads(
                    (global_gemini / "config" / "mcp_config.json").read_text(encoding="utf-8")
                ).get("mcpServers", {})
                if "codegraph" in global_mcps:
                    iso_ag = svc2.create_agent(
                        CreateAgentRequest(
                            name="Live Isolated MCP",
                            cwd=str(REPO_ROOT),
                            tools=[],
                            inherit_mcp=False,
                            catalog_refs=[
                                McpCatalogRef(name="codegraph", source=McpCatalogSource.GLOBAL)
                            ],
                            created_by=Origin.MCP,
                        )
                    )
                    iso_cfg = json.loads(
                        (
                            profiles.profile_dir(iso_ag.agent_id) / "config" / "mcp_config.json"
                        ).read_text(encoding="utf-8")
                    )["mcpServers"]
                    assert "codegraph" in iso_cfg
                    assert iso_cfg.get("ppwiki") == {"command": "/bin/false", "disabled": True}
                    await svc2.delete_agent(iso_ag.agent_id)

            await svc2.delete_agent(agent.agent_id)
            assert not profiles.profile_dir(agent.agent_id).exists()
        finally:
            await svc2.shutdown_all_sessions()
    finally:
        await svc.shutdown_all_sessions()

    # Strict zero pollution proof on real ~/.gemini/config/ and repo .agents/mcp_config.json
    assert _snapshot_dir(global_gemini / "config") == global_cfg_before
    if ws_mcp_before is not None:
        assert ws_mcp_path.read_bytes() == ws_mcp_before
