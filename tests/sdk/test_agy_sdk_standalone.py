"""Standalone pure-stdlib tests for `libs/agy_sdk`."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from agy_sdk import (
    BUILTIN_TOOLS,
    CALLBACK_EVENTS,
    DEFAULT_MODEL,
    AgyAgent,
    AgyAgentConfig,
    AgySdkError,
    AgyValidationError,
    CallbackManager,
    ModelCatalog,
    ProfileStore,
    StateOwner,
    TurnResult,
    UsageClient,
    discover_mcp_catalog,
    parse_acp_update,
    parse_agy_usage_output,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SDK_SRC_DIR = REPO_ROOT / "libs" / "agy_sdk" / "src"
FAKE_ACP_SCRIPT = REPO_ROOT / "tests" / "helpers" / "fake_acp.py"

SAMPLE_USAGE_OUTPUT = (
    "\x1b[1mQuota:\x1b[0m\n"
    "Gemini Models          Weekly Limit Remaining     66%   2026-11-29 07:08 EST\n"
    "Gemini Models          Five Hour Limit Remaining  78%   2026-11-23 09:21 EST\n"
    "Claude and GPT models  Weekly Limit Remaining     48%   2026-11-30 00:19 EST\n"
    "Claude and GPT models  Five Hour Limit Remaining   0%   2026-11-23 13:35 EST\n"
)


def _fake_acp_cmd() -> tuple[str, ...]:
    return (sys.executable, "-u", str(FAKE_ACP_SCRIPT))


def test_isolated_stdlib_only_import_and_zero_side_effect_init(tmp_path: Path) -> None:
    """`python -I` with ONLY `libs/agy_sdk/src` (zero site-packages) imports & inits cleanly."""
    proj = tmp_path / "proj"
    proj.mkdir()
    profiles_dir = tmp_path / "lazy_profiles"

    probe_code = f"""
import sys
sys.path = [p for p in sys.path if "site-packages" not in p and "dist-packages" not in p]
sys.path.insert(0, {str(SDK_SRC_DIR)!r})

import agy_sdk
from pathlib import Path

forbidden = ("agy_hub", "fastapi", "uvicorn", "httpx", "pydantic", "sqlite3", "mcp")
loaded = [m for m in forbidden if m in sys.modules]
assert not loaded, f"Forbidden modules imported by agy_sdk: {{loaded}}"

