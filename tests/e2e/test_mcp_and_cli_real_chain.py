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

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from agy_hub.mcp_bridge.server import file_uri_to_path

FAKE_ACP_SCRIPT = Path(__file__).resolve().parents[1] / "helpers" / "fake_acp.py"

_DAEMON_BOOTSTRAP = """
import asyncio, socket, sys
from pathlib import Path
import uvicorn
from agy_hub.api.app import create_app
from agy_hub.config import HubConfig
from agy_hub.logic.catalog import ModelCatalog

port = int(sys.argv[1])
data_dir = Path(sys.argv[2])
gemini_dir = Path(sys.argv[3])
fake_acp = sys.argv[4]

class _ReadyServer(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        sys.stdout.write("DAEMON_READY\\n")
        sys.stdout.flush()

def _runner(cmd, _timeout):
    import subprocess
    if "--version" in cmd:
        return subprocess.CompletedProcess(list(cmd), 0, stdout="1.5.14\\n", stderr="")
    return subprocess.CompletedProcess(
        list(cmd),
        0,
        stdout="gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)\\n",
        stderr="",
    )

cfg = HubConfig(
    host="127.0.0.1",
    port=port,
    data_dir=data_dir,
    global_gemini_dir=gemini_dir,
    control_rpc_timeout_sec=5.0,
    cancel_grace_timeout_sec=1.0,
)
app = create_app(
    cfg,
    acp_command_override=[sys.executable, "-u", fake_acp],
    model_catalog=ModelCatalog("agy", runner=_runner),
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
    *, port: int, data_dir: Path, gemini_dir: Path
) -> AsyncIterator[asyncio.subprocess.Process]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        "-c",
        _DAEMON_BOOTSTRAP,
        str(port),
        str(data_dir),
        str(gemini_dir),
        str(FAKE_ACP_SCRIPT),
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


async def test_mcp_bridge_all_11_tools_cjk_cwd_and_cli_wait_exit_codes(tmp_path: Path) -> None:
    # Verify CJK file:// URI decoding directly
    assert (
        file_uri_to_path("file:///home/spp/%E6%A1%8C%E9%9D%A2/antigravity-mcp")
        == "/home/spp/桌面/antigravity-mcp"
    )

    gemini_dir = tmp_path / "gemini"
    (gemini_dir / "config").mkdir(parents=True)
    (gemini_dir / "config" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"codegraph": {"command": "codegraph", "args": ["serve"]}}}),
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
    other_proj = tmp_path / "other_proj"
    other_proj.mkdir()

    data_dir = tmp_path / "data"
    port = _free_port()
    hub_url = f"http://127.0.0.1:{port}"

    # Verify unreachable daemon fails loudly with HUB_UNREACHABLE + agy-agent daemon hint
    down = _run_cli(["hub", "status"], hub_url=hub_url)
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
            await session.initialize()
            tools = await session.list_tools()
            tool_names = {t.name for t in tools.tools}
            assert tool_names == {
                "mcp_list_available",
                "preset_list",
                "preset_create",
                "agent_create",
                "agent_list",
                "agent_send",
                "agent_get_messages",
                "agent_cancel",
                "agent_close",
                "agent_reopen",
                "agent_delete",
            }

            # 1. mcp_list_available without cwd auto-captures CJK project directory!
            cat = _tool_json(await session.call_tool("mcp_list_available", {}))
            assert cat["cwd"] == str(cjk_proj.resolve())
            assert {i["name"] for i in cat["items"]} == {"codegraph", "ppwiki"}

            # 2. preset_create + preset_list tagged created_by='mcp'
            preset = _tool_json(
                await session.call_tool(
                    "preset_create",
                    {
                        "name": "MCP E2E Preset",
                        "tools": ["read_file"],
                        "mcp_server_names": ["codegraph"],
                    },
                )
            )
            assert preset["created_by"] == "mcp"
            plist = _tool_json(await session.call_tool("preset_list", {"created_by": "mcp"}))
            assert plist["total"] == 1

            # 3. agent_create without cwd -> auto-lands in CJK dir; explicit cwd overrides!
            ag_auto = _tool_json(
                await session.call_tool(
                    "agent_create",
                    {"name": "中文项目代理", "preset_id": preset["preset_id"]},
                )
            )
            assert ag_auto["cwd"] == str(cjk_proj.resolve())
            assert ag_auto["created_by"] == "mcp"
            agent_id = ag_auto["agent_id"]

            ag_other = _tool_json(
                await session.call_tool(
                    "agent_create",
                    {"name": "Override Dir", "cwd": str(other_proj)},
                )
            )
            assert ag_other["cwd"] == str(other_proj.resolve())

            alist = _tool_json(await session.call_tool("agent_list", {"created_by": "mcp"}))
            assert alist["total"] == 2

            # 4. agent_send (async default) + CLI `agy-agent wait` exit 0 + clean stdout/stderr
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

            # 5. CLI wait timeout -> exit 124 without killing running turn; cancel -> exit 2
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

            # 6. Subprocess crash -> CLI wait exits 1 with error on stderr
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

            # 7. close / reopen / delete via MCP
            closed = _tool_json(await session.call_tool("agent_close", {"agent_id": agent_id}))
            assert closed["status"] == "closed"
            reopened = _tool_json(await session.call_tool("agent_reopen", {"agent_id": agent_id}))
            assert reopened["status"] == "idle"
            deleted = _tool_json(
                await session.call_tool("agent_delete", {"agent_id": ag_other["agent_id"]})
            )
            assert deleted["deleted"] is True

            # 8. Start a held turn, verify it is running, then SIGKILL Daemon #1 to simulate crash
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
