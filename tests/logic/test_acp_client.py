"""Real stdio pipe tests for AcpClient (against fake_acp.py) and HubClient error handling."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from agy_hub.logic.hub_client import HubClient
from agy_hub.logic.models import HubError
from agy_sdk.acp_client import AcpClient
from agy_sdk.errors import (
    AcpProcessExitedError,
    AcpRpcError,
    AcpTimeoutError,
)

FAKE_ACP_SCRIPT = Path(__file__).resolve().parents[1] / "helpers" / "fake_acp.py"


def _fake_acp_cmd(*extra: str) -> list[str]:
    return [sys.executable, "-u", str(FAKE_ACP_SCRIPT), *extra]


async def test_acp_client_full_lifecycle_streaming_cancel_and_resume(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    client = AcpClient(
        agy_bin="agy",
        profile_dir=profile_dir,
        agent_id="agt_test",
        custom_agent=None,
        control_rpc_timeout_sec=5.0,
        command_override=_fake_acp_cmd(),
    )
    await client.start()
    try:
        init = await client.initialize()
        assert init["protocolVersion"] == 1

        sid = await client.session_new(cwd=str(tmp_path))
        await client.session_set_model(session_id=sid, model_id="claude-opus-5-5-high")

        updates: list[dict[str, Any]] = []
        res1 = await client.session_prompt(
            session_id=sid,
            prompt_text="[TOOL] hello world",
            on_update=lambda u: updates.append(u),
        )
        assert res1.stop_reason == "end_turn"
        kinds = [u["update"]["sessionUpdate"] for u in updates]
        assert "agent_thought_chunk" in kinds
        assert "tool_call" in kinds
        assert "tool_call_update" in kinds
        assert "agent_message_chunk" in kinds
        assert "usage_update" in kinds

        # Cancel a held turn cleanly via session/cancel (zero sleeps: wait on tool_call event)
        hold_ready = asyncio.Event()

        def on_hold_update(params: dict[str, Any]) -> None:
            if params.get("update", {}).get("sessionUpdate") == "tool_call":
                hold_ready.set()

        hold_task = asyncio.create_task(
            client.session_prompt(
                session_id=sid,
                prompt_text="[HOLD] wait here",
                on_update=on_hold_update,
            )
        )
        await asyncio.wait_for(hold_ready.wait(), timeout=5.0)
        await client.session_cancel(session_id=sid)
        hold_res = await asyncio.wait_for(hold_task, timeout=5.0)
        assert hold_res.stop_reason == "cancelled"

        # Same session continues seamlessly after cancel
        res2 = await client.session_prompt(session_id=sid, prompt_text="after cancel")
        assert res2.stop_reason == "end_turn"
    finally:
        await client.close()

    # Restart a fresh AcpClient subprocess -> session/resume restores the exact persisted session
    client2 = AcpClient(
        agy_bin="agy",
        profile_dir=profile_dir,
        agent_id="agt_test",
        custom_agent=None,
        control_rpc_timeout_sec=5.0,
        command_override=_fake_acp_cmd(),
    )
    await client2.start()
    try:
        await client2.initialize()
        resumed = await client2.session_resume(session_id=sid, cwd=str(tmp_path))
        assert resumed == sid
        await client2.session_set_model(session_id=resumed, model_id="gemini-4-neon-xhigh")
        # Mark session unresumable for next restart
        res3 = await client2.session_prompt(session_id=resumed, prompt_text="[RESUME_FAIL] mark")
        assert res3.stop_reason == "end_turn"
    finally:
        await client2.close()

    # Third subprocess -> session/resume must fail loudly with AcpRpcError
    client3 = AcpClient(
        agy_bin="agy",
        profile_dir=profile_dir,
        agent_id="agt_test",
        custom_agent=None,
        control_rpc_timeout_sec=5.0,
        command_override=_fake_acp_cmd(),
    )
    await client3.start()
    try:
        await client3.initialize()
        with pytest.raises(AcpRpcError) as rpc_exc:
            await client3.session_resume(session_id=sid, cwd=str(tmp_path))
        assert rpc_exc.value.rpc_code == -32001
        assert rpc_exc.value.code == "ACP_RPC_ERROR"
    finally:
        await client3.close()


async def test_acp_control_timeout_split_permission_and_crash(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile_to"
    profile_dir.mkdir()

    # 1. Control RPC obeys bounded control_rpc_timeout_sec
    hanging = AcpClient(
        agy_bin="agy",
        profile_dir=profile_dir,
        agent_id="agt_hang",
        custom_agent=None,
        control_rpc_timeout_sec=0.1,
        command_override=_fake_acp_cmd("--hang-method", "session/new"),
    )
    await hanging.start()
    try:
        await hanging.initialize()
        with pytest.raises(AcpTimeoutError):
            await hanging.session_new(cwd=str(tmp_path))
    finally:
        await hanging.close()

    # 2. session/prompt does NOT apply control_rpc_timeout_sec even when set to 0.0001s
    client = AcpClient(
        agy_bin="agy",
        profile_dir=profile_dir,
        agent_id="agt_prompt",
        custom_agent=None,
        control_rpc_timeout_sec=5.0,
        command_override=_fake_acp_cmd(),
    )
    await client.start()
    try:
        await client.initialize()
        sid = await client.session_new(cwd=str(tmp_path))
        # Shrink control timeout below a single IPC round-trip; prompt MUST still succeed
        client._control_rpc_timeout_sec = 0.0001
        chunks: list[str] = []

        def on_upd(params: dict[str, Any]) -> None:
            upd = params.get("update", {})
            if upd.get("sessionUpdate") == "agent_message_chunk":
                chunks.append(str(upd.get("content", {}).get("text", "")))

        res = await client.session_prompt(
            session_id=sid,
            prompt_text="[PERMISSION]",
            on_update=on_upd,
        )
        assert res.stop_reason == "end_turn"
        assert "".join(chunks) == "permission=allow_once"

        # 3. Subprocess crash mid-turn immediately fails pending prompt with stderr tail
        with pytest.raises(AcpProcessExitedError) as crash_exc:
            await client.session_prompt(session_id=sid, prompt_text="[CRASH]")
        assert crash_exc.value.returncode == 2
        assert "simulated fatal crash" in crash_exc.value.stderr_tail
    finally:
        await client.close()


async def test_hub_client_unreachable_and_error_envelope_parsing() -> None:
    def _fail_connect(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async with HubClient(
        "http://127.0.0.1:4319",
        transport=httpx.MockTransport(_fail_connect),
    ) as client:
        with pytest.raises(HubError) as exc_info:
            await client.health()
        assert exc_info.value.code == "HUB_UNREACHABLE"
        assert "agy-agent daemon" in exc_info.value.message

    def _error_envelope(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "error": {
                    "code": "AGENT_CLOSED",
                    "message": "Agent is closed; reopen first",
                    "details": {"agent_id": "agt_1"},
                }
            },
        )

    async with HubClient(
        "http://127.0.0.1:4319",
        transport=httpx.MockTransport(_error_envelope),
    ) as client:
        with pytest.raises(HubError) as exc_info:
            await client.send_message("agt_1", {"prompt": "hi", "timeout_sec": None})
        assert exc_info.value.code == "AGENT_CLOSED"
        assert exc_info.value.status_code == 409
        assert exc_info.value.details == {"agent_id": "agt_1"}


def test_acp_client_build_argv_custom_agent_flag(tmp_path: Path) -> None:
    prof = tmp_path / "profile_arg"
    default_client = AcpClient(
        agy_bin="agy",
        profile_dir=prof,
        agent_id="agt_mode",
        custom_agent=None,
    )
    assert default_client.custom_agent is None
    assert default_client.build_argv() == [
        "agy",
        "acp",
        "--stdio",
        "--gemini-dir",
        str(prof),
        "--dangerously-skip-permissions",
    ]
    assert "--agent" not in default_client.build_argv()

    custom_client = AcpClient(
        agy_bin="agy",
        profile_dir=prof,
        agent_id="agt_mode",
        custom_agent="foo",
    )
    assert custom_client.custom_agent == "foo"
    assert custom_client.build_argv() == [
        "agy",
        "acp",
        "--stdio",
        "--gemini-dir",
        str(prof),
        "--dangerously-skip-permissions",
        "--agent",
        "foo",
    ]