cfg = agy_sdk.AgyAgentConfig(
    cwd=Path({str(proj)!r}),
    profiles_dir=Path({str(profiles_dir)!r}),
    global_gemini_dir=Path({str(tmp_path / 'gemini')!r}),
)
agent = agy_sdk.AgyAgent(cfg)
assert not Path({str(profiles_dir)!r}).exists(), "__init__ must not write profiles_dir"
assert not agent.is_alive, "__init__ must not spawn subprocess"
assert agent._bg_thread is None, "__init__ must not start background thread"
assert len(agy_sdk.BUILTIN_TOOLS) == 14
assert len(agy_sdk.CALLBACK_EVENTS) == 10
print("ISOLATED_STDLIB_OK")
"""
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path)}
    proc = subprocess.run(
        [sys.executable, "-I", "-c", probe_code],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Isolated import failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    )
    assert "ISOLATED_STDLIB_OK" in proc.stdout
    assert not profiles_dir.exists()


def test_parse_acp_update_and_catalog_profile_isolation(tmp_path: Path) -> None:
    """Single-source parse_acp_update + pure-stdlib catalog/profile sanity."""
    th = parse_acp_update(
        {"update": {"sessionUpdate": "agent_thought_chunk", "content": {"text": "plan step"}}}
    )
    assert th is not None and th.kind == "thought_delta" and th.text == "plan step"

    msg = parse_acp_update(
        {
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": [{"text": "hello "}, {"text": "world"}],
            }
        }
    )
    assert msg is not None and msg.kind == "message_delta" and msg.text == "hello world"

    tc = parse_acp_update(
        {
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc_1",
                "title": "read_file",
                "status": "in_progress",
                "rawInput": {"path": "README.md"},
            }
        }
    )
    assert tc is not None and tc.kind == "tool_call" and tc.tool_status == "running"
    assert "README.md" in tc.tool_args

    tcu = parse_acp_update(
        {
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc_1",
                "status": "completed",
                "rawOutput": "ok",
            }
        }
    )
    assert tcu is not None and tcu.kind == "tool_call_update" and tcu.tool_status == "ok"

    tcu_content = parse_acp_update(
        {
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc_2",
                "status": "completed",
                "content": [{"text": "fallback "}, {"text": "output"}],
            }
        }
    )
    assert (
        tcu_content is not None
        and tcu_content.kind == "tool_call_update"
        and tcu_content.tool_status == "ok"
        and tcu_content.tool_output == "fallback output"
    )

    u = parse_acp_update(
        {"update": {"sessionUpdate": "usage_update", "used": 250, "size": 200000}}
    )
    assert (
        u is not None
        and u.kind == "usage_update"
        and u.input_tokens == 250
        and u.token_limit == 200000
    )

    empty_msg = {"update": {"sessionUpdate": "agent_message_chunk", "content": {"text": ""}}}
    assert parse_acp_update(empty_msg) is None
    assert parse_acp_update({"update": {"sessionUpdate": "unknown_kind"}}) is None

    # ProfileStore & discover_mcp_catalog pure-stdlib check (.git bounds upward walk)
    gemini = tmp_path / "gemini"
    (gemini / "config").mkdir(parents=True)
    (gemini / "config" / "mcp_config.json").write_text(
        '{"mcpServers":{"g1":{"command":"g1","env":{"TOK":"secret"}}}}', encoding="utf-8"
    )
    proj = tmp_path / "proj"
    (proj / ".git").mkdir(parents=True)
    cat = discover_mcp_catalog(gemini, proj)
    assert len(cat.items) == 1 and cat.items[0].name == "g1" and cat.items[0].env_keys == ("TOK",)

    ps = ProfileStore(tmp_path / "profiles", gemini)
    prof = ps.build_profile(
        agent_id="sdk_test_1",
        name="SDK Test",
        cwd=proj,
        system_prompt="Be concise.",
        exclude_default_components=True,
        tools=("read_file",),
        inherit_mcp=False,
        catalog_refs=(),
        mcp_servers=(),
    )
    assert (prof / "config" / "agents" / "sdk_test_1.md").is_file()
    ps.remove_profile("sdk_test_1")
    assert not prof.exists()

    with pytest.raises(AgyValidationError) as exc_info:
        ModelCatalog("agy")  # ensures constructible
        ps.build_profile(
            agent_id="sdk_bad",
            name="Bad",
            cwd=proj,
            system_prompt="",
            exclude_default_components=True,
            tools=("nonexistent_tool",),
            inherit_mcp=False,
            catalog_refs=(),
            mcp_servers=(),
        )
    assert exc_info.value.code == "INVALID_TOOL"
    assert len(BUILTIN_TOOLS) == 14


def test_usage_parser_ttl_single_flight_and_fail_loud() -> None:
    """UsageClient parses real agy /usage output, single-flights under lock, and fails loud."""
    buckets, raw_lines = parse_agy_usage_output(SAMPLE_USAGE_OUTPUT)
    assert len(raw_lines) == 5
    assert len(buckets) == 2
    assert buckets[0].group == "Gemini Models"
    assert buckets[0].short_label == "Gemini 5h"
    assert buckets[0].window_5h is not None and buckets[0].window_5h.remaining_pct == 78
    assert buckets[0].window_5h.depleted is False
    assert buckets[0].window_weekly is not None and buckets[0].window_weekly.remaining_pct == 66
    assert buckets[1].group == "Claude and GPT models"
    assert buckets[1].window_5h is not None and buckets[1].window_5h.remaining_pct == 0
    assert buckets[1].window_5h.depleted is True

    # Non-TTY piped `agy 1.5.14 -p "/usage"` separates columns with single `\t` TSV tabs
    tsv_output = (
        "Gemini Models\tWeekly Limit Remaining\t60%\t2026-11-29T12:08:29Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t84%\t2026-11-23T19:21:21Z\n"
        "Claude and GPT models\tWeekly Limit Remaining\t48%\t2026-11-30T05:19:15Z\n"
        "Claude and GPT models\tFive Hour Limit Remaining\t100%\t2026-11-23T21:42:43Z\n"
    )
    tsv_buckets, tsv_lines = parse_agy_usage_output(tsv_output)
    assert len(tsv_lines) == 4
    assert len(tsv_buckets) == 2
    assert tsv_buckets[0].group == "Gemini Models"
    assert tsv_buckets[0].window_weekly is not None
    assert tsv_buckets[0].window_weekly.remaining_pct == 60
    assert tsv_buckets[0].window_weekly.resets_at == "2026-11-29T12:08:29Z"
    assert tsv_buckets[0].window_5h is not None and tsv_buckets[0].window_5h.remaining_pct == 84
    assert tsv_buckets[1].group == "Claude and GPT models"
    assert tsv_buckets[1].window_5h is not None and tsv_buckets[1].window_5h.remaining_pct == 100

    # Single-flight + TTL cache test (zero sleeps; controlled via threading.Event + virtual clock)
    now_box = [100.0]
    calls = 0
    entered = threading.Event()
    release = threading.Event()

    def _sf_runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        entered.set()
        release.wait(timeout=5.0)
        return subprocess.CompletedProcess(list(cmd), 0, stdout=SAMPLE_USAGE_OUTPUT, stderr="")

    client = UsageClient(
        "agy",
        cache_ttl_sec=60.0,
        command_timeout_sec=45.0,
        clock=lambda: now_box[0],
        runner=_sf_runner,
    )
    results: list[Any] = []

    def _worker() -> None:
        results.append(client.get_usage())

    t1 = threading.Thread(target=_worker)
    t1.start()
    assert entered.wait(timeout=5.0)
    t2 = threading.Thread(target=_worker)
    t2.start()
    release.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert calls == 1
    assert len(results) == 2
    assert sorted(r.cached for r in results) == [False, True]

    # Force refresh bypasses TTL; advancing clock past TTL refreshes
    refreshed = client.get_usage(force_refresh=True)
    assert calls == 2 and refreshed.cached is False
    now_box[0] += 61.0
    expired = client.get_usage()
    assert calls == 3 and expired.cached is False

    # Fail-loud cases (NO fake 100% fallback!)
    def _timeout_runner(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(list(cmd), timeout)

    with pytest.raises(AgySdkError) as err_timeout:
        UsageClient("agy", runner=_timeout_runner).get_usage()
    assert err_timeout.value.code == "USAGE_QUERY_TIMEOUT"

    def _exit_fail_runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(cmd), 1, stdout="", stderr="not logged in")

    with pytest.raises(AgySdkError) as err_exit:
        UsageClient("agy", runner=_exit_fail_runner).get_usage()
    assert err_exit.value.code == "USAGE_QUERY_FAILED"

    def _empty_runner(cmd: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(cmd), 0, stdout="Quota:\n(no rows)\n", stderr="")

    with pytest.raises(AgySdkError) as err_parse:
        UsageClient("agy", runner=_empty_runner).get_usage()
    assert err_parse.value.code == "USAGE_PARSE_FAILED"


async def test_agy_agent_async_callbacks_state_owner_sessions_and_cancel(tmp_path: Path) -> None:
    """Async AgyAgent: callback isolation, StateOwner, AGENT_BUSY, cancel & sessions."""
    proj = tmp_path / "proj"
    (proj / ".git").mkdir(parents=True)
    gemini = tmp_path / "gemini"
    (gemini / "config").mkdir(parents=True)

    cb = CallbackManager()
    seen_events: list[str] = []

    def _broken_listener(_payload: dict[str, Any]) -> None:
        raise RuntimeError("listener exploded")

    for ev_name in CALLBACK_EVENTS:
        cb.subscribe(ev_name, _broken_listener)
        cb.subscribe(ev_name, lambda _p, name=ev_name: seen_events.append(name))

    owner_log: list[tuple[str, Any]] = []

    class _RecorderOwner:
        def on_turn_started(self, *, agent_id: str, session_id: str | None, prompt: str) -> None:
            owner_log.append(("started", (agent_id, session_id, prompt)))

        def on_event(self, event_name: str, payload: dict[str, Any]) -> None:
            owner_log.append(("event", event_name))

        def on_turn_finished(self, *, agent_id: str, result: TurnResult) -> None:
            owner_log.append(("finished", (agent_id, result.status, result.text)))

    owner = _RecorderOwner()
    assert isinstance(owner, StateOwner)

    cfg = AgyAgentConfig(
        cwd=proj,
        agent_id="sdk_async_1",
        model=DEFAULT_MODEL,
        tools=("read_file",),
        profiles_dir=tmp_path / "profiles",
        global_gemini_dir=gemini,
        command_override=_fake_acp_cmd(),
    )

    async with AgyAgent(cfg, callbacks=cb, state_owner=owner) as agent:
        # Calling sync API inside running asyncio loop MUST fail loud
        with pytest.raises(AgySdkError) as loop_err:
            agent.send_sync("forbidden in async loop")
        assert loop_err.value.code == "SYNC_CALL_IN_ASYNC_LOOP"

        # 1. Normal [TOOL] turn -> streaming callbacks + StateOwner lifecycle
        r1 = await agent.send("[TOOL] sdk check")
        assert r1.status == "completed"
        assert "echo: [TOOL] sdk check" in r1.text
        assert r1.thinking and "Thinking about: [TOOL] sdk check" in r1.thinking[0]
        assert len(r1.tool_calls) == 1 and r1.tool_calls[0].tool_name == "read_file"
        assert r1.tool_calls[0].status == "ok"
        assert r1.usage.input == 60 and r1.usage.limit == 200000
        assert "on_turn_start" in seen_events
        assert "on_thought_delta" in seen_events
        assert "on_tool_call" in seen_events
        assert "on_tool_update" in seen_events
        assert "on_text_delta" in seen_events
        assert "on_usage" in seen_events
        assert "on_turn_complete" in seen_events
        assert owner_log[0][0] == "started"
        assert owner_log[-1][0] == "finished"
        assert owner_log[-1][1][1] == "completed"

        first_sid = agent.session_id
        assert first_sid is not None

        # 2. Concurrent send fails closed AGENT_BUSY; cancel settles [HOLD] turn
        hold_ready = asyncio.Event()

        def _watch_hold(name: str, _payload: dict[str, Any]) -> None:
            if name == "on_tool_call":
                hold_ready.set()

        hold_task = asyncio.create_task(agent.send("[HOLD] block", on_event=_watch_hold))
        await asyncio.wait_for(hold_ready.wait(), timeout=5.0)

        with pytest.raises(AgySdkError) as busy_err:
            await agent.send("concurrent blocked")
        assert busy_err.value.code == "AGENT_BUSY"

        assert await agent.cancel() is True
        r_hold = await asyncio.wait_for(hold_task, timeout=5.0)
        assert r_hold.status == "cancelled"
        assert "on_turn_cancelled" in seen_events

        # 3. Model switch + new_session + resume_session
        await agent.set_model("claude-opus-5-5-high")
        second_sid = await agent.new_session()
        assert second_sid != first_sid
        r_new = await agent.send("fresh session")
        assert r_new.status == "completed"
        assert "claude-opus-5-5-high" in r_new.text
        assert "turn=1" in r_new.text

        resumed = await agent.resume_session(first_sid)
        assert resumed == first_sid

        # 4. Crash recovery: returns TurnResult(status="error") & evicts broken subprocess
        r_crash = await agent.send("[CRASH] boom")
        assert r_crash.status == "error"
        assert r_crash.error_code == "ACP_PROCESS_EXITED"
        assert "on_error" in seen_events
        assert not agent.is_alive

        # Next turn automatically respawns and resumes cleanly
        r_recover = await agent.send("recovered")
        assert r_recover.status == "completed"
        assert "recovered" in r_recover.text


def test_agy_agent_sync_persistent_loop_cancel_and_clean_join(tmp_path: Path) -> None:
    """Sync API runs on ONE lazy daemon thread loop across calls and joins cleanly on close_sync."""
    proj = tmp_path / "proj_sync"
    (proj / ".git").mkdir(parents=True)
    gemini = tmp_path / "gemini_sync"
    (gemini / "config").mkdir(parents=True)

    cfg = AgyAgentConfig(
        cwd=proj,
        agent_id="sdk_sync_1",
        model=DEFAULT_MODEL,
        tools=("read_file",),
        global_gemini_dir=gemini,
        command_override=_fake_acp_cmd(),
    )

    bg_thread: threading.Thread | None = None
    temp_dir: Path | None = None
    acp_pid: int | None = None

    with AgyAgent(cfg) as agent:
        assert agent._bg_thread is None
        r1 = agent.send_sync("sync turn one")
        assert r1.status == "completed"
        assert "turn=1" in r1.text

        bg_thread = agent._bg_thread
        temp_dir = agent._owned_temp_profiles_dir
        assert bg_thread is not None and bg_thread.is_alive()
        assert temp_dir is not None and temp_dir.is_dir()
        assert agent._client is not None
        acp_pid = agent._client.pid

        # Second call + set_model_sync reuse the EXACT same background thread & ACP subprocess!
        agent.set_model_sync("claude-sonnet-5-5-high")
        r2 = agent.send_sync("sync turn two")
        assert r2.status == "completed"
        assert "claude-sonnet-5-5-high" in r2.text
        assert "turn=2" in r2.text
        assert agent._bg_thread is bg_thread
        assert agent._client is not None and agent._client.pid == acp_pid

        # Cancel from another thread while send_sync("[HOLD]") is active
        hold_started = threading.Event()
        hold_out: list[TurnResult] = []

        def _on_hold_event(name: str, _p: dict[str, Any]) -> None:
            if name == "on_tool_call":
                hold_started.set()

        def _hold_worker() -> None:
            hold_out.append(agent.send_sync("[HOLD] sync cancel", on_event=_on_hold_event))

        wt = threading.Thread(target=_hold_worker)
        wt.start()
        assert hold_started.wait(timeout=5.0)
        assert agent.cancel_sync() is True
        wt.join(timeout=5.0)
        assert len(hold_out) == 1 and hold_out[0].status == "cancelled"

        # new_session_sync & resume_session_sync on same persistent loop
        orig_sid = agent.session_id
        assert orig_sid is not None
        new_sid = agent.new_session_sync()
        assert new_sid != orig_sid
        assert agent.resume_session_sync(orig_sid) == orig_sid

    # close_sync() MUST have stopped & joined daemon thread, reaped ACP PID, and removed temp dir
    assert bg_thread is not None and not bg_thread.is_alive()
    assert temp_dir is not None and not temp_dir.exists()
    if acp_pid is not None:
        with pytest.raises(ProcessLookupError):
            os.kill(acp_pid, 0)
