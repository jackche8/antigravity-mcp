"""Pure asyncio stdio JSON-RPC 2.0 client for `agy acp` subprocesses."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import signal
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

UpdateCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


class AcpError(Exception):
    """Base error for ACP JSON-RPC and subprocess failures."""


class AcpRpcError(AcpError):
    """Structured JSON-RPC error returned by `agy acp`."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"ACP JSON-RPC error {code}: {message}")
        self.code = code
        self.rpc_message = message
        self.data = data


class AcpTimeoutError(AcpError):
    """Raised when a bounded control RPC exceeds its timeout."""


class AcpProcessExitedError(AcpError):
    """Raised when the `agy acp` subprocess closes stdout or exits unexpectedly."""

    def __init__(self, returncode: int | None, stderr_tail: str = "") -> None:
        detail = f" (stderr: {stderr_tail})" if stderr_tail else ""
        super().__init__(f"agy acp process exited with code {returncode}{detail}")
        self.returncode = returncode
        self.stderr_tail = stderr_tail


@dataclass(frozen=True)
class AcpPromptResult:
    stop_reason: str
    raw_result: dict[str, Any]


class AcpClient:
    """Manages one isolated `agy acp --stdio` process with split control/prompt timeouts."""

    def __init__(
        self,
        *,
        agy_bin: str,
        profile_dir: Path,
        agent_id: str,
        control_rpc_timeout_sec: float = 30.0,
        terminate_grace_sec: float = 2.0,
        command_override: Sequence[str] | None = None,
    ) -> None:
        self._agy_bin = agy_bin
        self._profile_dir = profile_dir
        self._agent_id = agent_id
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
        self._closed = False

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and not self._closed

    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr_lines).strip()

    def build_argv(self) -> list[str]:
        prefix = (
            list(self._command_override)
            if self._command_override is not None
            else [self._agy_bin, "acp"]
        )
        return [
            *prefix,
            "--stdio",
            "--gemini-dir",
            str(self._profile_dir),
            "--agent",
            self._agent_id,
            "--dangerously-skip-permissions",
        ]

    async def start(self) -> None:
        if self.is_alive:
            return
        self._closed = False
        argv = self.build_argv()
        self._proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=4 * 1024 * 1024,
        )
        with suppress(ProcessLookupError, OSError):
            self._pgid = os.getpgid(self._proc.pid)
        self._stdout_task = asyncio.create_task(
            self._stdout_loop(), name=f"acp-out-{self._agent_id}"
        )
        self._stderr_task = asyncio.create_task(
            self._stderr_loop(), name=f"acp-err-{self._agent_id}"
        )

    async def initialize(self) -> dict[str, Any]:
        return await self._request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientInfo": {"name": "agy-hub", "version": "0.1.0"},
            },
            timeout_sec=self._control_rpc_timeout_sec,
        )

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
                f"ACP RPC '{method}' timed out after {timeout_sec}s"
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

        # Response to a client request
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

        # Notification from server (e.g. session/update)
        if has_method and not has_id:
            method = str(msg["method"])
            params = msg.get("params")
            if method == "session/update" and isinstance(params, dict) and self._on_update:
                maybe_coro = self._on_update(params)
                if inspect.isawaitable(maybe_coro):
                    await maybe_coro
            return

        # Server-initiated JSON-RPC request (defensive permission handler)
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
