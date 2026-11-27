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


def _tool_error_text(result: Any) -> str:
    is_err = getattr(result, "is_error", getattr(result, "isError", False))
    assert is_err is True, f"Expected MCP tool error, got success: {result}"
    return str(result.content[0].text)


def _extract_loaded_mcps(reply_text: str) -> tuple[int, dict[str, Any]]:
    marker = "[MCPS pid="
    assert marker in reply_text, f"Missing [MCPS ...] marker in: {reply_text}"
    tail = reply_text.split(marker, 1)[1]
    pid_part, rest = tail.split(" loaded=", 1)
    json_part = rest.rsplit("]", 1)[0]
    return int(pid_part), json.loads(json_part)


async def test_mcp_four_domain_op_tools_cjk_cwd_scope_and_cli_real_chain(tmp_path: Path) -> None:
    """Real multi-process E2E: 4 domain OP tools, scope guard, MCP hot-reload, compact & CLI."""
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
        json.dumps({"mcpServers": {"ppwiki": {"command": "ppwiki", "args": ["--e2e=1"]}}}),
        encoding="utf-8",
    )
    (cjk_proj / ".gemini").mkdir()
    (cjk_proj / ".gemini" / "settings.json").write_text(
        json.dumps({"mcpServers": {"gem_docs": {"url": "http://127.0.0.1:4188/mcp"}}}),
        encoding="utf-8",
    )
    other_proj = tmp_path / "other_project"
    other_proj.mkdir()
    (other_proj / ".git").mkdir()
    (other_proj / ".agents").mkdir()
    (other_proj / ".agents" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"ppwiki": {"command": "ppwiki", "args": ["--other"]}}}),
        encoding="utf-8",
    )
    cli_proj = tmp_path / "cli_proj"
    cli_proj.mkdir()

    data_dir = tmp_path / "data"
    port = _free_port()
    hub_url = f"http://127.0.0.1:{port}"

    # Verify unreachable daemon fails loudly with HUB_UNREACHABLE + agy-agent daemon hint
    for down_args in (["hub", "status"], ["usage"], ["projects", "list"], ["mcps", "status"]):
        down = _run_cli(down_args, hub_url=hub_url)
        assert down.returncode == 1
        assert "HUB_UNREACHABLE" in down.stderr
        assert "agy-agent daemon" in down.stderr

    # Verify `agy-agent mcp` preserved cleanly alongside `agy-agent mcps` + CLI arg guards (exit 2)
    mcp_help = _run_cli(["mcp", "--help"], hub_url=hub_url)
    assert mcp_help.returncode == 0 and "--cwd" in mcp_help.stdout
    for bad_cli in (
        ["mcps", "status", "--agent", "agt_1", "--project-id", "prj_1"],
        ["mcps", "status", "--agent", "agt_1", "--cwd", str(cjk_proj)],
        ["mcps", "reconnect"],
        ["mcps", "reconnect", "--agent", "agt_1", "--cwd", str(cjk_proj)],
        ["mcps", "reconnect", "--agent", "agt_1", "--only-running", "--interrupt"],
        ["mcps", "reconnect", "--name", "ppwiki", "--only-running"],
    ):
        bad_res = _run_cli(bad_cli, hub_url=hub_url)
        assert bad_res.returncode == 2, f"Expected exit 2 for {bad_cli}, got {bad_res.returncode}"

    async with _spawn_daemon(port=port, data_dir=data_dir, gemini_dir=gemini_dir) as daemon1:
        up = _run_cli(["hub", "status", "--json"], hub_url=hub_url)
        assert up.returncode == 0
        assert json.loads(up.stdout)["status"] == "ok"

        # Seed a cross-project Agent in `other_proj` via HubClient to prove 403 scope isolation
        async with HubClient(hub_url) as hub_client:
            foreign_ag = await hub_client.create_agent(
                {
                    "name": "Foreign Project Agent",
                    "cwd": str(other_proj),
                    "catalog_refs": [{"name": "ppwiki", "source": "project_agy"}],
                }
            )
            foreign_agent_id = foreign_ag.agent_id
            await hub_client.send_message(
                foreign_agent_id, {"prompt": "warm foreign", "wait": True}
            )
            foreign_pid_before = (await hub_client.get_agent_mcps(foreign_agent_id)).acp_pid
            assert foreign_pid_before is not None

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
            assert "agent(op='list')" in init_res.instructions
            assert "agy-agent wait" in init_res.instructions
            assert "hub(op='guide')" in init_res.instructions
            assert "agent_list()" not in init_res.instructions

            # Exact 4 domain OP tools exposed, zero legacy 18 flat tools
            tools = await session.list_tools()
            tool_names = {t.name for t in tools.tools}
            assert tool_names == {"agent", "session", "mcp", "hub"}

            # 0. Every tool supports op="help" (full & per-op) and rejects bad params loudly
            for tname, sample_op in (
                ("agent", "send"),
                ("session", "compact"),
                ("mcp", "reconnect"),
                ("hub", "guide"),
            ):
                full_h = _tool_json(await session.call_tool(tname, {"op": "help"}))
                assert full_h["tool"] == tname and full_h["tool_count"] == 4
                sub_h = _tool_json(
                    await session.call_tool(tname, {"op": "help", "params": {"op": sample_op}})
                )
                assert sub_h["op"]["op"] == sample_op

            err_bool = _tool_error_text(
                await session.call_tool(
                    "agent", {"op": "messages", "params": {"agent_id": "agt_x", "limit": True}}
                )
            )
            assert "INVALID_PARAMS" in err_bool
            err_empty_rec = _tool_error_text(
                await session.call_tool("mcp", {"op": "reconnect", "params": {"interrupt": False}})
            )
            assert "INVALID_PARAMS" in err_empty_rec

            # 1. hub(op="guide" | "usage" | "models" | "preset_create" | "preset_list")
            help_doc = _tool_json(await session.call_tool("hub", {"op": "guide"}))
            assert help_doc["tool_count"] == 4
            assert "RECURSIVE_MCP_FORBIDDEN" in help_doc["markdown"]
            assert 'agent(op="list")' in help_doc["markdown"]

            u1 = _tool_json(await session.call_tool("hub", {"op": "usage"}))
            assert u1["cached"] is False and u1["buckets"][0]["window_5h"]["remaining_pct"] == 82
            u2 = _tool_json(await session.call_tool("hub", {"op": "usage"}))
            assert u2["cached"] is True
            u3 = _tool_json(
                await session.call_tool("hub", {"op": "usage", "params": {"refresh": True}})
            )
            assert u3["cached"] is False

            m1 = _tool_json(
                await session.call_tool("hub", {"op": "models", "params": {"refresh": True}})
            )
            assert m1["default_model"] == "gemini-4-neon-xhigh"
            assert {m["id"] for m in m1["models"]} == {
                "gemini-4-neon-xhigh",
                "claude-opus-5-5-high",
            }

            long_prompt = "Detailed system prompt. " * 20
            preset = _tool_json(
                await session.call_tool(
                    "hub",
                    {
                        "op": "preset_create",
                        "params": {
                            "name": "MCP E2E Preset",
                            "system_prompt": long_prompt,
                            "tool_profile": "read_only",
                            "mcp_server_names": ["codegraph", "ppwiki"],
                        },
                    },
                )
            )
            assert preset["created_by"] == "mcp"
            assert preset["tools"] == ["read_file", "search_web"]

            plist_compact = _tool_json(
                await session.call_tool(
                    "hub", {"op": "preset_list", "params": {"created_by": "mcp"}}
                )
            )
            assert plist_compact["total"] == 1 and plist_compact["include_prompt"] is False
            assert "system_prompt" not in plist_compact["items"][0]
            assert plist_compact["items"][0]["system_prompt_chars"] == len(long_prompt)

            plist_full = _tool_json(
                await session.call_tool(
                    "hub",
                    {
                        "op": "preset_list",
                        "params": {"created_by": "mcp", "include_prompt": True},
                    },
                )
            )
            assert plist_full["items"][0]["system_prompt"] == long_prompt

            # 2. mcp(op="catalog") auto-captures CJK project (5-file discovery + blocked_reason)
            cat = _tool_json(await session.call_tool("mcp", {"op": "catalog"}))
            assert cat["cwd"] == str(cjk_proj.resolve())
            cat_by_name = {i["name"]: i for i in cat["items"]}
            assert {"codegraph", "ppwiki", "gem_docs", "agy-hub"} <= set(cat_by_name)
            assert cat_by_name["agy-hub"]["blocked_reason"] == "RECURSIVE_MCP_FORBIDDEN"

            # 3. agent(op="create" | "update" | "send" | "list") + anti-recursion
            ag_auto = _tool_json(
                await session.call_tool(
                    "agent",
                    {
                        "op": "create",
                        "params": {
                            "name": "中文项目代理",
                            "preset_id": preset["preset_id"],
                            "mcp_servers": {
                                "mcpServers": {
                                    "custom_http": {"url": "http://127.0.0.1:4199/mcp"}
                                }
                            },
                        },
                    },
                )
            )
            assert ag_auto["cwd"] == str(cjk_proj.resolve())
            assert ag_auto["created_by"] == "mcp"
            agent_id = ag_auto["agent_id"]
            ses1_id = ag_auto["active_session_id"]
            assert ses1_id

            ag_second = _tool_json(
                await session.call_tool(
                    "agent",
                    {
                        "op": "create",
                        "params": {"name": "Closed Companion", "tool_profile": "full_coder"},
                    },
                )
            )
            assert len(ag_second["tools"]) == 6

            bad_rec_txt = _tool_error_text(
                await session.call_tool(
                    "agent",
                    {
                        "op": "create",
                        "params": {"name": "Loop Bad", "mcp_server_names": ["agy-hub"]},
                    },
                )
            )
            assert "RECURSIVE_MCP_FORBIDDEN" in bad_rec_txt

            # Cross-project cwd scope guard across agent / session / mcp -> PROJECT_SCOPE_VIOLATION
            for scope_tool, scope_op, scope_params in (
                ("agent", "send", {"agent_id": foreign_agent_id, "prompt": "hijack"}),
                ("agent", "messages", {"agent_id": foreign_agent_id}),
                ("session", "list", {"agent_id": foreign_agent_id}),
                ("session", "compact", {"agent_id": foreign_agent_id}),
                ("mcp", "status", {"agent_id": foreign_agent_id}),
                ("mcp", "stop", {"agent_id": foreign_agent_id, "name": "ppwiki"}),
                ("mcp", "reconnect", {"agent_id": foreign_agent_id}),
            ):
                err_txt = _tool_error_text(
                    await session.call_tool(
                        scope_tool, {"op": scope_op, "params": scope_params}
                    )
                )
                assert "PROJECT_SCOPE_VIOLATION" in err_txt, (
                    f"{scope_tool}({scope_op}) leaked cross-project: {err_txt}"
                )

            closed_second = _tool_json(
                await session.call_tool(
                    "agent", {"op": "close", "params": {"agent_id": ag_second["agent_id"]}}
                )
            )
            assert closed_second["status"] == "closed"

            updated = _tool_json(
                await session.call_tool(
                    "agent",
                    {
                        "op": "update",
                        "params": {
                            "agent_id": agent_id,
                            "name": "中文项目代理_已更新",
                            "model": "claude-opus-5-5-high",
                            "tool_profile": "read_only",
                        },
                    },
                )
            )
            assert updated["name"] == "中文项目代理_已更新"
            assert updated["model"] == "claude-opus-5-5-high"

            sent = _tool_json(
                await session.call_tool(
                    "agent",
                    {"op": "send", "params": {"agent_id": agent_id, "prompt": "[LIST_MCPS] e2e"}},
                )
            )
            turn_id = sent["turn_id"]
            assert sent["wait_command"] == f"agy-agent wait {agent_id} --turn {turn_id}"

            w_ok = _run_cli(
                ["wait", agent_id, "--turn", turn_id, "--timeout", "10"], hub_url=hub_url
            )
            assert w_ok.returncode == 0
            pid_initial, loaded_initial = _extract_loaded_mcps(w_ok.stdout)
            assert loaded_initial["ppwiki"]["args"] == ["--e2e=1"]

            # 4. mcp 4-quadrant status, stop/start, disk reload & project-scoped batch reconnect
            st_proj = _tool_json(await session.call_tool("mcp", {"op": "status"}))
            assert st_proj["total"] >= 1
            # Foreign project agent MUST NOT appear in current project's mcp(op="status")!
            all_rt_aids = {
                a["agent_id"] for grp in st_proj["items"] for a in grp["agents"]
            }
            assert foreign_agent_id not in all_rt_aids

            st_named = _tool_json(
                await session.call_tool("mcp", {"op": "status", "params": {"name": "ppwiki"}})
            )
            assert st_named["total"] == 1 and st_named["items"][0]["name"] == "ppwiki"

            st_agent = _tool_json(
                await session.call_tool("mcp", {"op": "status", "params": {"agent_id": agent_id}})
            )
            assert st_agent["acp_pid"] == pid_initial

            st_single = _tool_json(
                await session.call_tool(
                    "mcp",
                    {"op": "status", "params": {"agent_id": agent_id, "name": "ppwiki"}},
                )
            )
            assert st_single["mcp"]["name"] == "ppwiki"
            assert st_single["mcp"]["connection_state"] == "enabled"

            err_unmounted = _tool_error_text(
                await session.call_tool(
                    "mcp",
                    {"op": "status", "params": {"agent_id": agent_id, "name": "ghost_mcp"}},
                )
            )
            assert "MCP_NOT_MOUNTED" in err_unmounted

            # Stop ppwiki via MCP -> config preserved, agent(op="list") omits disabled ppwiki
            stop_res = _tool_json(
                await session.call_tool(
                    "mcp",
                    {"op": "stop", "params": {"agent_id": agent_id, "name": "ppwiki"}},
                )
            )
            assert stop_res["acp_pid"] != pid_initial
            assert stop_res["conversation_id"] is not None
            conv_id_kept = stop_res["conversation_id"]

            alist = _tool_json(
                await session.call_tool("agent", {"op": "list", "params": {"created_by": "mcp"}})
            )
            assert alist["total"] == 1 and alist["closed_count"] == 1
            ag_item = alist["agents"][0]
            assert "ppwiki" not in ag_item["mcp_names"]  # _collect_mcp_names filters ref.enabled!
            assert "codegraph" in ag_item["mcp_names"] and "custom_http" in ag_item["mcp_names"]

            # Edit disk config (--e2e=2) -> mcp(op="start") reloads new args & new PID!
            (cjk_proj / ".agents" / "mcp_config.json").write_text(
                json.dumps(
                    {"mcpServers": {"ppwiki": {"command": "ppwiki", "args": ["--e2e=2"]}}}
                ),
                encoding="utf-8",
            )
            start_res = _tool_json(
                await session.call_tool(
                    "mcp",
                    {"op": "start", "params": {"agent_id": agent_id, "name": "ppwiki"}},
                )
            )
            assert start_res["acp_pid"] != stop_res["acp_pid"]
            assert start_res["conversation_id"] == conv_id_kept

            # Edit disk config (--e2e=3) -> mcp(op="reconnect", params={"name": "ppwiki"})
            # batch-reconnects ONLY current project (leaves foreign_agent_id PID untouched!)
            (cjk_proj / ".agents" / "mcp_config.json").write_text(
                json.dumps(
                    {"mcpServers": {"ppwiki": {"command": "ppwiki", "args": ["--e2e=3"]}}}
                ),
                encoding="utf-8",
            )
            batch_mcp = _tool_json(
                await session.call_tool(
                    "mcp", {"op": "reconnect", "params": {"name": "ppwiki", "interrupt": False}}
                )
            )
            assert batch_mcp["reconnected_ids"] == [agent_id]
            assert foreign_agent_id not in batch_mcp["reconnected_ids"]

            async with HubClient(hub_url) as hub_client:
                foreign_pid_after = (await hub_client.get_agent_mcps(foreign_agent_id)).acp_pid
                assert foreign_pid_after == foreign_pid_before

            # Prove via [LIST_MCPS] that the new PID actually loaded --e2e=3!
            check_turn = _tool_json(
                await session.call_tool(
                    "agent",
                    {
                        "op": "send",
                        "params": {
                            "agent_id": agent_id,
                            "prompt": "[LIST_MCPS] after batch",
                            "wait": True,
                        },
                    },
                )
            )
            pid_v3, loaded_v3 = _extract_loaded_mcps(check_turn["turn"]["assistant_markdown"])
            assert pid_v3 == batch_mcp["results"][0]["acp_pid"]
            assert loaded_v3["ppwiki"]["args"] == ["--e2e=3"]

            # 5. session(op="list" | "create" | "switch" | "compact")
            cmp_res = _tool_json(
                await session.call_tool(
                    "session",
                    {
                        "op": "compact",
                        "params": {
                            "agent_id": agent_id,
                            "focus": "keep mcp checks",
                            "wait": True,
                        },
                    },
                )
            )
            assert cmp_res["status"] == "completed"
            assert cmp_res["checkpoint"] is not None

            ses2 = _tool_json(
                await session.call_tool(
                    "session",
                    {"op": "create", "params": {"agent_id": agent_id, "title": "第二会话_OP"}},
                )
            )
            ses2_id = ses2["session_id"]
            assert ses2_id != ses1_id

            s_list = _tool_json(
                await session.call_tool(
                    "session",
                    {"op": "list", "params": {"agent_id": agent_id, "q": "第二会话"}},
                )
            )
            assert s_list["total"] == 1 and s_list["items"][0]["session_id"] == ses2_id

            switched = _tool_json(
                await session.call_tool(
                    "session",
                    {"op": "switch", "params": {"agent_id": agent_id, "session_id": ses1_id}},
                )
            )
            assert switched["active_session_id"] == ses1_id

            # 6. CLI `agy-agent mcps` + `agy-agent sessions compact` real-chain verification
            cli_cat = _run_cli(
                ["mcps", "catalog", "--cwd", str(cjk_proj), "--json"], hub_url=hub_url
            )
            assert cli_cat.returncode == 0, cli_cat.stderr
            assert any(i["name"] == "ppwiki" for i in json.loads(cli_cat.stdout)["items"])

            cli_st_ag = _run_cli(["mcps", "status", "--agent", agent_id, "--json"], hub_url=hub_url)
            assert cli_st_ag.returncode == 0, cli_st_ag.stderr
            assert json.loads(cli_st_ag.stdout)["agent_id"] == agent_id

            cli_stop = _run_cli(["mcps", "stop", agent_id, "ppwiki", "--json"], hub_url=hub_url)
            assert cli_stop.returncode == 0, cli_stop.stderr
            assert json.loads(cli_stop.stdout)["action"] == "stop"

            cli_start = _run_cli(["mcps", "start", agent_id, "ppwiki", "--json"], hub_url=hub_url)
            assert cli_start.returncode == 0, cli_start.stderr
            assert json.loads(cli_start.stdout)["action"] == "start"

            cli_rec = _run_cli(
                ["mcps", "reconnect", "--name", "ppwiki", "--cwd", str(cjk_proj), "--json"],
                hub_url=hub_url,
            )
            assert cli_rec.returncode == 0, cli_rec.stderr
            assert json.loads(cli_rec.stdout)["reconnected_ids"] == [agent_id]

            # Seed one more turn so sessions compact has uncovered turns
            cli_send_turn = _run_cli(
                ["send", agent_id, "for cli compact", "--wait", "--timeout", "10"],
                hub_url=hub_url,
            )
            assert cli_send_turn.returncode == 0
            cli_cmp = _run_cli(
                ["sessions", "compact", agent_id, "--focus", "cli focus", "--wait", "--json"],
                hub_url=hub_url,
            )
            assert cli_cmp.returncode == 0, cli_cmp.stderr
            assert json.loads(cli_cmp.stdout)["status"] == "completed"

            # 7. CLI v2 parity: usage, models, projects, sessions
            cli_usage = _run_cli(["usage", "--refresh", "--json"], hub_url=hub_url)
            assert cli_usage.returncode == 0
            cli_models = _run_cli(["models", "--refresh", "--json"], hub_url=hub_url)
            assert cli_models.returncode == 0
            cli_p_add = _run_cli(
                ["projects", "add", str(cli_proj), "--name", "CLI Proj", "--json"],
                hub_url=hub_url,
            )
            assert cli_p_add.returncode == 0
            cli_pid = json.loads(cli_p_add.stdout)["project"]["project_id"]
            cli_p_del = _run_cli(["projects", "delete", cli_pid, "--json"], hub_url=hub_url)
            assert cli_p_del.returncode == 0

            # 8. Running [HOLD]: !interrupt -> AGENT_BUSY; interrupt=True -> prewarm + resume
            held = _tool_json(
                await session.call_tool(
                    "agent",
                    {"op": "send", "params": {"agent_id": agent_id, "prompt": "[HOLD] wait test"}},
                )
            )
            hold_tid = held["turn_id"]
            w_to = _run_cli(
                ["wait", agent_id, "--turn", hold_tid, "--timeout", "1"], hub_url=hub_url
            )
            assert w_to.returncode == 124

            busy_mcp = _tool_error_text(
                await session.call_tool(
                    "mcp",
                    {
                        "op": "reconnect",
                        "params": {"agent_id": agent_id, "name": "ppwiki", "interrupt": False},
                    },
                )
            )
            assert "AGENT_BUSY" in busy_mcp

            int_mcp = _tool_json(
                await session.call_tool(
                    "mcp",
                    {
                        "op": "reconnect",
                        "params": {"agent_id": agent_id, "name": "ppwiki", "interrupt": True},
                    },
                )
            )
            assert int_mcp["interrupted_turn_id"] == hold_tid
            assert int_mcp["resumed_turn_id"] is not None
            w_res = _run_cli(
                ["wait", agent_id, "--turn", int_mcp["resumed_turn_id"], "--timeout", "10"],
                hub_url=hub_url,
            )
            assert w_res.returncode == 0

            # Cancel & crash exit code checks + close/reopen/delete
            held2 = _tool_json(
                await session.call_tool(
                    "agent",
                    {"op": "send", "params": {"agent_id": agent_id, "prompt": "[HOLD] cancel"}},
                )
            )
            assert (
                _run_cli(
                    ["wait", agent_id, "--turn", held2["turn_id"], "--timeout", "1"],
                    hub_url=hub_url,
                ).returncode
                == 124
            )
            cancelled = _tool_json(
                await session.call_tool(
                    "agent", {"op": "cancel", "params": {"agent_id": agent_id}}
                )
            )
            assert cancelled["cancelled_turn_id"] == held2["turn_id"]
            assert (
                _run_cli(
                    ["wait", agent_id, "--turn", held2["turn_id"], "--timeout", "5"],
                    hub_url=hub_url,
                ).returncode
                == 2
            )

            crashed = _tool_json(
                await session.call_tool(
                    "agent",
                    {"op": "send", "params": {"agent_id": agent_id, "prompt": "[CRASH] boom"}},
                )
            )
            w_err = _run_cli(
                ["wait", agent_id, "--turn", crashed["turn_id"], "--timeout", "5"],
                hub_url=hub_url,
            )
            assert w_err.returncode == 1 and "ACP_PROCESS_EXITED" in w_err.stderr

            assert (
                _tool_json(
                    await session.call_tool(
                        "agent", {"op": "close", "params": {"agent_id": agent_id}}
                    )
                )["status"]
                == "closed"
            )
            assert (
                _tool_json(
                    await session.call_tool(
                        "agent", {"op": "reopen", "params": {"agent_id": agent_id}}
                    )
                )["status"]
                == "idle"
            )
            assert (
                _tool_json(
                    await session.call_tool(
                        "agent", {"op": "delete", "params": {"agent_id": ag_second["agent_id"]}}
                    )
                )["deleted"]
                is True
            )

            # 9. SIGKILL crash recovery -> DAEMON_RESTARTED & zero orphans after SIGTERM
            orphan = _tool_json(
                await session.call_tool(
                    "agent",
                    {"op": "send", "params": {"agent_id": agent_id, "prompt": "[HOLD] crash"}},
                )
            )
            orphan_tid = orphan["turn_id"]
            assert (
                _run_cli(
                    ["wait", agent_id, "--turn", orphan_tid, "--timeout", "1"], hub_url=hub_url
                ).returncode
                == 124
            )

        daemon1.kill()
        await daemon1.wait()

    for pid_dir in Path("/proc").iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            cmdline = (pid_dir / "cmdline").read_bytes().decode("utf-8", errors="replace")
            if str(data_dir) in cmdline and "fake_acp.py" in cmdline:
                os.kill(int(pid_dir.name), signal.SIGKILL)
        except OSError:
            continue

    port2 = _free_port()
    hub_url2 = f"http://127.0.0.1:{port2}"
    async with _spawn_daemon(port=port2, data_dir=data_dir, gemini_dir=gemini_dir):
        w_orphan = _run_cli(
            ["wait", agent_id, "--turn", orphan_tid, "--json", "--timeout", "5"],
            hub_url=hub_url2,
        )
        assert w_orphan.returncode == 1
        assert json.loads(w_orphan.stdout)["turn"]["error_detail"]["code"] == "DAEMON_RESTARTED"

        cli_send = _run_cli(
            ["send", agent_id, "post-restart-cli", "--wait", "--timeout", "10"],
            hub_url=hub_url2,
        )
        assert cli_send.returncode == 0 and "echo: post-restart-cli" in cli_send.stdout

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
