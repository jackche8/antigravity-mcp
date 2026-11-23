"""High-level standalone AgyAgent facade (zero-side-effect init, async + persistent-loop sync)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Coroutine
from contextlib import suppress
from pathlib import Path
from typing import Any, TypeVar

from agy_sdk.acp_client import AcpClient, parse_acp_update
from agy_sdk.callbacks import CallbackManager, notify_state_owner
from agy_sdk.catalog import DEFAULT_MODEL
from agy_sdk.errors import AcpError, AcpRpcError, AgySdkError, AgyValidationError
from agy_sdk.profile_store import ProfileStore
from agy_sdk.types import (
    AgyAgentConfig,
    TokenUsageSnapshot,
    ToolCallSnapshot,
    TurnResult,
)

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


def _assert_not_in_running_loop() -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise AgySdkError(
        "SYNC_CALL_IN_ASYNC_LOOP",
        "Cannot invoke *_sync() while an asyncio event loop is running; "
        "await the corresponding async method instead.",
    )


class AgyAgent:
    """Standalone persistent `agy acp` agent wrapper with CallbackManager & StateOwner hooks.

    Construction (`__init__`) is strictly side-effect-free: no directories are created, no
    subprocess is spawned, and no background thread is started until the first operation.
    """

    def __init__(
        self,
        config: AgyAgentConfig,
        *,
        callbacks: CallbackManager | None = None,
        state_owner: Any | None = None,
    ) -> None:
        self._config = config
        self._agent_id = config.agent_id.strip() or f"sdk_{uuid.uuid4().hex[:12]}"
        self._name = config.name.strip() or self._agent_id
        self._cwd = Path(config.cwd)
        self._model = (config.model or DEFAULT_MODEL).strip() or DEFAULT_MODEL
        self._session_id: str | None = config.session_id
        self._callbacks = callbacks if callbacks is not None else CallbackManager()
        self._state_owner = state_owner

        self._client: AcpClient | None = None
        self._profile_store: ProfileStore | None = None
        self._owned_temp_profiles_dir: Path | None = None
        self._profile_built = False
        self._busy = False
        self._last_usage = TokenUsageSnapshot()

        # Lazy single dedicated daemon thread holding one persistent event loop for *_sync() APIs.
        self._bg_lock = threading.Lock()
        self._bg_loop: asyncio.AbstractEventLoop | None = None
        self._bg_thread: threading.Thread | None = None

    @property
    def agent_id(self) -> str:
        return self._agent_id

    @property
    def model(self) -> str:
        return self._model

    @property
    def session_id(self) -> str | None:
        return self._session_id

    @property
    def callbacks(self) -> CallbackManager:
        return self._callbacks

    @property
    def is_running(self) -> bool:
        return self._busy

    @property
    def is_alive(self) -> bool:
        return self._client is not None and self._client.is_alive

    # ------------------------------------------------------------------
    # Internal Lifecycle & Event Emission
    # ------------------------------------------------------------------

    def _ensure_profile_dir(self) -> Path:
        if self._profile_store is None:
            if self._config.profiles_dir is not None:
                profiles_root = Path(self._config.profiles_dir)
            else:
                self._owned_temp_profiles_dir = Path(
                    tempfile.mkdtemp(prefix=f"agy_sdk_{self._agent_id}_")
                )
                profiles_root = self._owned_temp_profiles_dir
            global_dir = (
                Path(self._config.global_gemini_dir)
                if self._config.global_gemini_dir is not None
                else Path.home() / ".gemini"
            )
            self._profile_store = ProfileStore(profiles_root, global_dir)

        if not self._profile_built:
            prof_dir = self._profile_store.build_profile(
                agent_id=self._agent_id,
                name=self._name,
                cwd=self._cwd,
                system_prompt=self._config.system_prompt,
                exclude_default_components=self._config.exclude_default_components,
                tools=self._config.tools,
                inherit_mcp=self._config.inherit_mcp,
                catalog_refs=self._config.catalog_refs,
                mcp_servers=self._config.mcp_servers,
            )
            self._profile_built = True
            return prof_dir
        return self._profile_store.profile_dir(self._agent_id)

    async def _emit(
        self,
        event_name: str,
        payload: dict[str, Any],
        on_event: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> None:
        await self._callbacks.dispatch_async(event_name, payload)
        if on_event is not None:
            try:
                res = on_event(event_name, payload)
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.exception("Per-call on_event listener for %r raised; continuing", event_name)
        await notify_state_owner(self._state_owner, "on_event", event_name, payload)

    async def _ensure_client_started(self) -> AcpClient:
        if self._client is not None and self._client.is_alive:
            return self._client

        profile_dir = self._ensure_profile_dir()
        client = AcpClient(
            agy_bin=self._config.agy_bin,
            profile_dir=profile_dir,
            agent_id=self._agent_id,
            control_rpc_timeout_sec=self._config.control_rpc_timeout_sec,
            terminate_grace_sec=self._config.terminate_grace_sec,
            command_override=self._config.command_override,
        )
        try:
            await client.start()
            await client.initialize()
            self._client = client
            return client
        except BaseException:
            close_task = asyncio.create_task(client.close(force=True))
            with suppress(BaseException):
                await asyncio.shield(close_task)
            raise

    async def _ensure_session(
        self,
        *,
        on_event: Callable[[str, dict[str, Any]], Any] | None = None,
    ) -> tuple[AcpClient, str]:
        if self._client is not None and self._client.is_alive and self._session_id:
            return self._client, self._session_id

        client = await self._ensure_client_started()
        resolved_cwd = str(self._cwd.expanduser().resolve())
        try:
            if self._session_id:
                try:
                    sid = await client.session_resume(
                        session_id=self._session_id, cwd=resolved_cwd, mcp_servers=[]
                    )
                except AcpRpcError as exc:
                    old_sid = self._session_id
                    sid = await client.session_new(cwd=resolved_cwd, mcp_servers=[])
                    self._session_id = sid
                    await self._emit(
                        "on_session_recreated",
                        {
                            "agent_id": self._agent_id,
                            "old_session_id": old_sid,
                            "new_session_id": sid,
                            "reason": exc.message,
                        },
                        on_event=on_event,
                    )
            else:
                sid = await client.session_new(cwd=resolved_cwd, mcp_servers=[])
                self._session_id = sid

            await client.session_set_model(session_id=sid, model_id=self._model)
            return client, sid
        except BaseException:
            if self._client is client:
                self._client = None
            close_task = asyncio.create_task(client.close(force=True))
            with suppress(BaseException):
                await asyncio.shield(close_task)
            raise

    # ------------------------------------------------------------------
    # Async Public API
    # ------------------------------------------------------------------

    async def send(
        self,
        prompt: str,
        *,
        on_event: Callable[[str, dict[str, Any]], Any] | None = None,
        max_turn_timeout_sec: float | None = None,
    ) -> TurnResult:
        """Send a prompt turn, streaming CallbackManager / on_event / StateOwner hooks."""
        cleaned = prompt.strip()
        if not cleaned:
            raise AgyValidationError("EMPTY_PROMPT", "Prompt must not be empty.")
        if self._busy:
            raise AgySdkError(
                "AGENT_BUSY",
                f"Agent '{self._agent_id}' is already executing a turn; cancel or await first.",
                details={"agent_id": self._agent_id, "session_id": self._session_id},
            )

        self._busy = True
        started = time.monotonic()
        thinking_chunks: list[str] = []
        text_chunks: list[str] = []
        tool_calls: dict[str, ToolCallSnapshot] = {}
        tool_order: list[str] = []
        tool_starts: dict[str, float] = {}
        usage = self._last_usage
        status = "error"
        stop_reason = "error"
        error_code: str | None = None
        error_message: str | None = None

        try:
            client, sid = await self._ensure_session(on_event=on_event)
            start_payload = {
                "agent_id": self._agent_id,
                "session_id": sid,
                "model": self._model,
                "prompt": cleaned,
            }
            await notify_state_owner(
                self._state_owner,
                "on_turn_started",
                agent_id=self._agent_id,
                session_id=sid,
                prompt=cleaned,
            )
            await self._emit("on_turn_start", start_payload, on_event=on_event)

            async def _handle_update(params: dict[str, Any]) -> None:
                nonlocal usage
                ev = parse_acp_update(params)
                if ev is None:
                    return

                if ev.kind == "thought_delta":
                    thinking_chunks.append(ev.text)
                    await self._emit(
                        "on_thought_delta",
                        {"agent_id": self._agent_id, "session_id": sid, "delta": ev.text},
                        on_event=on_event,
                    )
                    return

                if ev.kind == "message_delta":
                    text_chunks.append(ev.text)
                    await self._emit(
                        "on_text_delta",
                        {"agent_id": self._agent_id, "session_id": sid, "delta": ev.text},
                        on_event=on_event,
                    )
                    return

                if ev.kind == "tool_call":
                    tc_id = ev.tool_call_id or f"tc_{len(tool_order) + 1}"
                    tool_starts[tc_id] = time.monotonic()
                    snap = ToolCallSnapshot(
                        id=tc_id,
                        tool_name=ev.tool_name or "tool",
                        status=ev.tool_status or "running",
                        args=ev.tool_args,
                        output=ev.tool_output,
                    )
                    if tc_id not in tool_calls:
                        tool_order.append(tc_id)
                    tool_calls[tc_id] = snap
                    await self._emit(
                        "on_tool_call",
                        {"agent_id": self._agent_id, "session_id": sid, "tool_call": snap},
                        on_event=on_event,
                    )
                    return

                if ev.kind == "tool_call_update":
                    tc_id = ev.tool_call_id or (tool_order[-1] if tool_order else "tc_1")
                    prev = tool_calls.get(tc_id)
                    elapsed_tc = (
                        max(0, int((time.monotonic() - tool_starts[tc_id]) * 1000))
                        if tc_id in tool_starts
                        else 0
                    )
                    snap = ToolCallSnapshot(
                        id=tc_id,
                        tool_name=ev.tool_name or (prev.tool_name if prev else "tool"),
                        status=ev.tool_status or (prev.status if prev else "running"),
                        args=ev.tool_args if ev.tool_args else (prev.args if prev else ""),
                        output=ev.tool_output if ev.tool_output else (prev.output if prev else ""),
                        duration_ms=elapsed_tc,
                    )
                    if tc_id not in tool_calls:
                        tool_order.append(tc_id)
                    tool_calls[tc_id] = snap
                    await self._emit(
                        "on_tool_update",
                        {"agent_id": self._agent_id, "session_id": sid, "tool_call": snap},
                        on_event=on_event,
                    )
                    return

                if ev.kind == "usage_update":
                    usage = TokenUsageSnapshot(
                        input=max(usage.input, ev.input_tokens),
                        output=max(usage.output, ev.output_tokens),
                        thinking=max(usage.thinking, ev.thinking_tokens),
                        limit=ev.token_limit or usage.limit,
                    )
                    self._last_usage = usage
                    await self._emit(
                        "on_usage",
                        {"agent_id": self._agent_id, "session_id": sid, "usage": usage},
                        on_event=on_event,
                    )

            prompt_res = await client.session_prompt(
                session_id=sid,
                prompt_text=cleaned,
                on_update=_handle_update,
                max_turn_timeout_sec=max_turn_timeout_sec,
            )
            stop_reason = prompt_res.stop_reason
            if stop_reason.lower() in ("cancelled", "canceled"):
                status = "cancelled"
            else:
                status = "completed"
        except AcpError as exc:
            status = "error"
            stop_reason = "error"
            error_code = exc.code
            error_message = exc.message
            # Evict broken subprocess so subsequent calls respawn cleanly.
            dead = self._client
            self._client = None
            if dead is not None:
                with suppress(Exception):
                    await dead.close(force=True)
        except asyncio.CancelledError:
            dead = self._client
            self._client = None
            if dead is not None:
                close_task = asyncio.create_task(dead.close(force=True))
                with suppress(BaseException):
                    await asyncio.shield(close_task)
            raise
        finally:
            self._busy = False

        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        thinking_tuple = ("".join(thinking_chunks),) if thinking_chunks else ()
        result = TurnResult(
            status=status,
            session_id=self._session_id,
            model=self._model,
            stop_reason=stop_reason,
            text="".join(text_chunks),
            thinking=thinking_tuple,
            tool_calls=tuple(tool_calls[cid] for cid in tool_order),
            usage=usage,
            duration_ms=duration_ms,
            error_code=error_code,
            error_message=error_message,
        )

        if status == "completed":
            await self._emit(
                "on_turn_complete",
                {"agent_id": self._agent_id, "result": result},
                on_event=on_event,
            )
        elif status == "cancelled":
            await self._emit(
                "on_turn_cancelled",
                {"agent_id": self._agent_id, "result": result},
                on_event=on_event,
            )
        else:
            await self._emit(
                "on_error",
                {
                    "agent_id": self._agent_id,
                    "code": error_code or "ACP_ERROR",
                    "message": error_message or "Turn failed",
                    "result": result,
                },
                on_event=on_event,
            )

        await notify_state_owner(
            self._state_owner,
            "on_turn_finished",
            agent_id=self._agent_id,
            result=result,
        )
        return result

    async def cancel(self) -> bool:
        """Send JSON-RPC `session/cancel` to an active running turn."""
        if not self._busy or self._client is None or not self._client.is_alive:
            return False
        if not self._session_id:
            return False
        await self._client.session_cancel(session_id=self._session_id)
        return True

    async def set_model(self, model_id: str) -> None:
        """Update agent model (idle-only; applies live via `session/set_model` if active)."""
        cleaned = model_id.strip()
        if not cleaned:
            raise AgyValidationError("INVALID_MODEL", "model_id must not be empty.")
        if self._busy:
            raise AgySdkError(
                "AGENT_BUSY",
                f"Cannot switch model while agent '{self._agent_id}' is running.",
            )
        self._model = cleaned
        if self._client is not None and self._client.is_alive and self._session_id:
            await self._client.session_set_model(session_id=self._session_id, model_id=cleaned)

    async def new_session(self) -> str:
        """Start a fresh ACP session and enforce the current model via `session/set_model`."""
        if self._busy:
            raise AgySdkError(
                "AGENT_BUSY",
                f"Cannot create new session while agent '{self._agent_id}' is running.",
            )
        client = await self._ensure_client_started()
        resolved_cwd = str(self._cwd.expanduser().resolve())
        sid = await client.session_new(cwd=resolved_cwd, mcp_servers=[])
        await client.session_set_model(session_id=sid, model_id=self._model)
        self._session_id = sid
        self._last_usage = TokenUsageSnapshot()
        return sid

    async def resume_session(self, session_id: str) -> str:
        """Resume an existing ACP session and enforce the current model via `session/set_model`."""
        cleaned = session_id.strip()
        if not cleaned:
            raise AgyValidationError("INVALID_SESSION_ID", "session_id must not be empty.")
        if self._busy:
            raise AgySdkError(
                "AGENT_BUSY",
                f"Cannot resume session while agent '{self._agent_id}' is running.",
            )
        client = await self._ensure_client_started()
        resolved_cwd = str(self._cwd.expanduser().resolve())
        resumed = await client.session_resume(
            session_id=cleaned, cwd=resolved_cwd, mcp_servers=[]
        )
        await client.session_set_model(session_id=resumed, model_id=self._model)
        if resumed != self._session_id:
            self._last_usage = TokenUsageSnapshot()
        self._session_id = resumed
        return resumed

    async def close(self, *, force: bool = False) -> None:
        """Terminate ACP subprocess and clean up any SDK-owned temporary profile directory."""
        client = self._client
        self._client = None
        if client is not None:
            with suppress(Exception):
                await client.close(force=force)
        if self._owned_temp_profiles_dir is not None:
            temp_dir = self._owned_temp_profiles_dir
            self._owned_temp_profiles_dir = None
            self._profile_store = None
            self._profile_built = False
            with suppress(OSError):
                shutil.rmtree(temp_dir)

    async def __aenter__(self) -> AgyAgent:
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.close()

    # ------------------------------------------------------------------
    # Sync Public API (One Lazy Dedicated Daemon Thread + Persistent Loop)
    # ------------------------------------------------------------------

    def _ensure_bg_loop(self) -> asyncio.AbstractEventLoop:
        _assert_not_in_running_loop()
        with self._bg_lock:
            if (
                self._bg_loop is not None
                and not self._bg_loop.is_closed()
                and self._bg_thread is not None
                and self._bg_thread.is_alive()
            ):
                return self._bg_loop

            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def _runner() -> None:
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            thread = threading.Thread(
                target=_runner,
                name=f"agy-sdk-loop-{self._agent_id}",
                daemon=True,
            )
            thread.start()
            ready.wait(timeout=5.0)
            self._bg_loop = loop
            self._bg_thread = thread
            return loop

    def _run_sync(self, coro: Coroutine[Any, Any, _T]) -> _T:
        try:
            loop = self._ensure_bg_loop()
        except BaseException:
            coro.close()
            raise
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result()

    def send_sync(
        self,
        prompt: str,
        *,
        on_event: Callable[[str, dict[str, Any]], Any] | None = None,
        max_turn_timeout_sec: float | None = None,
    ) -> TurnResult:
        return self._run_sync(
            self.send(prompt, on_event=on_event, max_turn_timeout_sec=max_turn_timeout_sec)
        )

    def cancel_sync(self) -> bool:
        _assert_not_in_running_loop()
        with self._bg_lock:
            loop = self._bg_loop
            thread = self._bg_thread
        if loop is None or loop.is_closed() or thread is None or not thread.is_alive():
            return False
        return asyncio.run_coroutine_threadsafe(self.cancel(), loop).result()

    def set_model_sync(self, model_id: str) -> None:
        self._run_sync(self.set_model(model_id))

    def new_session_sync(self) -> str:
        return self._run_sync(self.new_session())

    def resume_session_sync(self, session_id: str) -> str:
        return self._run_sync(self.resume_session(session_id))

    def close_sync(self, *, force: bool = False) -> None:
        """Close ACP subprocess on the background loop, then stop & join the daemon thread."""
        _assert_not_in_running_loop()
        with self._bg_lock:
            loop = self._bg_loop
            thread = self._bg_thread
            self._bg_loop = None
            self._bg_thread = None

        if loop is not None and not loop.is_closed() and thread is not None and thread.is_alive():
            try:
                asyncio.run_coroutine_threadsafe(self.close(force=force), loop).result(timeout=10.0)
            finally:
                loop.call_soon_threadsafe(loop.stop)
                thread.join(timeout=5.0)
                with suppress(RuntimeError):
                    loop.close()
        elif self._client is not None or self._owned_temp_profiles_dir is not None:
            asyncio.run(self.close(force=force))

    def __enter__(self) -> AgyAgent:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close_sync()
