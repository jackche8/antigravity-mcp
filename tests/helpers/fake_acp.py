"""Lightweight real stdio JSON-RPC 2.0 ACP test server (zero sleeps, event-driven).

Accepts the same CLI flags as `agy acp`:
  --stdio --gemini-dir <dir> --agent <id> --dangerously-skip-permissions
Plus test-only flag:
  --hang-method <rpc_method>   (intentionally never replies to that control RPC)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any


class FakeAcpServer:
    def __init__(
        self,
        gemini_dir: Path,
        agent_id: str,
        hang_method: str | None,
        version_file: Path | None = None,
    ) -> None:
        self._gemini_dir = gemini_dir
        self._agent_id = agent_id
        self._hang_method = hang_method
        self._server_version = self._read_boot_version(version_file)
        self._state_path = gemini_dir / "fake_acp_sessions.json"
        self._sessions: dict[str, dict[str, Any]] = self._load_sessions()
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._permission_futures: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next_server_req_id = 10000
        self._tasks: set[asyncio.Task[None]] = set()
        self._loaded_mcps: dict[str, dict[str, Any]] = {}

    def _read_profile_mcps(self) -> dict[str, dict[str, Any]]:
        """Read enabled MCP server entries from isolated `<gemini_dir>/config/mcp_config.json`."""
        cfg_path = self._gemini_dir / "config" / "mcp_config.json"
        if not cfg_path.is_file():
            return {}
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        servers = raw.get("mcpServers") if isinstance(raw, dict) else None
        if not isinstance(servers, dict):
            return {}
        enabled_mcps: dict[str, dict[str, Any]] = {}
        for name, cfg in servers.items():
            if not isinstance(cfg, dict):
                continue
            if bool(cfg.get("disabled", False)):
                continue
            enabled_mcps[str(name)] = cfg
        return enabled_mcps

    async def _hold_if_requested(self, cfg: dict[str, Any]) -> None:
        """Deterministic TCP-gated hold for __HOLD_MCP__ tests (zero sleeps)."""
        args = cfg.get("args")
        port_raw = args[0] if isinstance(args, list) and args else None
        if port_raw is None:
            return
        port = int(str(port_raw))
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(f"{os.getpid()}\n".encode())
            await writer.drain()
            await reader.read(1)
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    @staticmethod
    def _read_boot_version(version_file: Path | None) -> str:
        """Read simulated binary version ONCE at subprocess startup."""
        if version_file is not None and version_file.is_file():
            try:
                for line in version_file.read_text(encoding="utf-8").splitlines():
                    cleaned = line.strip()
                    if cleaned:
                        return cleaned
            except OSError:
                pass
        return "0.0.1-test"

    def _load_sessions(self) -> dict[str, dict[str, Any]]:
        if self._state_path.is_file():
            try:
                data = json.loads(self._state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError):
                pass
        return {}

    def _save_sessions(self) -> None:
        self._gemini_dir.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(json.dumps(self._sessions), encoding="utf-8")

    def _emit(self, payload: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stdout.flush()

    def _reply(self, req_id: Any, result: dict[str, Any]) -> None:
        self._emit({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _reply_error(self, req_id: Any, code: int, message: str) -> None:
        self._emit({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    def _notify_update(self, session_id: str, update: dict[str, Any]) -> None:
        self._emit(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": session_id, "update": update},
            }
        )

    async def handle_line(self, line: str) -> None:
        msg = json.loads(line)
        if not isinstance(msg, dict):
            return

        # Response to server-initiated request (e.g. session/request_permission)
        if "id" in msg and "method" not in msg:
            raw_id = msg["id"]
            if isinstance(raw_id, int):
                fut = self._permission_futures.pop(raw_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(msg.get("result") or {})
            return

        method = str(msg.get("method") or "")
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if self._hang_method and method == self._hang_method:
            return

        if method == "initialize":
            self._loaded_mcps = self._read_profile_mcps()
            for mcp_name, mcp_cfg in self._loaded_mcps.items():
                cmd_val = str(mcp_cfg.get("command") or "").strip()
                url_val = str(mcp_cfg.get("url") or "").strip()
                if cmd_val == "__HOLD_MCP__":
                    await self._hold_if_requested(mcp_cfg)
                if cmd_val == "__FAIL_MCP__" or url_val == "http://fail-mcp.invalid":
                    self._reply_error(
                        req_id,
                        -32010,
                        f"Failed to initialize MCP server '{mcp_name}': simulated startup failure",
                    )
                    return
            self._reply(
                req_id,
                {
                    "protocolVersion": 1,
                    "agentCapabilities": {
                        "loadSession": True,
                        "sessionCapabilities": {"resume": {}, "close": {}, "load": {}},
                    },
                    "agentInfo": {"name": "Fake ACP Server", "version": self._server_version},
                },
            )
            return

        if method == "session/new":
            sid = f"ses_{uuid.uuid4().hex[:10]}"
            self._sessions[sid] = {
                "cwd": params.get("cwd", ""),
                "model": "gemini-4-neon-xhigh",
                "turns": 0,
                "resume_fail": False,
                "agent_id": self._agent_id,
            }
            self._save_sessions()
            self._reply(req_id, {"sessionId": sid})
            return

        if method == "session/resume":
            sid = str(params.get("sessionId") or "")
            meta = self._sessions.get(sid)
            if meta is None or meta.get("resume_fail"):
                self._reply_error(req_id, -32001, f"Session '{sid}' cannot be resumed")
                return
            self._reply(req_id, {"sessionId": sid})
            return

        if method == "session/set_model":
            sid = str(params.get("sessionId") or "")
            model_id = str(params.get("modelId") or "")
            if sid in self._sessions:
                self._sessions[sid]["model"] = model_id
                self._save_sessions()
            self._reply(req_id, {"modelId": model_id})
            return

        if method == "session/close":
            sid = str(params.get("sessionId") or "")
            self._sessions.pop(sid, None)
            self._save_sessions()
            self._reply(req_id, {"closed": True})
            return

        if method == "session/cancel":
            sid = str(params.get("sessionId") or "")
            ev = self._cancel_events.get(sid)
            if ev is not None:
                ev.set()
            return

        if method == "session/prompt":
            task = asyncio.create_task(self._run_prompt(req_id, params))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return

        if req_id is not None:
            self._reply_error(req_id, -32601, f"Method not found: {method}")

    async def _run_prompt(self, req_id: Any, params: dict[str, Any]) -> None:
        sid = str(params.get("sessionId") or "")
        meta = self._sessions.get(sid)
        if meta is None:
            self._reply_error(req_id, -32002, f"Unknown sessionId: {sid}")
            return

        prompt_items = params.get("prompt") or []
        prompt_text = ""
        if isinstance(prompt_items, list):
            parts = [str(p.get("text", "")) for p in prompt_items if isinstance(p, dict)]
            prompt_text = "\n".join(parts)

        meta["turns"] = int(meta.get("turns", 0)) + 1
        turn_no = meta["turns"]
        model = str(meta.get("model", "gemini-4-neon-xhigh"))
        if "[RESUME_FAIL]" in prompt_text:
            meta["resume_fail"] = True
        self._save_sessions()

        cancel_ev = asyncio.Event()
        self._cancel_events[sid] = cancel_ev

        try:
            if "[CRASH]" in prompt_text:
                self._notify_update(
                    sid,
                    {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": "About to crash..."},
                    },
                )
                sys.stderr.write("fake_acp: simulated fatal crash\n")
                sys.stderr.flush()
                os._exit(2)

            if "[IGNORE_CANCEL]" in prompt_text:
                self._notify_update(
                    sid,
                    {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": "Ignoring cancel forever"},
                    },
                )
                never = asyncio.Event()
                await never.wait()
                return

            if "[HOLD]" in prompt_text:
                self._notify_update(
                    sid,
                    {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": "Holding turn until cancelled"},
                    },
                )
                self._notify_update(
                    sid,
                    {
                        "sessionUpdate": "tool_call",
                        "toolCallId": f"tc_hold_{turn_no}",
                        "title": "run_command",
                        "status": "in_progress",
                        "rawInput": {"command": "hold"},
                    },
                )
                await cancel_ev.wait()
                self._notify_update(
                    sid,
                    {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": f"tc_hold_{turn_no}",
                        "status": "cancelled",
                        "rawOutput": "cancelled by session/cancel",
                    },
                )
                self._reply(req_id, {"stopReason": "cancelled"})
                return

            if "[PERMISSION]" in prompt_text:
                perm_id = self._next_server_req_id
                self._next_server_req_id += 1
                loop = asyncio.get_running_loop()
                fut: asyncio.Future[dict[str, Any]] = loop.create_future()
                self._permission_futures[perm_id] = fut
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": perm_id,
                        "method": "session/request_permission",
                        "params": {
                            "sessionId": sid,
                            "options": [{"optionId": "allow_once", "kind": "allow_once"}],
                        },
                    }
                )
                perm_res = await fut
                outcome = perm_res.get("outcome", {})
                self._notify_update(
                    sid,
                    {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {
                            "type": "text",
                            "text": f"permission={outcome.get('optionId', 'none')}",
                        },
                    },
                )
                self._reply(req_id, {"stopReason": "end_turn"})
                return

            self._notify_update(
                sid,
                {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": f"Thinking about: {prompt_text[:40]}"},
                },
            )

            if "[TOOL]" in prompt_text:
                tc_id = f"tc_{turn_no}"
                self._notify_update(
                    sid,
                    {
                        "sessionUpdate": "tool_call",
                        "toolCallId": tc_id,
                        "title": "read_file",
                        "status": "in_progress",
                        "rawInput": {"path": "README.md"},
                    },
                )
                self._notify_update(
                    sid,
                    {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": tc_id,
                        "status": "completed",
                        "rawOutput": "README content ok",
                    },
                )

            reply_text = f"[{model}|turn={turn_no}] echo: {prompt_text}"
            if "[LIST_MCPS]" in prompt_text:
                mcps_json = json.dumps(self._loaded_mcps, sort_keys=True, ensure_ascii=False)
                reply_text += f"\n[MCPS pid={os.getpid()} loaded={mcps_json}]"
            if "[TOOL]" in prompt_text:
                reply_text += (
                    "\n\n| Module | Status | Notes |\n"
                    "| :--- | :---: | ---: |\n"
                    "| markdown | ~~old~~ **ok** | 100% |\n"
                    "| sandbox | safe | 0 xss |\n\n"
                    "```html\n"
                    '<section class="preview-card"><h3>HTML Preview OK</h3>'
                    "<script>window.__xss=2</script></section>\n"
                    "```\n\n"
                    "<script>window.__xss=1</script>"
                )
            self._notify_update(
                sid,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": reply_text},
                },
            )
            if "[USAGE_DROP]" in prompt_text:
                self._notify_update(
                    sid,
                    {
                        "sessionUpdate": "usage_update",
                        "used": 530000,
                        "size": 1048576,
                    },
                )
                self._notify_update(
                    sid,
                    {
                        "sessionUpdate": "usage_update",
                        "used": 53700,
                        "size": 1048576,
                    },
                )
            elif "[USAGE_ZERO]" in prompt_text:
                self._notify_update(
                    sid,
                    {
                        "sessionUpdate": "usage_update",
                        "used": 0,
                        "size": 1048576,
                    },
                )
            else:
                self._notify_update(
                    sid,
                    {
                        "sessionUpdate": "usage_update",
                        "used": 100 * turn_no,
                        "size": 200000,
                        "inputTokens": 60 * turn_no,
                        "outputTokens": 30 * turn_no,
                        "thoughtTokens": 10 * turn_no,
                    },
                )
            self._reply(req_id, {"stopReason": "end_turn"})
        finally:
            if self._cancel_events.get(sid) is cancel_ev:
                self._cancel_events.pop(sid, None)


async def _serve(args: argparse.Namespace) -> None:
    server = FakeAcpServer(
        gemini_dir=Path(args.gemini_dir),
        agent_id=args.agent,
        hang_method=args.hang_method,
        version_file=Path(args.version_file) if args.version_file else None,
    )
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=4 * 1024 * 1024)
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)

    while True:
        raw = await reader.readline()
        if not raw:
            break
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        await server.handle_line(line)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stdio", action="store_true")
    parser.add_argument("--gemini-dir", required=True)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--dangerously-skip-permissions", action="store_true")
    parser.add_argument("--hang-method", default=None)
    parser.add_argument("--version-file", default=None)
    args = parser.parse_args()
    asyncio.run(_serve(args))


if __name__ == "__main__":
    main()
