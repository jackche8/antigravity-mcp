"""Standalone pure-stdlib tests for `libs/agy_sdk`."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from agy_sdk import (
    CALLBACK_EVENTS,
    DEFAULT_MODEL,
    MAX_SYSTEM_PROMPT_BYTES,
    AcpClient,
    AcpUpdateEvent,
    AgyAgent,
    AgyAgentConfig,
    AgyRuntimeClient,
    AgySdkError,
    AgyValidationError,
    CallbackManager,
    McpCatalogRef,
    McpCatalogSource,
    McpServerConfig,
    McpTransport,
    ModelCatalog,
    ProfileStore,
    StateOwner,
    SystemPromptMode,
    TokenUsageSnapshot,
    TurnResult,
    UsageClient,
    apply_usage_snapshot,
    discover_mcp_catalog,
    is_self_hub_mcp_server,
    normalize_mcp_servers_payload,
    normalize_version_string,
    parse_acp_update,
    parse_agy_usage_output,
    parse_agy_version_output,
    parse_mcp_servers_json,
    read_updater_state,
    resolve_agent_mcp_mounts,
    resolve_agy_executable,
    resolve_mcp_server_names,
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
assert agy_sdk.MAX_SYSTEM_PROMPT_BYTES == 24_000
assert not hasattr(agy_sdk, "BUILTIN_TOOLS") and not hasattr(agy_sdk, "TOOL_PROFILES")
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
        cwd=proj,
        system_prompt="Be concise.",
        inherit_mcp=False,
        catalog_refs=(),
        mcp_servers=(),
    )
    assert (prof / "GEMINI.md").read_text(encoding="utf-8") == "Be concise."
    custom_md = prof / "config" / "agents" / "sdk_test_1.md"
    assert custom_md.is_file()
    custom_text = custom_md.read_text(encoding="utf-8")
    assert "excludeDefaultComponents: true\n" in custom_text
    assert custom_text.endswith("---\nBe concise.\n")
    ps.remove_profile("sdk_test_1")
    assert not prof.exists()

    with pytest.raises(AgyValidationError) as exc_info:
        ModelCatalog("agy")  # ensures constructible
        ps.build_profile(
            agent_id="sdk_bad",
            cwd=proj,
            system_prompt="x" * (MAX_SYSTEM_PROMPT_BYTES + 1),
            inherit_mcp=False,
            catalog_refs=(),
            mcp_servers=(),
        )
    assert exc_info.value.code == "SYSTEM_PROMPT_TOO_LARGE"
    assert not ps.profile_dir("sdk_bad").exists()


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


def test_sdk_anti_recursion_gemini_settings_and_mcp_json_normalization(tmp_path: Path) -> None:
    """Verify 3-layer anti-recursion, 5-file discovery, and standard mcpServers normalization."""
    # 1. is_self_hub_mcp_server exact detection rules (names, direct paths/tokens, ordered pairs)
    assert is_self_hub_mcp_server("agy-hub") is True
    assert is_self_hub_mcp_server("AGY_HUB") is True
    assert is_self_hub_mcp_server("agy mcp") is True
    assert is_self_hub_mcp_server("antigravity-agent-hub") is True
    assert is_self_hub_mcp_server("renamed", "/usr/local/bin/agy-mcp", ()) is True
    assert is_self_hub_mcp_server("renamed", "python", ("-m", "agy_hub.mcp_bridge")) is True
    assert (
        is_self_hub_mcp_server("renamed", "python", ("src/agy_hub/mcp_bridge/server.py",))
        is True
    )
    assert (
        is_self_hub_mcp_server("renamed", "python", ("src\\agy_hub\\mcp_bridge\\server.py",))
        is True
    )
    assert (
        is_self_hub_mcp_server("renamed", "uv", ("--directory", "/repo", "run", "agy-agent", "mcp"))
        is True
    )
    assert is_self_hub_mcp_server("renamed", "python", ("-m", "agy_hub.cli", "mcp")) is True
    # Must NOT false-positive on normal tools or non-mcp agy-agent subcommands
    assert is_self_hub_mcp_server("ppwiki", "ppwiki", ("serve",)) is False
    assert is_self_hub_mcp_server("waiter", "agy-agent", ("wait", "agt_1")) is False
    assert is_self_hub_mcp_server("daemonizer", "agy-agent", ("daemon",)) is False

    # 2. 5-file discovery (incl. <cwd>/.gemini/settings.json & ~/.gemini/settings.json)
    gemini = tmp_path / "gemini"
    (gemini / "config").mkdir(parents=True)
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
    # Global settings.json adds gemini_global while config/mcp_config.json wins for codegraph
    (gemini / "settings.json").write_text(
        json.dumps(
            {
                "theme": "Default",
                "mcpServers": {
                    "codegraph": {"command": "shadowed-global-codegraph"},
                    "gemini_global": {"url": "https://gem.global/mcp", "type": "streamable-http"},
                },
            }
        ),
        encoding="utf-8",
    )
    proj = tmp_path / "proj"
    (proj / ".git").mkdir(parents=True)
    (proj / ".agents").mkdir()
    (proj / ".agents" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "ppwiki": {"command": "ppwiki"},
                    "custom_self": {"command": "uv", "args": ["run", "agy-agent", "mcp"]},
                }
            }
        ),
        encoding="utf-8",
    )
    (proj / ".gemini").mkdir()
    (proj / ".gemini" / "settings.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "ppwiki": {"command": "shadowed-gemini-ppwiki"},
                    "gemini_proj": {"command": "gem-proj-bin", "args": ["--stdio"]},
                }
            }
        ),
        encoding="utf-8",
    )

    cat = discover_mcp_catalog(gemini, proj)
    assert cat.warnings == ()
    by_key = {(i.name, i.source): i for i in cat.items}
    assert by_key[("codegraph", McpCatalogSource.GLOBAL)].command == "codegraph"
    assert by_key[("gemini_global", McpCatalogSource.GLOBAL)].transport == McpTransport.HTTP
    assert by_key[("ppwiki", McpCatalogSource.PROJECT_AGY)].command == "ppwiki"
    assert by_key[("gemini_proj", McpCatalogSource.PROJECT_AGY)].command == "gem-proj-bin"
    assert by_key[("agy-hub", McpCatalogSource.GLOBAL)].blocked_reason == "RECURSIVE_MCP_FORBIDDEN"
    assert (
        by_key[("custom_self", McpCatalogSource.PROJECT_AGY)].blocked_reason
        == "RECURSIVE_MCP_FORBIDDEN"
    )
    assert by_key[("ppwiki", McpCatalogSource.PROJECT_AGY)].blocked_reason is None

    # Plain settings.json without mcpServers produces zero warnings
    plain_proj = tmp_path / "plain_proj"
    (plain_proj / ".git").mkdir(parents=True)
    (plain_proj / ".gemini").mkdir()
    (plain_proj / ".gemini" / "settings.json").write_text('{"theme": "Default"}', encoding="utf-8")
    assert discover_mcp_catalog(gemini, plain_proj).warnings == ()

    # 3. ProfileStore: inherit_mcp=True skips self-hub AND shadow-disables workspace self-hub
    ps = ProfileStore(tmp_path / "profiles", gemini)
    prof_inh = ps.build_profile(
        agent_id="sdk_inh_safe",
        cwd=proj,
        system_prompt="",
        inherit_mcp=True,
        catalog_refs=(),
        mcp_servers=(),
    )
    inh_data = json.loads((prof_inh / "config" / "mcp_config.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]
    assert "agy-hub" not in inh_data
    assert inh_data["custom_self"] == {"command": "/bin/false", "disabled": True}
    assert inh_data["codegraph"]["command"] == "codegraph"
    assert inh_data["gemini_global"]["url"] == "https://gem.global/mcp"
    assert inh_data["ppwiki"]["command"] == "ppwiki"
    assert inh_data["gemini_proj"]["command"] == "gem-proj-bin"

    # If inherit_mcp=True sees only self-hub servers -> nothing effective, self-hub still shadowed
    only_self_gem = tmp_path / "only_self_gem"
    (only_self_gem / "config").mkdir(parents=True)
    (only_self_gem / "config" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"agy-hub": {"command": "agy-mcp"}}}), encoding="utf-8"
    )
    only_self_proj = tmp_path / "only_self_proj"
    (only_self_proj / ".git").mkdir(parents=True)
    (only_self_proj / ".agents").mkdir()
    (only_self_proj / ".agents" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"agy-hub": {"command": "agy-mcp"}}}), encoding="utf-8"
    )
    ps_self = ProfileStore(tmp_path / "profiles_self", only_self_gem)
    prof_empty = ps_self.build_profile(
        agent_id="sdk_inh_empty",
        cwd=only_self_proj,
        system_prompt="",
        inherit_mcp=True,
        catalog_refs=(),
        mcp_servers=(),
    )
    assert json.loads((prof_empty / "config" / "mcp_config.json").read_text(encoding="utf-8")) == {
        "mcpServers": {"agy-hub": {"command": "/bin/false", "disabled": True}}
    }

    # Explicit catalog_refs / mcp_server_names / disabled mcp_servers fail closed BEFORE disk I/O
    with pytest.raises(AgyValidationError) as err_name:
        resolve_mcp_server_names(["custom_self"], gemini, proj)
    assert err_name.value.code == "RECURSIVE_MCP_FORBIDDEN"

    with pytest.raises(AgyValidationError) as err_ref:
        ps.build_profile(
            agent_id="sdk_forbid_ref",
            cwd=proj,
            system_prompt="",
            inherit_mcp=False,
            catalog_refs=(McpCatalogRef(name="custom_self", source=McpCatalogSource.PROJECT_AGY),),
            mcp_servers=(),
        )
    assert err_ref.value.code == "RECURSIVE_MCP_FORBIDDEN"
    assert not ps.profile_dir("sdk_forbid_ref").exists()

    with pytest.raises(AgyValidationError) as err_disabled_custom:
        ps.build_profile(
            agent_id="sdk_forbid_disabled",
            cwd=proj,
            system_prompt="",
            inherit_mcp=False,
            catalog_refs=(),
            mcp_servers=(
                McpServerConfig(
                    name="sneaky",
                    transport=McpTransport.STDIO,
                    command="agy-mcp",
                    enabled=False,
                ),
            ),
        )
    assert err_disabled_custom.value.code == "RECURSIVE_MCP_FORBIDDEN"
    assert not ps.profile_dir("sdk_forbid_disabled").exists()

    # 4. normalize_mcp_servers_payload & parse_mcp_servers_json (all formats + PATCH key omission)
    raw_jsonc = """
    {
      // standard mcpServers wrapper with serverUrl + disabled + omitted env/headers
      "mcpServers": {
        "stdio_a": {"command": "uvx", "args": ["tool-a"]},
        "http_b": {
          "serverUrl": "https://api.local/mcp",
          "type": "sse",
          "disabled": true,
          "headers": {}
        }
      }
    }
    """
    norm = normalize_mcp_servers_payload(raw_jsonc)
    assert norm == [
        {
            "name": "stdio_a",
            "transport": "stdio",
            "command": "uvx",
            "args": ["tool-a"],
            "enabled": True,
        },
        {
            "name": "http_b",
            "transport": "http",
            "url": "https://api.local/mcp",
            "enabled": False,
            "headers": {},
        },
    ]
    assert "env" not in norm[0]
    assert norm[1]["headers"] == {}

    parsed_cfgs = parse_mcp_servers_json({"flat_srv": {"command": "echo", "args": ["ok"]}})
    assert len(parsed_cfgs) == 1 and parsed_cfgs[0].name == "flat_srv"
    assert normalize_mcp_servers_payload({}) == []
    assert normalize_mcp_servers_payload({"mcpServers": {}}) == []

    for bad_input in ("", "   ", "{broken", 123, {"command": "missing_wrapper_name"}):
        with pytest.raises(AgyValidationError) as bad_exc:
            normalize_mcp_servers_payload(bad_input)
        assert bad_exc.value.code == "INVALID_MCP_CONFIG"


async def test_apply_usage_snapshot_and_agy_agent_compaction_drop(tmp_path: Path) -> None:
    """Single-source apply_usage_snapshot handles compaction drops & zero placeholders."""
    # 1. Pure rule unit matrix: positive drop overwrites, zero placeholder preserves counts
    prev_high = TokenUsageSnapshot(input=530_000, output=1_200, thinking=400, limit=1_048_576)
    ev_drop = parse_acp_update(
        {"update": {"sessionUpdate": "usage_update", "used": 53_700, "size": 1_048_576}}
    )
    assert ev_drop is not None
    after_drop = apply_usage_snapshot(prev_high, ev_drop)
    assert after_drop == TokenUsageSnapshot(input=53_700, output=0, thinking=0, limit=1_048_576)

    # All-zero placeholder preserves prior token counts while still updating limit
    ev_zero = parse_acp_update(
        {"update": {"sessionUpdate": "usage_update", "used": 0, "size": 2_097_152}}
    )
    assert ev_zero is not None
    after_zero = apply_usage_snapshot(after_drop, ev_zero)
    assert after_zero == TokenUsageSnapshot(input=53_700, output=0, thinking=0, limit=2_097_152)

    # Negative inputs are clamped >= 0 and positive breakdown overwrites cleanly
    ev_neg = parse_acp_update(
        {
            "update": {
                "sessionUpdate": "usage_update",
                "inputTokens": -10,
                "outputTokens": -5,
                "thoughtTokens": -1,
                "size": -99,
            }
        }
    )
    assert ev_neg is not None
    neg_tuple = (
        ev_neg.input_tokens,
        ev_neg.output_tokens,
        ev_neg.thinking_tokens,
        ev_neg.token_limit,
    )
    assert neg_tuple == (0, 0, 0, 0)
    assert apply_usage_snapshot(after_zero, ev_neg) == after_zero

    ev_breakdown = AcpUpdateEvent(
        kind="usage_update",
        input_tokens=60,
        output_tokens=30,
        thinking_tokens=10,
        token_limit=0,
    )
    assert apply_usage_snapshot(after_zero, ev_breakdown) == TokenUsageSnapshot(
        input=60, output=30, thinking=10, limit=2_097_152
    )

    # 2. Real AgyAgent subprocess: [USAGE_DROP] 530000 -> 53700 then [USAGE_ZERO] preserves 53700
    proj = tmp_path / "proj_usage"
    (proj / ".git").mkdir(parents=True)
    gemini = tmp_path / "gemini_usage"
    (gemini / "config").mkdir(parents=True)

    usage_events: list[TokenUsageSnapshot] = []

    def _on_event(name: str, payload: dict[str, Any]) -> None:
        if name == "on_usage":
            usage_events.append(payload["usage"])

    cfg = AgyAgentConfig(
        cwd=proj,
        agent_id="sdk_usage_drop",
        model=DEFAULT_MODEL,
        profiles_dir=tmp_path / "profiles",
        global_gemini_dir=gemini,
        command_override=_fake_acp_cmd(),
    )
    async with AgyAgent(cfg) as agent:
        r1 = await agent.send("[USAGE_DROP] trigger auto-compact", on_event=_on_event)
        assert r1.status == "completed"
        assert [u.input for u in usage_events] == [530_000, 53_700]
        assert r1.usage == TokenUsageSnapshot(input=53_700, output=0, thinking=0, limit=1_048_576)

        r2 = await agent.send("[USAGE_ZERO] placeholder only", on_event=_on_event)
        assert r2.status == "completed"
        assert r2.usage == TokenUsageSnapshot(input=53_700, output=0, thinking=0, limit=1_048_576)


async def test_acp_client_server_version_and_runtime_client(tmp_path: Path) -> None:
    """AcpClient captures server_version; AgyRuntimeClient probes live & runs updates."""
    # Single-source guard: ModelCatalog no longer owns permanent cached version
    assert not hasattr(ModelCatalog, "get_agy_version")

    # 1. AcpClient.initialize() captures agentInfo.version (boot-time version survives disk change)
    ver_file = tmp_path / "disk_version.txt"
    ver_file.write_text("v1.5.16\n", encoding="utf-8")
    prof_dir = tmp_path / "prof"
    prof_dir.mkdir()
    cmd_override = (
        sys.executable,
        "-u",
        str(FAKE_ACP_SCRIPT),
        "--version-file",
        str(ver_file),
    )

    client1 = AcpClient(
        agy_bin="agy",
        profile_dir=prof_dir,
        agent_id="ver_probe_1",
        custom_agent=None,
        control_rpc_timeout_sec=5.0,
        command_override=cmd_override,
    )
    try:
        assert client1.server_version is None
        await client1.start()
        await client1.initialize()
        assert client1.server_version == "1.5.16"
        ver_file.write_text("1.5.17\n", encoding="utf-8")
        assert client1.server_version == "1.5.16"
    finally:
        await client1.close()
    assert client1.server_version is None

    client2 = AcpClient(
        agy_bin="agy",
        profile_dir=prof_dir,
        agent_id="ver_probe_2",
        custom_agent=None,
        control_rpc_timeout_sec=5.0,
        command_override=cmd_override,
    )
    try:
        await client2.start()
        await client2.initialize()
        assert client2.server_version == "1.5.17"
    finally:
        await client2.close()

    # 2. Pure helpers + live non-cached get_disk_version + updater_state st_mtime fallback
    assert parse_agy_version_output("\x1b[32mv1.5.17\x1b[0m\nextra line") == "1.5.17"
    assert normalize_version_string("   \n  ") is None
    assert resolve_agy_executable("") is None

    gemini_dir = tmp_path / "gemini_rt"
    assert read_updater_state(None) is None
    assert read_updater_state(gemini_dir) is None
    updater_dir = gemini_dir / "antigravity-cli" / "updater"
    updater_dir.mkdir(parents=True)
    status_file = updater_dir / "update_status.json"
    status_file.write_text("{corrupt", encoding="utf-8")
    assert read_updater_state(gemini_dir) is None
    status_file.write_text("[]", encoding="utf-8")
    assert read_updater_state(gemini_dir) is None

    status_file.write_text(
        json.dumps({"success": True, "message": "Already on the latest version."}),
        encoding="utf-8",
    )
    st_mtime_fallback = read_updater_state(gemini_dir)
    assert st_mtime_fallback is not None
    assert st_mtime_fallback.success is True
    assert st_mtime_fallback.message == "Already on the latest version."
    assert st_mtime_fallback.updated_at is not None and st_mtime_fallback.updated_at.endswith("Z")

    status_file.write_text(
        json.dumps(
            {
                "success": False,
                "message": "rate limited",
                "updated_at": "2026-11-25T10:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    st_explicit = read_updater_state(gemini_dir)
    assert st_explicit is not None
    assert st_explicit.success is False
    assert st_explicit.updated_at == "2026-11-25T10:00:00Z"

    # Live version changes without permanent cache + sync run_update success/up-to-date/fail/timeout
    cur_ver = ["1.5.16"]
    update_mode = ["upgrade"]

    def _sync_runner(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        if "--version" in cmd:
            return subprocess.CompletedProcess(list(cmd), 0, stdout=f"{cur_ver[0]}\n", stderr="")
        if "update" in cmd:
            if update_mode[0] == "upgrade":
                cur_ver[0] = "1.5.17"
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout="Updated to 1.5.17\n", stderr=""
                )
            if update_mode[0] == "same":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout="Already latest\n", stderr=""
                )
            if update_mode[0] == "fail":
                return subprocess.CompletedProcess(list(cmd), 1, stdout="", stderr="network error")
            raise subprocess.TimeoutExpired(list(cmd), timeout)
        return subprocess.CompletedProcess(list(cmd), 1, stdout="", stderr="unexpected")

    rt_sync = AgyRuntimeClient(
        "agy",
        global_gemini_dir=gemini_dir,
        runner=_sync_runner,
        which=lambda _b: "/fake/bin/agy",
    )
    assert rt_sync.get_executable_path() == "/fake/bin/agy"
    assert rt_sync.get_disk_version() == "1.5.16"
    assert rt_sync.get_updater_state() == st_explicit

    res_up = rt_sync.run_update()
    assert res_up.previous_version == "1.5.16"
    assert res_up.current_version == "1.5.17"
    assert res_up.changed is True
    assert res_up.executable_path == "/fake/bin/agy"
    assert rt_sync.get_disk_version() == "1.5.17"

    update_mode[0] = "same"
    res_same = await rt_sync.run_update_async()
    assert res_same.changed is False and res_same.current_version == "1.5.17"

    update_mode[0] = "fail"
    with pytest.raises(AgySdkError) as err_fail:
        rt_sync.run_update()
    assert err_fail.value.code == "AGY_UPDATE_FAILED"

    update_mode[0] = "timeout"
    with pytest.raises(AgySdkError) as err_to:
        rt_sync.run_update(timeout_sec=3.0)
    assert err_to.value.code == "AGY_UPDATE_TIMEOUT"

    # 3. Real cancellable async subprocess path (run_update_async with default_command_runner)
    real_ver_file = tmp_path / "real_bin_ver.txt"
    real_ver_file.write_text("1.5.16\n", encoding="utf-8")
    mode_file = tmp_path / "real_bin_mode.txt"
    mode_file.write_text("upgrade\n", encoding="utf-8")
    port_file = tmp_path / "ready_port.txt"

    fake_agy_bin = tmp_path / "fake_agy.py"
    fake_agy_bin.write_text(
        f"#!{sys.executable}\n"
        "import os, socket, sys\n"
        "from pathlib import Path\n"
        f"ver_file = Path({str(real_ver_file)!r})\n"
        f"mode_file = Path({str(mode_file)!r})\n"
        f"port_file = Path({str(port_file)!r})\n"
        "arg = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "if arg == '--version':\n"
        "    print(ver_file.read_text(encoding='utf-8').strip())\n"
        "    sys.exit(0)\n"
        "if arg == 'update':\n"
        "    mode = mode_file.read_text(encoding='utf-8').strip()\n"
        "    if mode == 'upgrade':\n"
        "        ver_file.write_text('1.5.17\\n', encoding='utf-8')\n"
        "        print('upgraded')\n"
        "        sys.exit(0)\n"
        "    if mode == 'hold':\n"
        "        port = int(port_file.read_text(encoding='utf-8').strip())\n"
        "        with socket.create_connection(('127.0.0.1', port), timeout=5.0) as s:\n"
        "            s.sendall(f'{os.getpid()}\\n'.encode('utf-8'))\n"
        "            s.recv(1)\n"
        "        sys.exit(0)\n"
        "    sys.stderr.write('simulated failure\\n')\n"
        "    sys.exit(2)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    fake_agy_bin.chmod(0o755)
    assert resolve_agy_executable(str(fake_agy_bin)) == str(fake_agy_bin.resolve())

    rt_real = AgyRuntimeClient(
        str(fake_agy_bin),
        global_gemini_dir=gemini_dir,
        terminate_grace_sec=0.5,
    )
    async_res = await rt_real.run_update_async(timeout_sec=10.0)
    assert async_res.previous_version == "1.5.16"
    assert async_res.current_version == "1.5.17"
    assert async_res.changed is True

    # Event-driven cancellation proof (zero sleeps): child PID MUST be reaped on CancelledError
    mode_file.write_text("hold\n", encoding="utf-8")
    child_pids: list[int] = []
    started_ev = asyncio.Event()

    async def _on_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = await reader.readline()
        if line:
            child_pids.append(int(line.decode("utf-8").strip()))
            started_ev.set()
        try:
            await reader.read(1)
        finally:
            writer.close()

    server = await asyncio.start_server(_on_conn, "127.0.0.1", 0)
    try:
        sock = server.sockets[0]
        port_file.write_text(str(sock.getsockname()[1]), encoding="utf-8")

        task = asyncio.create_task(rt_real.run_update_async(timeout_sec=30.0))
        await asyncio.wait_for(started_ev.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(child_pids) == 1
        with pytest.raises(ProcessLookupError):
            os.kill(child_pids[0], 0)

        # Timeout path also reaps child subprocess cleanly & raises AGY_UPDATE_TIMEOUT
        child_pids.clear()
        started_ev.clear()
        with pytest.raises(AgySdkError) as async_to:
            await rt_real.run_update_async(timeout_sec=0.15)
        assert async_to.value.code == "AGY_UPDATE_TIMEOUT"
        if child_pids:
            with pytest.raises(ProcessLookupError):
                os.kill(child_pids[0], 0)
    finally:
        server.close()
        await server.wait_closed()


def test_resolve_agent_mcp_mounts_three_layer_precedence_and_agent_passthrough(
    tmp_path: Path,
) -> None:
    """Single-source 3-layer MCP resolution, disabled overrides, exemption & AgyAgent wiring."""
    gemini = tmp_path / "gemini"
    (gemini / "config").mkdir(parents=True)
    (gemini / "config" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "global_keep": {"command": "g-keep", "args": ["--ok"]},
                    "global_stop": {"command": "g-stop", "args": []},
                    "shared_srv": {"command": "shared-global", "args": []},
                }
            }
        ),
        encoding="utf-8",
    )

    proj = tmp_path / "proj"
    (proj / ".git").mkdir(parents=True)
    (proj / ".agents").mkdir()
    (proj / ".agents" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "ws_stop": {"command": "ws-stop-bin", "args": []},
                    "shared_srv": {"command": "shared-proj-agy", "args": ["--ws"]},
                }
            }
        ),
        encoding="utf-8",
    )

    # 1. Precedence: custom > catalog > inherited; high-precedence disabled removes lower layer;
    #    disabled_inherited_mcps filters ONLY inherited (does NOT override enabled catalog/custom).
    plan = resolve_agent_mcp_mounts(
        gemini,
        proj,
        inherit_mcp=True,
        catalog_refs=(
            # Duplicate-name multi-source converges by SOURCE_PRECEDENCE (project_agy > global)
            McpCatalogRef(name="shared_srv", source=McpCatalogSource.GLOBAL, enabled=True),
            McpCatalogRef(name="shared_srv", source=McpCatalogSource.PROJECT_AGY, enabled=True),
            # Disabled catalog ref overrides inherited ws_stop AND is exempt from missing check
            McpCatalogRef(name="ws_stop", source=McpCatalogSource.PROJECT_AGY, enabled=False),
            McpCatalogRef(name="vanished_ref", source=McpCatalogSource.GLOBAL, enabled=False),
        ),
        mcp_servers=(
            # High-precedence disabled custom overrides inherited global_keep
            McpServerConfig(
                name="global_keep",
                transport=McpTransport.STDIO,
                command="custom-disabled",
                enabled=False,
            ),
            McpServerConfig(
                name="custom_on",
                transport=McpTransport.HTTP,
                url="https://custom.local/mcp",
                enabled=True,
            ),
        ),
        # shared_srv listed in disabled_inherited_mcps MUST stay enabled via catalog layer!
        disabled_inherited_mcps=("global_stop", "shared_srv"),
        strict=True,
    )
    by_name = {m.name: m for m in plan.mounts}
    assert by_name["shared_srv"].source_kind == "catalog"
    assert by_name["shared_srv"].catalog_source == McpCatalogSource.PROJECT_AGY
    assert by_name["shared_srv"].enabled is True
    assert by_name["global_keep"].source_kind == "custom"
    assert by_name["global_keep"].enabled is False
    assert by_name["ws_stop"].source_kind == "catalog"
    assert by_name["ws_stop"].enabled is False
    assert by_name["global_stop"].source_kind == "inherited"
    assert by_name["global_stop"].enabled is False
    assert by_name["vanished_ref"].enabled is False
    assert by_name["vanished_ref"].missing_reason is not None

    assert set(plan.effective_servers.keys()) == {"shared_srv", "custom_on"}
    assert plan.effective_servers["shared_srv"].command == "shared-proj-agy"
    assert (
        {"global_keep", "ws_stop", "global_stop", "vanished_ref"}
        <= plan.explicitly_disabled_names
    )
    assert "shared_srv" not in plan.explicitly_disabled_names

    # 2. strict=True rejects enabled missing catalog ref AND disabled self-hub catalog ref
    with pytest.raises(AgyValidationError) as missing_err:
        resolve_agent_mcp_mounts(
            gemini,
            proj,
            inherit_mcp=False,
            catalog_refs=(
                McpCatalogRef(name="vanished_ref", source=McpCatalogSource.GLOBAL, enabled=True),
            ),
            mcp_servers=(),
            strict=True,
        )
    assert missing_err.value.code == "MCP_CATALOG_MISSING"

    with pytest.raises(AgyValidationError) as self_err:
        resolve_agent_mcp_mounts(
            gemini,
            proj,
            inherit_mcp=False,
            catalog_refs=(
                McpCatalogRef(name="agy-hub", source=McpCatalogSource.GLOBAL, enabled=False),
            ),
            mcp_servers=(),
            strict=True,
        )
    assert self_err.value.code == "RECURSIVE_MCP_FORBIDDEN"

    # 3. strict=False degrades deleted cwd & missing catalog ref cleanly without raising
    degraded = resolve_agent_mcp_mounts(
        gemini,
        tmp_path / "deleted_cwd",
        inherit_mcp=True,
        catalog_refs=(
            McpCatalogRef(name="vanished_ref", source=McpCatalogSource.GLOBAL, enabled=True),
        ),
        mcp_servers=(),
        strict=False,
    )
    assert degraded.warnings
    deg_map = {m.name: m for m in degraded.mounts}
    assert deg_map["global_keep"].enabled is True
    assert deg_map["vanished_ref"].server is None
    assert deg_map["vanished_ref"].missing_reason is not None
    assert "vanished_ref" not in degraded.effective_servers

    # 4. AgyAgentConfig.disabled_inherited_mcps forwards through AgyAgent._ensure_profile_dir
    cfg = AgyAgentConfig(
        cwd=proj,
        agent_id="sdk_disabled_inh",
        inherit_mcp=True,
        disabled_inherited_mcps=("ws_stop", "global_stop"),
        profiles_dir=tmp_path / "profiles",
        global_gemini_dir=gemini,
    )
    agent = AgyAgent(cfg)
    prof_dir = agent._ensure_profile_dir()
    mcp_data = json.loads((prof_dir / "config" / "mcp_config.json").read_text(encoding="utf-8"))[
        "mcpServers"
    ]
    assert mcp_data["global_keep"]["command"] == "g-keep"
    assert mcp_data["shared_srv"]["command"] == "shared-proj-agy"
    assert mcp_data["ws_stop"] == {"command": "/bin/false", "disabled": True}
    assert mcp_data["global_stop"] == {"command": "/bin/false", "disabled": True}


async def test_sdk_agent_replace_mode_keeps_agent_flag_across_respawn(tmp_path: Path) -> None:
    """AgyAgent in replace mode passes `--agent <id>` on initial start AND after close/respawn."""
    proj = tmp_path / "proj_rep"
    proj.mkdir()
    gemini = tmp_path / "gemini_rep"
    (gemini / "config").mkdir(parents=True)

    cfg = AgyAgentConfig(
        cwd=proj,
        agent_id="sdk_rep_1",
        system_prompt="Replace native prompt.",
        system_prompt_mode=SystemPromptMode.REPLACE,
        profiles_dir=tmp_path / "profiles_rep",
        global_gemini_dir=gemini,
        command_override=(sys.executable, "-u", str(FAKE_ACP_SCRIPT)),
    )
    agent = AgyAgent(cfg)
    try:
        r1 = await agent.send("first turn")
        assert r1.status == "completed"
        assert agent._client is not None
        assert agent._client.custom_agent == "sdk_rep_1"
        assert agent._client.build_argv()[-2:] == ["--agent", "sdk_rep_1"]

        # Close and respawn -> must still pass `--agent sdk_rep_1` (B1 regression guard)
        await agent.close()
        assert agent._client is None

        r2 = await agent.send("after respawn")
        assert r2.status == "completed"
        assert agent._client is not None
        assert agent._client.custom_agent == "sdk_rep_1"
        assert agent._client.build_argv()[-2:] == ["--agent", "sdk_rep_1"]
    finally:
        await agent.close()
