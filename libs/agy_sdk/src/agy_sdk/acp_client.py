"""Pure asyncio stdio JSON-RPC 2.0 ACP client & single-source `session/update` parser."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import signal
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from agy_sdk.errors import (
    AcpError,
    AcpProcessExitedError,
    AcpRpcError,
    AcpTimeoutError,
)
from agy_sdk.runtime import normalize_version_string
from agy_sdk.types import AcpPromptResult, AcpUpdateEvent, TokenUsageSnapshot

UpdateCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


def extract_text_chunk(update: dict[str, Any]) -> str:
    """Extract streaming text delta from an ACP thought/message chunk payload."""
    content = update.get("content")
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        return str(content["text"])
    if isinstance(content, list):
        return "".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
    text = update.get("text")
    return text if isinstance(text, str) else ""


def format_tool_payload(value: Any) -> str:
    """Format raw tool input/output into a deterministic display string."""
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


def map_acp_tool_status(raw_status: Any) -> str:
    """Map ACP tool status strings onto canonical `running|ok|error|cancelled`."""
    norm = str(raw_status or "").strip().lower()
    if norm in ("completed", "ok", "succeeded", "success"):
        return "ok"
    if norm in ("failed", "error"):
        return "error"
    if norm in ("cancelled", "canceled"):
        return "cancelled"
    return "running"


def parse_acp_update(params: dict[str, Any]) -> AcpUpdateEvent | None:
    """Single authoritative parser for ACP `session/update` notifications.

    Shared by both standalone `AgyAgent` and `agy_hub.biz.agent_service.AgentService`.
    Returns None for unrecognized update kinds or empty text deltas.
    """
    update = params.get("update")
    if not isinstance(update, dict):
        update = params
    kind = str(update.get("sessionUpdate") or update.get("type") or "")

    if kind == "agent_thought_chunk":
        delta = extract_text_chunk(update)
        if not delta:
            return None
        return AcpUpdateEvent(kind="thought_delta", text=delta, raw=update)

    if kind == "agent_message_chunk":
        delta = extract_text_chunk(update)
        if not delta:
            return None
        return AcpUpdateEvent(kind="message_delta", text=delta, raw=update)

    if kind == "tool_call":
        tc_id = str(update.get("toolCallId") or "")
        name = str(update.get("title") or update.get("toolName") or update.get("kind") or "tool")
        return AcpUpdateEvent(
            kind="tool_call",
            tool_call_id=tc_id,
            tool_name=name,
            tool_status=map_acp_tool_status(update.get("status")),
            tool_args=format_tool_payload(update.get("rawInput")),
            tool_output=format_tool_payload(update.get("rawOutput")),
            raw=update,
        )

    if kind == "tool_call_update":
        tc_id = str(update.get("toolCallId") or "")
        name = str(update.get("title") or update.get("toolName") or "")
        has_status = "status" in update and update.get("status") is not None
        has_args = "rawInput" in update and update.get("rawInput") is not None
        if update.get("rawOutput") is not None:
            tool_output = format_tool_payload(update.get("rawOutput"))
        elif update.get("content") is not None:
            tool_output = extract_text_chunk(update)
        else:
            tool_output = ""
        return AcpUpdateEvent(
            kind="tool_call_update",
            tool_call_id=tc_id,
            tool_name=name,
            tool_status=map_acp_tool_status(update.get("status")) if has_status else "",
            tool_args=format_tool_payload(update.get("rawInput")) if has_args else "",
            tool_output=tool_output,
            raw=update,
        )

    if kind == "usage_update":
        in_tok = max(0, int(update.get("inputTokens") or 0))
        out_tok = max(0, int(update.get("outputTokens") or 0))
        th_tok = max(0, int(update.get("thoughtTokens") or update.get("thinkingTokens") or 0))
        used_total = max(0, int(update.get("used") or 0))
        if in_tok == 0 and out_tok == 0 and th_tok == 0 and used_total > 0:
            in_tok = used_total
        limit = max(0, int(update.get("size") or 0))
        return AcpUpdateEvent(
            kind="usage_update",
            input_tokens=in_tok,
            output_tokens=out_tok,
            thinking_tokens=th_tok,
            used_tokens=used_total,
            token_limit=limit,
            raw=update,
        )

    return None


def apply_usage_snapshot(prev: TokenUsageSnapshot, ev: AcpUpdateEvent) -> TokenUsageSnapshot:
    """Single authoritative context-usage transition rule shared by AgyAgent and AgentService.

    - Any positive usage reading (input + output + thinking > 0) directly replaces `prev` so
      automatic compaction drops and normal context reductions take effect immediately.
    - An all-zero placeholder frame preserves prior token counts while still updating `limit`.
    """
    in_tok = max(0, int(ev.input_tokens))
    out_tok = max(0, int(ev.output_tokens))
    th_tok = max(0, int(ev.thinking_tokens))
    limit = ev.token_limit if ev.token_limit > 0 else prev.limit
    if (in_tok + out_tok + th_tok) > 0:
        return TokenUsageSnapshot(input=in_tok, output=out_tok, thinking=th_tok, limit=limit)
    return TokenUsageSnapshot(
        input=prev.input,
        output=prev.output,
        thinking=prev.thinking,
        limit=limit,
    )


class AcpClient:
    """Manages one isolated `agy acp --stdio` process with split control/prompt timeouts."""

    def __init__(
        self,
        *,
        agy_bin: str,
        profile_dir: Path,
        agent_id: str,
        custom_agent: str | None,
        control_rpc_timeout_sec: float = 30.0,
        terminate_grace_sec: float = 2.0,
        command_override: Sequence[str] | None = None,
    ) -> None:
        self._agy_bin = agy_bin
        self._profile_dir = profile_dir
        self._agent_id = agent_id
        self._custom_agent = custom_agent
        self._control_rpc_timeout_sec = control_rpc_timeout_sec
        self._terminate_grace_sec = terminate_grace_sec
        self._command_override = list(command_override) if command_override is not None else None

        self._proc: asyncio.subprocess.Process | None = None
        self._pgid: int | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._stderr_lines: deque[str] = deque(maxlen=50)
        self._on_update: UpdateCallback | None = None
        self._server_version: str | None = None
        self._closed = False

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and not self._closed

    @property
    def server_version(self) -> str | None:
        return self._server_version

    @property
    def custom_agent(self) -> str | None:
        return self._custom_agent

    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr_lines).strip()

    def build_argv(self) -> list[str]:
        prefix = (
            list(self._command_override)
            if self._command_override is not None
            else [self._agy_bin, "acp"]
        )
        argv = [
            *prefix,
            "--stdio",
            "--gemini-dir",
            str(self._profile_dir),
            "--dangerously-skip-permissions",
        ]
        if self._custom_agent:
            argv.extend(["--agent", self._custom_agent])
        return argv

    async def start(self) -> None:
        if self.is_alive:
            return
        self._closed = False
        self._server_version = None
        argv = self.build_argv()
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=4 * 1024 * 1024,
            )
        except OSError as exc:
            raise AcpError(
                f"Failed to start ACP process ({argv[0]}): {exc}",
                code="ACP_START_FAILED",
                details={"argv": argv, "cause": str(exc)},
            ) from exc

        with suppress(ProcessLookupError, OSError):
            self._pgid = os.getpgid(self._proc.pid)
        self._stdout_task = asyncio.create_task(
            self._stdout_loop(), name=f"acp-out-{self._agent_id}"
        )
        self._stderr_task = asyncio.create_task(
            self._stderr_loop(), name=f"acp-err-{self._agent_id}"
        )

    async def initialize(self) -> dict[str, Any]:
        result = await self._request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientInfo": {"name": "agy-sdk", "version": "0.2.0"},
            },
            timeout_sec=self._control_rpc_timeout_sec,
        )
        agent_info = result.get("agentInfo")
        if isinstance(agent_info, dict):
            raw_ver = agent_info.get("version")
            if isinstance(raw_ver, str):
                self._server_version = normalize_version_string(raw_ver)
        return result

    async def session_new(
        self,
        *,
        cwd: str,
        mcp_servers: list[dict[str, Any]] | None = None,
    ) -> str:
        result = await self._request(
            "session/new",
            {"cwd": cwd, "mcpServers": mcp_servers if mcp_servers is not None else []},
            timeout_sec=self._control_rpc_timeout_sec,
        )
        session_id = result.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise AcpError(f"ACP session/new did not return a valid sessionId: {result!r}")
        return session_id

    async def session_resume(
        self,
        *,
        session_id: str,
        cwd: str,
        mcp_servers: list[dict[str, Any]] | None = None,
    ) -> str:
        result = await self._request(
            "session/resume",
            {
                "sessionId": session_id,
                "cwd": cwd,
                "mcpServers": mcp_servers if mcp_servers is not None else [],
            },
            timeout_sec=self._control_rpc_timeout_sec,
        )
        resumed_id = result.get("sessionId") or session_id
        return str(resumed_id)

    async def session_set_model(self, *, session_id: str, model_id: str) -> None:
        await self._request(
            "session/set_model",
            {"sessionId": session_id, "modelId": model_id},
            timeout_sec=self._control_rpc_timeout_sec,
        )

    async def session_close(self, *, session_id: str) -> None:
        await self._request(
            "session/close",
            {"sessionId": session_id},
            timeout_sec=self._control_rpc_timeout_sec,
        )

    async def session_prompt(
        self,
        *,
        session_id: str,
        prompt_text: str,
        on_update: UpdateCallback | None = None,
        max_turn_timeout_sec: float | None = None,
    ) -> AcpPromptResult:
        """Run a prompt turn without the 30s control timeout (optional max_turn_timeout_sec)."""
        prev_callback = self._on_update
        self._on_update = on_update
        try:
            result = await self._request(
                "session/prompt",
                {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": prompt_text}],
                },
                timeout_sec=max_turn_timeout_sec,
            )
            stop_reason = str(result.get("stopReason") or "end_turn")
            return AcpPromptResult(stop_reason=stop_reason, raw_result=result)
        finally:
            self._on_update = prev_callback

    async def session_cancel(self, *, session_id: str) -> None:
        """Send JSON-RPC session/cancel notification without waiting for prompt settlement."""
        await self._send_json(
            {
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": {"sessionId": session_id},
            }
        )

    async def close(self, *, force: bool = False) -> None:
        """Terminate the subprocess process-group cleanly (SIGTERM -> grace -> SIGKILL)."""
        self._closed = True
        proc = self._proc
        if proc is None:
            return

        if proc.stdin is not None and not proc.stdin.is_closing():
            with suppress(OSError):
                proc.stdin.close()

        if proc.returncode is None:
            self._signal_process_group(signal.SIGKILL if force else signal.SIGTERM)
            if not force:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=self._terminate_grace_sec)
                except TimeoutError:
                    self._signal_process_group(signal.SIGKILL)
            with suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=2.0)

        for task in (self._stdout_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task

        self._fail_pending(AcpProcessExitedError(proc.returncode, self.stderr_tail))
        self._proc = None
        self._pgid = None
        self._stdout_task = None
        self._stderr_task = None
        self._server_version = None

    def _signal_process_group(self, sig: signal.Signals) -> None:
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        if self._pgid is not None:
            with suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(self._pgid, sig)
                return
        with suppress(ProcessLookupError, OSError):
            proc.send_signal(sig)

    async def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout_sec: float | None,
    ) -> dict[str, Any]:
        if not self.is_alive:
            raise AcpProcessExitedError(
                self._proc.returncode if self._proc else None, self.stderr_tail
            )

        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut

        try:
            await self._send_json(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            )
            if timeout_sec is not None:
                return await asyncio.wait_for(fut, timeout=timeout_sec)
            return await fut
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            raise AcpTimeoutError(
                f"ACP RPC '{method}' timed out after {timeout_sec}s",
                details={"method": method, "timeout_sec": timeout_sec},
            ) from exc
        finally:
            self._pending.pop(req_id, None)

    async def _send_json(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise AcpProcessExitedError(proc.returncode if proc else None, self.stderr_tail)
        encoded = (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        async with self._write_lock:
            try:
                proc.stdin.write(encoded)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                raise AcpProcessExitedError(proc.returncode, self.stderr_tail) from exc

    async def _stdout_loop(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        try:
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    await self._dispatch_message(msg)
        finally:
            if proc.returncode is None:
                with suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=0.5)
            self._fail_pending(AcpProcessExitedError(proc.returncode, self.stderr_tail))

    async def _stderr_loop(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stderr is not None
        while True:
            raw_line = await proc.stderr.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip()
            if line:
                self._stderr_lines.append(line)

    async def _dispatch_message(self, msg: dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        has_method = isinstance(msg.get("method"), str)

        if has_id and not has_method:
            raw_id = msg["id"]
            if isinstance(raw_id, int):
                fut = self._pending.pop(raw_id, None)
                if fut is not None and not fut.done():
                    if "error" in msg and msg["error"] is not None:
                        err = msg["error"]
                        code = int(err.get("code", -32000)) if isinstance(err, dict) else -32000
                        message = (
                            str(err.get("message", "Unknown RPC error"))
                            if isinstance(err, dict)
                            else str(err)
                        )
                        data = err.get("data") if isinstance(err, dict) else None
                        fut.set_exception(AcpRpcError(code, message, data))
                    else:
                        result = msg.get("result")
                        fut.set_result(result if isinstance(result, dict) else {"value": result})
            return

        if has_method and not has_id:
            method = str(msg["method"])
            params = msg.get("params")
            if method == "session/update" and isinstance(params, dict) and self._on_update:
                maybe_coro = self._on_update(params)
                if inspect.isawaitable(maybe_coro):
                    await maybe_coro
            return

        if has_method and has_id:
            await self._handle_server_request(msg["id"], str(msg["method"]), msg.get("params"))

    async def _handle_server_request(self, req_id: Any, method: str, params: Any) -> None:
        if method == "session/request_permission" and isinstance(params, dict):
            options = params.get("options")
            option_id: str | None = None
            if isinstance(options, list):
                for opt in options:
                    if isinstance(opt, dict) and str(opt.get("kind", "")).startswith("allow"):
                        option_id = str(opt.get("optionId") or opt.get("id") or "")
                        if option_id:
                            break
            outcome: dict[str, Any] = (
                {"outcome": "selected", "optionId": option_id}
                if option_id
                else {"outcome": "cancelled"}
            )
            with suppress(AcpError):
                await self._send_json(
                    {"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}}
                )
            return

        with suppress(AcpError):
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
                }
            )

    def _fail_pending(self, exc: Exception) -> None:
        for req_id in list(self._pending.keys()):
            fut = self._pending.pop(req_id, None)
            if fut is not None and not fut.done():
                fut.set_exception(exc)
