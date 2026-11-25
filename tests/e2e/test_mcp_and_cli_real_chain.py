"""Real multi-process E2E: live Daemon + stdio MCP bridge (CJK cwd) + agy-agent CLI."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from agy_hub.logic.hub_client import HubClient
from agy_hub.mcp_bridge.server import file_uri_to_path

FAKE_ACP_SCRIPT = Path(__file__).resolve().parents[1] / "helpers" / "fake_acp.py"

_DAEMON_BOOTSTRAP = """
import asyncio, socket, sys
from pathlib import Path
import uvicorn
from agy_hub.api.app import create_app
from agy_hub.config import HubConfig
from agy_sdk.catalog import ModelCatalog
from agy_sdk.runtime import AgyRuntimeClient
from agy_sdk.usage import UsageClient

port = int(sys.argv[1])
data_dir = Path(sys.argv[2])
gemini_dir = Path(sys.argv[3])
fake_acp = sys.argv[4]
ver_file = Path(sys.argv[5])

class _ReadyServer(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        sys.stdout.write("DAEMON_READY\\n")
        sys.stdout.flush()

def _runner(cmd, _timeout):
    import subprocess
    return subprocess.CompletedProcess(
        list(cmd),
        0,
        stdout=(
            "gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)\\n"
            "claude-opus-5-5-high           Claude Opus 5.5 (High)\\n"
        ),
        stderr="",
    )

def _runtime_runner(cmd, _timeout):
    import subprocess
    if "--version" in cmd:
        ver = ver_file.read_text(encoding="utf-8").strip() if ver_file.is_file() else "1.5.16"
        return subprocess.CompletedProcess(list(cmd), 0, stdout=f"{ver}\\n", stderr="")
    if "update" in cmd:
        cur = ver_file.read_text(encoding="utf-8").strip() if ver_file.is_file() else "1.5.16"
        if cur == "1.5.16":
            ver_file.write_text("1.5.17", encoding="utf-8")
            return subprocess.CompletedProcess(
                list(cmd), 0, stdout="Updated to 1.5.17\\n", stderr=""
            )
        return subprocess.CompletedProcess(
            list(cmd), 0, stdout="Already up to date.\\n", stderr=""
        )
    return subprocess.CompletedProcess(list(cmd), 1, stdout="", stderr="unexpected")

def _usage_runner(cmd, _timeout):
    import subprocess
    return subprocess.CompletedProcess(
        list(cmd),
        0,
        stdout=(
            "Gemini 3 Pro  Five Hour Limit Remaining 82% Resets in 3h 10m\\n"
            "Gemini 3 Pro  Weekly Limit Remaining 71% Resets Mon 00:00\\n"
            "Claude / GPT  Five Hour Limit Remaining 64% Resets in 2h 05m\\n"
        ),
        stderr="",
    )

cfg = HubConfig(
    host="127.0.0.1",
    port=port,
    data_dir=data_dir,
    global_gemini_dir=gemini_dir,
    control_rpc_timeout_sec=5.0,
    cancel_grace_timeout_sec=1.0,
    auto_update_on_startup=False,
)
app = create_app(
    cfg,
    acp_command_override=[sys.executable, "-u", fake_acp, "--version-file", str(ver_file)],
    model_catalog=ModelCatalog("agy", runner=_runner),
    usage_client=UsageClient("agy", runner=_usage_runner),
    runtime_client=AgyRuntimeClient(
        "agy",
        global_gemini_dir=gemini_dir,
        runner=_runtime_runner,
        which=lambda _bin: "/usr/local/bin/agy",
    ),
)
server = _ReadyServer(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
asyncio.run(server.serve())
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@asynccontextmanager
async def _spawn_daemon(
    *, port: int, data_dir: Path, gemini_dir: Path, ver_file: Path | None = None
) -> AsyncIterator[asyncio.subprocess.Process]:
    resolved_ver_file = ver_file if ver_file is not None else (data_dir / "agy_version.txt")
    resolved_ver_file.parent.mkdir(parents=True, exist_ok=True)
    if not resolved_ver_file.is_file():
        resolved_ver_file.write_text("1.5.16", encoding="utf-8")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-c",
        _DAEMON_BOOTSTRAP,
        str(port),
        str(data_dir),
        str(gemini_dir),
        str(FAKE_ACP_SCRIPT),
        str(resolved_ver_file),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stdout is not None
    line = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
    assert line.decode("utf-8", errors="replace").strip() == "DAEMON_READY", (
        f"Daemon failed to start: {line!r}"
    )
    try:
        yield proc
    finally:
        if proc.returncode is None:
            proc.send_signal(signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except TimeoutError:
                proc.kill()
                await proc.wait()


def _run_cli(
    args: list[str], *, hub_url: str, timeout: float = 15.0
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["AGY_HUB_URL"] = hub_url
    return subprocess.run(
        [sys.executable, "-m", "agy_hub.cli", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def _tool_json(result: Any) -> dict[str, Any]:
    is_err = getattr(result, "is_error", getattr(result, "isError", False))
    assert not is_err, f"MCP tool returned error: {result}"
    structured = getattr(result, "structured_content", getattr(result, "structuredContent", None))
    if isinstance(structured, dict):
        return structured
    text = result.content[0].text
    parsed = json.loads(text)
    assert isinstance(parsed, dict)
    return parsed


async def test_mcp_bridge_all_18_tools_cjk_cwd_and_cli_real_chain(tmp_path: Path) -> None:
    # Verify CJK file:// URI decoding directly
    assert (
        file_uri_to_path("file:///home/spp/%E6%A1%8C%E9%9D%A2/antigravity-mcp")
        == "/home/spp/桌面/antigravity-mcp"
    )

    gemini_dir = tmp_path / "gemini"
    (gemini_dir / "config").mkdir(parents=True)
    (gemini_dir / "config" / "mcp_config.json").write_text(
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
    cjk_proj = tmp_path / "项目测试_中文"
    cjk_proj.mkdir()
    (cjk_proj / ".git").mkdir()
    (cjk_proj / ".agents").mkdir()
    (cjk_proj / ".agents" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"ppwiki": {"command": "ppwiki", "args": []}}}),
        encoding="utf-8",
    )
    (cjk_proj / ".gemini").mkdir()
    (cjk_proj / ".gemini" / "settings.json").write_text(
        json.dumps({"mcpServers": {"gem_docs": {"url": "http://127.0.0.1:4188/mcp"}}}),
        encoding="utf-8",
    )
    cli_proj = tmp_path / "cli_proj"
    cli_proj.mkdir()

    data_dir = tmp_path / "data"
    port = _free_port()
    hub_url = f"http://127.0.0.1:{port}"

    # Verify unreachable daemon fails loudly with HUB_UNREACHABLE + agy-agent daemon hint
    for down_args in (["hub", "status"], ["usage"], ["projects", "list"]):
        down = _run_cli(down_args, hub_url=hub_url)
        assert down.returncode == 1
        assert "HUB_UNREACHABLE" in down.stderr
        assert "agy-agent daemon" in down.stderr

    async with _spawn_daemon(port=port, data_dir=data_dir, gemini_dir=gemini_dir) as daemon1:
        up = _run_cli(["hub", "status", "--json"], hub_url=hub_url)
        assert up.returncode == 0
        assert json.loads(up.stdout)["status"] == "ok"

        # Spawn real stdio MCP bridge from CJK project directory
        env = dict(os.environ)
        env["AGY_HUB_URL"] = hub_url
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "agy_hub.cli", "mcp", "--hub-url", hub_url],
            cwd=str(cjk_proj),
            env=env,
        )
        async with stdio_client(params) as (read_stream, write_stream), ClientSession(
            read_stream, write_stream
        ) as session:
            init_res = await session.initialize()
            assert init_res.instructions is not None
            assert "agent_list()" in init_res.instructions
            assert "agy-agent wait" in init_res.instructions
            assert "help()" in init_res.instructions

            tools = await session.list_tools()
            tool_names = {t.name for t in tools.tools}
            assert tool_names == {
                "help",
                "mcp_list_available",
                "preset_list",
                "preset_create",
                "agent_create",
                "agent_list",
                "agent_update",
                "agent_send",
                "agent_get_messages",
                "agent_cancel",
                "agent_close",
                "agent_reopen",
                "agent_delete",
                "usage_get",
                "models_list",
                "agent_session_list",
                "agent_session_create",
                "agent_session_switch",
            }
            # Cross-project management & destructive deletes intentionally stay outside MCP
            for excluded in (
                "project_list",
                "project_create",
                "project_rename",
                "project_delete",
                "agent_session_delete",
            ):
                assert excluded not in tool_names

            # 1. help() returns single-source guide with tool_count=18
            help_doc = _tool_json(await session.call_tool("help", {}))
            assert help_doc["tool_count"] == 18
            assert "RECURSIVE_MCP_FORBIDDEN" in help_doc["markdown"]
            assert "agent_list" in help_doc["markdown"]

            # 2. mcp_list_available auto-captures CJK project (5-file discovery + blocked_reason)
            cat = _tool_json(await session.call_tool("mcp_list_available", {}))
            assert cat["cwd"] == str(cjk_proj.resolve())
            cat_by_name = {i["name"]: i for i in cat["items"]}
            assert {"codegraph", "ppwiki", "gem_docs", "agy-hub"} <= set(cat_by_name)
            assert cat_by_name["agy-hub"]["blocked_reason"] == "RECURSIVE_MCP_FORBIDDEN"
            assert cat_by_name["gem_docs"]["blocked_reason"] is None

            # 3. usage_get & models_list (cache + refresh parity)
            u1 = _tool_json(await session.call_tool("usage_get", {}))
            assert u1["cached"] is False
            assert len(u1["buckets"]) == 2
            assert u1["buckets"][0]["window_5h"]["remaining_pct"] == 82
            u2 = _tool_json(await session.call_tool("usage_get", {}))
            assert u2["cached"] is True
            u3 = _tool_json(await session.call_tool("usage_get", {"refresh": True}))
            assert u3["cached"] is False

            m1 = _tool_json(await session.call_tool("models_list", {"refresh": True}))
            assert m1["default_model"] == "gemini-4-neon-xhigh"
            assert {m["id"] for m in m1["models"]} == {
                "gemini-4-neon-xhigh",
                "claude-opus-5-5-high",
            }

            # 4. preset_create (tool_profile + long prompt) & compact preset_list(include_prompt)
            long_prompt = "Detailed system prompt. " * 20
            preset = _tool_json(
                await session.call_tool(
                    "preset_create",
                    {
                        "name": "MCP E2E Preset",
                        "system_prompt": long_prompt,
                        "tool_profile": "read_only",
                        "mcp_server_names": ["codegraph"],
                    },
                )
            )
            assert preset["created_by"] == "mcp"
            assert preset["tools"] == ["read_file", "search_web"]

            plist_compact = _tool_json(
                await session.call_tool("preset_list", {"created_by": "mcp"})
            )
            assert plist_compact["total"] == 1
            assert plist_compact["include_prompt"] is False
            assert "system_prompt" not in plist_compact["items"][0]
            assert plist_compact["items"][0]["system_prompt_chars"] == len(long_prompt)

            plist_full = _tool_json(
                await session.call_tool(
                    "preset_list", {"created_by": "mcp", "include_prompt": True}
                )
            )
            assert plist_full["include_prompt"] is True
            assert plist_full["items"][0]["system_prompt"] == long_prompt

            # 5. agent_create (project-bound, tool_profile, standard mcpServers JSON, anti-recurse)
            ag_auto = _tool_json(
                await session.call_tool(
                    "agent_create",
                    {
                        "name": "中文项目代理",
                        "preset_id": preset["preset_id"],
                        "mcp_servers": {
                            "mcpServers": {
                                "custom_http": {"url": "http://127.0.0.1:4199/mcp"}
                            }
                        },
                    },
                )
            )
            assert ag_auto["cwd"] == str(cjk_proj.resolve())
            assert ag_auto["created_by"] == "mcp"
            assert ag_auto["mcp_servers"][0]["name"] == "custom_http"
            agent_id = ag_auto["agent_id"]
            ses1_id = ag_auto["active_session_id"]
            assert ses1_id

            ag_second = _tool_json(
                await session.call_tool(
                    "agent_create",
                    {"name": "Closed Companion", "tool_profile": "full_coder"},
                )
            )
            assert ag_second["cwd"] == str(cjk_proj.resolve())
            assert len(ag_second["tools"]) == 6

            # Mounting agy-hub fails closed with RECURSIVE_MCP_FORBIDDEN
            bad_rec = await session.call_tool(
                "agent_create", {"name": "Loop Bad", "mcp_server_names": ["agy-hub"]}
            )
            assert getattr(bad_rec, "is_error", getattr(bad_rec, "isError", False)) is True
            assert "RECURSIVE_MCP_FORBIDDEN" in bad_rec.content[0].text

            # Close ag_second to verify closed_count filtering in agent_list()
            closed_second = _tool_json(
                await session.call_tool("agent_close", {"agent_id": ag_second["agent_id"]})
            )
            assert closed_second["status"] == "closed"

            updated = _tool_json(
                await session.call_tool(
                    "agent_update",
                    {
                        "agent_id": agent_id,
                        "name": "中文项目代理_已更新",
                        "model": "claude-opus-5-5-high",
                        "tool_profile": "read_only",
                    },
                )
            )
            assert updated["name"] == "中文项目代理_已更新"
            assert updated["model"] == "claude-opus-5-5-high"
            assert updated["tools"] == ["read_file", "search_web"]

            # 6. agent_send (async default) + CLI `agy-agent wait` exit 0 + last_called_by='mcp'
            sent = _tool_json(
                await session.call_tool(
                    "agent_send",
                    {"agent_id": agent_id, "prompt": "[TOOL] hello e2e"},
                )
            )
            turn_id = sent["turn_id"]
            assert sent["wait_command"] == f"agy-agent wait {agent_id} --turn {turn_id}"

            w_ok = _run_cli(
                ["wait", agent_id, "--turn", turn_id, "--timeout", "10"], hub_url=hub_url
            )
            assert w_ok.returncode == 0
            assert "echo: [TOOL] hello e2e" in w_ok.stdout
            assert w_ok.stderr == ""

            # 1-shot zero-guess agent_list() snapshot (active only vs include_closed=True)
            alist = _tool_json(await session.call_tool("agent_list", {"created_by": "mcp"}))
            assert alist["project_cwd"] == str(cjk_proj.resolve())
            assert alist["defaults"]["model"] == "gemini-4-neon-xhigh"
            assert alist["defaults"]["tool_profile"] == "read_only"
            assert set(alist["defaults"]["tool_profiles"]) == {
                "pure_chat",
                "read_only",
                "full_coder",
            }
            assert alist["total"] == 1
            assert alist["closed_count"] == 1
            ag_item = alist["agents"][0]
            assert ag_item["agent_id"] == agent_id
            assert ag_item["created_by"] == "mcp"
            assert ag_item["last_called_by"] == "mcp"
            assert "system_prompt" not in ag_item
            assert "codegraph" in ag_item["mcp_names"] and "custom_http" in ag_item["mcp_names"]
            assert len(alist["presets"]) >= 1
            assert all("system_prompt" not in p for p in alist["presets"])
            avail_names = {m["name"] for m in alist["available_mcps"]}
            assert {"codegraph", "ppwiki", "gem_docs"} <= avail_names
            assert "agy-hub" not in avail_names

            alist_all = _tool_json(
                await session.call_tool(
                    "agent_list", {"created_by": "mcp", "include_closed": True}
                )
            )
            assert alist_all["total"] == 2 and alist_all["closed_count"] == 1

            # 7. Multi-session MCP tools: list, create, send in S2, get_messages(session_id), switch
            s_list1 = _tool_json(
                await session.call_tool("agent_session_list", {"agent_id": agent_id})
            )
            assert s_list1["total"] == 1
            assert s_list1["active_session_id"] == ses1_id

            ses2 = _tool_json(
                await session.call_tool(
                    "agent_session_create", {"agent_id": agent_id, "title": "第二会话_MCP"}
                )
            )
            ses2_id = ses2["session_id"]
            assert ses2_id != ses1_id
            assert ses2["is_active"] is True

            sent_s2 = _tool_json(
                await session.call_tool(
                    "agent_send",
                    {"agent_id": agent_id, "prompt": "session two mcp probe"},
                )
            )
            w_s2 = _run_cli(
                ["wait", agent_id, "--turn", sent_s2["turn_id"], "--timeout", "10"],
                hub_url=hub_url,
            )
            assert w_s2.returncode == 0

            # Query Session 1 messages explicitly while Session 2 is active
            s1_msgs = _tool_json(
                await session.call_tool(
                    "agent_get_messages", {"agent_id": agent_id, "session_id": ses1_id}
                )
            )
            assert s1_msgs["session_id"] == ses1_id
            assert any("hello e2e" in t["user_prompt"] for t in s1_msgs["turns"])
            assert all("session two mcp probe" not in t["user_prompt"] for t in s1_msgs["turns"])

            s_filtered = _tool_json(
                await session.call_tool(
                    "agent_session_list", {"agent_id": agent_id, "q": "第二会话"}
                )
            )
            assert s_filtered["total"] == 1
            assert s_filtered["items"][0]["session_id"] == ses2_id

            switched = _tool_json(
                await session.call_tool(
                    "agent_session_switch", {"agent_id": agent_id, "session_id": ses1_id}
                )
            )
            assert switched["active_session_id"] == ses1_id
            assert any("hello e2e" in t["user_prompt"] for t in switched["turns"])

            # 8. CLI v2 parity: usage, models, projects {list,add,rename,delete}, sessions {...}
            cli_usage = _run_cli(
                ["--hub-url", hub_url, "usage", "--refresh", "--json"], hub_url=hub_url
            )
            assert cli_usage.returncode == 0, cli_usage.stderr
            assert json.loads(cli_usage.stdout)["buckets"][0]["window_5h"]["remaining_pct"] == 82
            cli_usage_txt = _run_cli(["usage"], hub_url=hub_url)
            assert cli_usage_txt.returncode == 0
            assert "Gemini 3 Pro" in cli_usage_txt.stdout

            cli_models = _run_cli(["models", "--refresh", "--json"], hub_url=hub_url)
            assert cli_models.returncode == 0, cli_models.stderr
            assert json.loads(cli_models.stdout)["default_model"] == "gemini-4-neon-xhigh"
            cli_models_txt = _run_cli(["models"], hub_url=hub_url)
            assert cli_models_txt.returncode == 0
            assert "claude-opus-5-5-high" in cli_models_txt.stdout

            cli_p_add = _run_cli(
                ["projects", "add", str(cli_proj), "--name", "CLI Proj", "--json"],
                hub_url=hub_url,
            )
            assert cli_p_add.returncode == 0, cli_p_add.stderr
            cli_pid = json.loads(cli_p_add.stdout)["project"]["project_id"]

            cli_p_ren = _run_cli(
                ["projects", "rename", cli_pid, "CLI Proj Renamed", "--json"], hub_url=hub_url
            )
            assert cli_p_ren.returncode == 0, cli_p_ren.stderr
            assert json.loads(cli_p_ren.stdout)["name"] == "CLI Proj Renamed"

            cli_p_list = _run_cli(["projects", "list", "--json"], hub_url=hub_url)
            assert cli_p_list.returncode == 0
            assert json.loads(cli_p_list.stdout)["total"] == 2

            cli_p_del = _run_cli(["projects", "delete", cli_pid, "--json"], hub_url=hub_url)
            assert cli_p_del.returncode == 0, cli_p_del.stderr
            assert json.loads(cli_p_del.stdout)["deleted"] is True

            cli_s_new = _run_cli(
                ["sessions", "new", agent_id, "--title", "CLI Session", "--json"],
                hub_url=hub_url,
            )
            assert cli_s_new.returncode == 0, cli_s_new.stderr
            cli_sid = json.loads(cli_s_new.stdout)["session_id"]

            cli_s_list = _run_cli(
                ["sessions", "list", agent_id, "-q", "CLI Session", "--json"], hub_url=hub_url
            )
            assert cli_s_list.returncode == 0
            assert json.loads(cli_s_list.stdout)["total"] == 1

            cli_s_sw = _run_cli(
                ["sessions", "switch", agent_id, ses1_id, "--json"], hub_url=hub_url
            )
            assert cli_s_sw.returncode == 0, cli_s_sw.stderr
            assert json.loads(cli_s_sw.stdout)["active_session_id"] == ses1_id

            cli_s_del = _run_cli(
                ["sessions", "delete", agent_id, cli_sid, "--json"], hub_url=hub_url
            )
            assert cli_s_del.returncode == 0, cli_s_del.stderr
            assert json.loads(cli_s_del.stdout)["deleted"] is True

            # 9. CLI wait timeout -> exit 124 without killing running turn; cancel -> exit 2
            held = _tool_json(
                await session.call_tool(
                    "agent_send",
                    {"agent_id": agent_id, "prompt": "[HOLD] wait test"},
                )
            )
            hold_tid = held["turn_id"]
            w_to = _run_cli(
                ["wait", agent_id, "--turn", hold_tid, "--timeout", "1"], hub_url=hub_url
            )
            assert w_to.returncode == 124
            assert w_to.stdout == ""
            assert "still running" in w_to.stderr

            # Confirm turn is STILL running after exit 124, then cancel via MCP -> wait exits 2
            msgs_still = _tool_json(
                await session.call_tool(
                    "agent_get_messages", {"agent_id": agent_id, "turn_id": hold_tid}
                )
            )
            assert msgs_still["turns"][0]["status"] == "running"

            cancelled = _tool_json(
                await session.call_tool("agent_cancel", {"agent_id": agent_id})
            )
            assert cancelled["cancelled_turn_id"] == hold_tid

            w_can = _run_cli(
                ["wait", agent_id, "--turn", hold_tid, "--timeout", "5"], hub_url=hub_url
            )
            assert w_can.returncode == 2
            assert "cancelled" in w_can.stderr.lower()

            # 10. Subprocess crash -> CLI wait exits 1 with error on stderr
            crashed = _tool_json(
                await session.call_tool(
                    "agent_send",
                    {"agent_id": agent_id, "prompt": "[CRASH] fail test"},
                )
            )
            w_err = _run_cli(
                ["wait", agent_id, "--turn", crashed["turn_id"], "--timeout", "5"],
                hub_url=hub_url,
            )
            assert w_err.returncode == 1
            assert "ACP_PROCESS_EXITED" in w_err.stderr

            # 11. close / reopen / delete via MCP
            closed = _tool_json(await session.call_tool("agent_close", {"agent_id": agent_id}))
            assert closed["status"] == "closed"
            reopened = _tool_json(await session.call_tool("agent_reopen", {"agent_id": agent_id}))
            assert reopened["status"] == "idle"
            deleted = _tool_json(
                await session.call_tool("agent_delete", {"agent_id": ag_second["agent_id"]})
            )
            assert deleted["deleted"] is True

            # 12. Start a held turn, verify it is running, then SIGKILL Daemon #1 to simulate crash
            #    (test also confirms graceful SIGTERM shutdown in the finally block of Daemon #2).
            orphan = _tool_json(
                await session.call_tool(
                    "agent_send",
                    {"agent_id": agent_id, "prompt": "[HOLD] daemon crash"},
                )
            )
            orphan_tid = orphan["turn_id"]
            # Wait briefly via wait --timeout 1 (returns 124 confirming fake_acp is active & held)
            w_pre = _run_cli(
                ["wait", agent_id, "--turn", orphan_tid, "--timeout", "1"], hub_url=hub_url
            )
            assert w_pre.returncode == 124

        # Simulate sudden Daemon crash (SIGKILL) leaving RUNNING row in SQLite
        daemon1.kill()
        await daemon1.wait()

    # Reap any fake_acp child that survived SIGKILL of Daemon #1 (scoped strictly to data_dir)
    for pid_dir in Path("/proc").iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            cmdline = (pid_dir / "cmdline").read_bytes().decode("utf-8", errors="replace")
            if str(data_dir) in cmdline and "fake_acp.py" in cmdline:
                os.kill(int(pid_dir.name), signal.SIGKILL)
        except OSError:
            continue

    # Boot Daemon #2 against the SAME data_dir & SQLite DB -> verify AC7 crash recovery!
    port2 = _free_port()
    hub_url2 = f"http://127.0.0.1:{port2}"
    async with _spawn_daemon(port=port2, data_dir=data_dir, gemini_dir=gemini_dir):
        w_orphan = _run_cli(
            ["wait", agent_id, "--turn", orphan_tid, "--json", "--timeout", "5"],
            hub_url=hub_url2,
        )
        assert w_orphan.returncode == 1
        orphan_data = json.loads(w_orphan.stdout)
        assert orphan_data["status"] == "error"
        assert orphan_data["turn"]["error_detail"]["code"] == "DAEMON_RESTARTED"

        # Subsequent CLI send recovers cleanly via session/resume and completes with exit 0!
        cli_send = _run_cli(
            ["send", agent_id, "post-restart-cli", "--wait", "--timeout", "10"],
            hub_url=hub_url2,
        )
        assert cli_send.returncode == 0
        assert "echo: post-restart-cli" in cli_send.stdout

    # After Daemon #2 graceful SIGTERM shutdown, assert 0 orphan fake_acp processes for data_dir
    leftovers: list[str] = []
    for pid_dir in Path("/proc").iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            cmdline = (pid_dir / "cmdline").read_bytes().decode("utf-8", errors="replace")
            if str(data_dir) in cmdline and "fake_acp.py" in cmdline:
                leftovers.append(pid_dir.name)
        except OSError:
            continue
    assert leftovers == [], f"Orphan fake_acp processes left after shutdown: {leftovers}"


async def test_cli_runtime_commands_real_chain(tmp_path: Path) -> None:
    """Real multi-process CLI verification for `agy-agent runtime` and `daemon --no-auto-update`."""
    gemini_dir = tmp_path / "gemini"
    (gemini_dir / "config").mkdir(parents=True)
    (gemini_dir / "config" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {}}), encoding="utf-8"
    )
    proj = tmp_path / "rt_proj"
    proj.mkdir()
    (proj / ".git").mkdir()

    data_dir = tmp_path / "data"
    ver_file = tmp_path / "agy_version.txt"
    ver_file.write_text("1.5.16", encoding="utf-8")
    port = _free_port()
    hub_url = f"http://127.0.0.1:{port}"

    # 1. daemon --help exposes --auto-update/--no-auto-update; default is off (local-only)
    from agy_hub.config import HubConfig

    assert HubConfig().auto_update_on_startup is False
    assert HubConfig.from_env().auto_update_on_startup is False
    help_daemon = _run_cli(["daemon", "--help"], hub_url=hub_url)
    assert help_daemon.returncode == 0
    assert "--auto-update" in help_daemon.stdout
    assert "--no-auto-update" in help_daemon.stdout

    bad_combo = _run_cli(
        ["runtime", "recycle", "--all-idle", "--agent", "agt_1"], hub_url=hub_url
    )
    assert bad_combo.returncode == 2
    assert "--all-idle" in bad_combo.stderr

    down_rt = _run_cli(["runtime", "status"], hub_url=hub_url)
    assert down_rt.returncode == 1
    assert "HUB_UNREACHABLE" in down_rt.stderr

    async with (
        _spawn_daemon(port=port, data_dir=data_dir, gemini_dir=gemini_dir, ver_file=ver_file),
        HubClient(hub_url) as hub,
        httpx.AsyncClient(base_url=hub_url, timeout=httpx.Timeout(10.0)) as raw,
    ):
        ag_idle = await hub.create_agent({"name": "CliIdleA", "cwd": str(proj)})
        ag_run = await hub.create_agent({"name": "CliRunB", "cwd": str(proj)})

        await hub.send_message(ag_idle.agent_id, {"prompt": "warm idle", "wait": True})

        # Wait deterministically until ag_run [HOLD] turn has spawned live ACP
        sse_ready = asyncio.Event()
        hold_live = asyncio.Event()

        async def _watch_hold() -> None:
            async with raw.stream(
                "GET", f"/api/events?agent_id={ag_run.agent_id}", timeout=httpx.Timeout(10.0)
            ) as resp:
                cur_ev: str | None = None
                async for line in resp.aiter_lines():
                    if line.startswith(": connected"):
                        sse_ready.set()
                    elif line.startswith("event: "):
                        cur_ev = line[7:].strip()
                    elif line.startswith("data: ") and cur_ev == "turn.tool_call":
                        hold_live.set()
                        return

        hold_task = asyncio.create_task(_watch_hold())
        await asyncio.wait_for(sse_ready.wait(), timeout=5.0)
        await hub.send_message(ag_run.agent_id, {"prompt": "[HOLD] cli switch", "wait": False})
        await asyncio.wait_for(hold_live.wait(), timeout=5.0)
        await hold_task

        # 2. `agy-agent runtime status` (JSON & text)
        st_json = _run_cli(["runtime", "status", "--json"], hub_url=hub_url)
        assert st_json.returncode == 0, st_json.stderr
        st_data = json.loads(st_json.stdout)
        assert st_data["disk_version"] == "1.5.16"
        assert st_data["total_processes"] == 2
        assert st_data["outdated_count"] == 0

        st_txt = _run_cli(["runtime", "status"], hub_url=hub_url)
        assert st_txt.returncode == 0
        assert "agy=1.5.16" in st_txt.stdout

        # 3. `agy-agent runtime update` upgrades 1.5.16 -> 1.5.17 & auto-recycles idle agent
        upd_json = _run_cli(["runtime", "update", "--json"], hub_url=hub_url)
        assert upd_json.returncode == 0, upd_json.stderr
        upd_data = json.loads(upd_json.stdout)
        assert upd_data["changed"] is True
        assert upd_data["previous_version"] == "1.5.16"
        assert upd_data["current_version"] == "1.5.17"
        assert upd_data["recycled_count"] == 1
        assert upd_data["runtime"]["outdated_running_count"] == 1

        upd_txt = _run_cli(["runtime", "update"], hub_url=hub_url)
        assert upd_txt.returncode == 0
        assert "up_to_date" in upd_txt.stdout

        # 4. `agy-agent runtime recycle --all-idle` & `--agent <id>`
        ver_file.write_text("1.5.16", encoding="utf-8")
        ag_c = await hub.create_agent({"name": "CliIdleC", "cwd": str(proj)})
        ag_d = await hub.create_agent({"name": "CliIdleD", "cwd": str(proj)})
        await hub.send_message(ag_c.agent_id, {"prompt": "old c", "wait": True})
        await hub.send_message(ag_d.agent_id, {"prompt": "old d", "wait": True})
        ver_file.write_text("1.5.17", encoding="utf-8")

        rec_one = _run_cli(
            ["runtime", "recycle", "--agent", ag_c.agent_id, "--json"], hub_url=hub_url
        )
        assert rec_one.returncode == 0, rec_one.stderr
        assert json.loads(rec_one.stdout)["recycled_count"] == 1

        rec_all = _run_cli(["runtime", "recycle", "--all-idle", "--json"], hub_url=hub_url)
        assert rec_all.returncode == 0, rec_all.stderr
        rec_all_data = json.loads(rec_all.stdout)
        assert rec_all_data["recycled_count"] == 1
        assert rec_all_data["results"][0]["agent_id"] == ag_d.agent_id

        # 5. `agy-agent runtime recycle --interrupt-running` switches running ag_run to 1.5.17
        int_res = _run_cli(["runtime", "recycle", "--interrupt-running", "--json"], hub_url=hub_url)
        assert int_res.returncode == 0, int_res.stderr
        int_data = json.loads(int_res.stdout)
        assert int_data["resumed_count"] == 1
        assert int_data["results"][0]["agent_id"] == ag_run.agent_id
        resumed_tid = int_data["results"][0]["resumed_turn_id"]
        assert resumed_tid

        w_resumed = _run_cli(
            ["wait", ag_run.agent_id, "--turn", resumed_tid, "--timeout", "10"],
            hub_url=hub_url,
        )
        assert w_resumed.returncode == 0

        final_st = json.loads(
            _run_cli(["runtime", "status", "--json"], hub_url=hub_url).stdout
        )
        assert final_st["outdated_count"] == 0
        proc_run = next(p for p in final_st["processes"] if p["agent_id"] == ag_run.agent_id)
        assert proc_run["acp_version"] == "1.5.17"
