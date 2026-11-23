"""Event CallbackManager (per-listener error isolation) & duck-typed StateOwner protocol."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from contextlib import suppress
from typing import Any, Protocol, runtime_checkable

from agy_sdk.types import TurnResult

logger = logging.getLogger(__name__)

# Single-source catalog of events dispatched by AgyAgent (open registry; custom events allowed).
CALLBACK_EVENTS: tuple[str, ...] = (
    "on_turn_start",
    "on_thought_delta",
    "on_text_delta",
    "on_tool_call",
    "on_tool_update",
    "on_usage",
    "on_turn_complete",
    "on_turn_cancelled",
    "on_error",
    "on_session_recreated",
)


@runtime_checkable
class StateOwner(Protocol):
    """Optional duck-typed durable state observer (aligned with MYAI SubAgentManager)."""

    def on_turn_started(
        self, *, agent_id: str, session_id: str | None, prompt: str
    ) -> Any: ...

    def on_event(self, event_name: str, payload: dict[str, Any]) -> Any: ...

    def on_turn_finished(self, *, agent_id: str, result: TurnResult) -> Any: ...


class CallbackManager:
    """Open event subscribe/dispatch hub where a failing listener never breaks others."""

    def __init__(self) -> None:
        self._listeners: dict[str, list[Callable[..., Any]]] = {}

    def subscribe(self, event: str, fn: Callable[..., Any]) -> None:
        if not isinstance(event, str) or not event:
            raise ValueError(f"event must be non-empty str, got {event!r}")
        if not callable(fn):
            raise ValueError(f"fn must be callable, got {type(fn).__name__}")
        self._listeners.setdefault(event, []).append(fn)

    def unsubscribe(self, event: str, fn: Callable[..., Any]) -> None:
        listeners = self._listeners.get(event)
        if not listeners:
            return
        with suppress(ValueError):
            listeners.remove(fn)

    def dispatch(self, event: str, *args: Any, **kwargs: Any) -> None:
        """Synchronously invoke all listeners; isolate and log per-listener exceptions."""
        for fn in list(self._listeners.get(event, ())):
            try:
                fn(*args, **kwargs)
            except Exception:
                logger.exception("CallbackManager listener for %r raised; continuing", event)

    async def dispatch_async(self, event: str, *args: Any, **kwargs: Any) -> None:
        """Invoke sync or async listeners; isolate and log per-listener exceptions."""
        for fn in list(self._listeners.get(event, ())):
            try:
                result = fn(*args, **kwargs)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception("CallbackManager async listener for %r raised; continuing", event)

    def dispatch_request(self, event: str, *args: Any, **kwargs: Any) -> Any:
        """Return the first non-None listener verdict (for request-response hooks)."""
        for fn in list(self._listeners.get(event, ())):
            try:
                result = fn(*args, **kwargs)
            except Exception:
                logger.exception(
                    "CallbackManager request listener for %r raised; continuing", event
                )
                continue
            if result is not None:
                return result
        return None

    def clear(self, event: str | None = None) -> None:
        if event is None:
            self._listeners.clear()
        else:
            self._listeners.pop(event, None)

    def listener_count(self, event: str) -> int:
        return len(self._listeners.get(event, ()))


async def notify_state_owner(
    owner: Any | None, method: str, *args: Any, **kwargs: Any
) -> None:
    """Invoke an optional duck-typed state_owner hook (sync or async); errors never propagate."""
    if owner is None:
        return
    fn = getattr(owner, method, None)
    if not callable(fn):
        return
    try:
        result = fn(*args, **kwargs)
        if inspect.isawaitable(result):
            await result
    except Exception:
        logger.exception("state_owner.%s failed; continuing", method)
