"""Ordered SSE EventBus: persist-before-publish, eager subscription & zero-gap replay."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass

from agy_hub.logic.models import HubEvent, utc_now_iso
from agy_hub.logic.sqlite_store import SQLiteStore

DEFAULT_SUBSCRIBER_QUEUE_SIZE = 256


@dataclass(eq=False)
class _Subscriber:
    queue: asyncio.Queue[HubEvent]
    agent_id: str | None
    resync_pending: bool = False


class EventSubscription:
    """Async iterator that registers eagerly on creation and closes idempotently."""

    def __init__(
        self,
        *,
        bus: EventBus,
        sub: _Subscriber,
        replay: list[HubEvent],
        last_emitted_seq: int,
    ) -> None:
        self._bus = bus
        self._sub = sub
        self._replay: deque[HubEvent] = deque(replay)
        self._last_emitted_seq = last_emitted_seq
        self._closed = False

    def __aiter__(self) -> EventSubscription:
        return self

    async def __anext__(self) -> HubEvent:
        if self._closed:
            raise StopAsyncIteration

        if self._replay:
            ev = self._replay.popleft()
            if ev.seq is not None:
                self._last_emitted_seq = max(self._last_emitted_seq, ev.seq)
            return ev

        while not self._closed:
            ev = await self._sub.queue.get()
            if self._closed:
                raise StopAsyncIteration
            if ev.type == "stream.resync_required":
                self._sub.resync_pending = False
                return ev
            if ev.seq is not None:
                if ev.seq <= self._last_emitted_seq:
                    continue
                self._last_emitted_seq = ev.seq
            return ev

        raise StopAsyncIteration

    async def aclose(self) -> None:
        """Idempotently unsubscribe without triggering async-generator RuntimeError."""
        if self._closed:
            return
        self._closed = True
        self._bus._unsubscribe(self._sub)


class EventBus:
    """In-process fan-out paired with SQLiteStore for ordered durable SSE replay."""

    def __init__(
        self,
        store: SQLiteStore,
        *,
        subscriber_queue_size: int = DEFAULT_SUBSCRIBER_QUEUE_SIZE,
    ) -> None:
        self._store = store
        self._queue_size = max(1, subscriber_queue_size)
        self._subscribers: set[_Subscriber] = set()

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def _unsubscribe(self, sub: _Subscriber) -> None:
        self._subscribers.discard(sub)

    def publish_durable(self, event: HubEvent) -> HubEvent:
        """Persist event to SQLite (acquiring monotonic seq) BEFORE fanning out to subscribers."""
        persisted = self._store.append_event(event)
        self._fan_out(persisted)
        return persisted

    def publish_ephemeral(self, event: HubEvent) -> None:
        """Fan out high-frequency streaming deltas without writing an events-table row."""
        self._fan_out(event.model_copy(update={"seq": None}))

    def _fan_out(self, event: HubEvent) -> None:
        for sub in list(self._subscribers):
            if (
                sub.agent_id is not None
                and event.agent_id is not None
                and event.agent_id != sub.agent_id
            ):
                continue
            self._enqueue(sub, event)

    def _enqueue(self, sub: _Subscriber, event: HubEvent) -> None:
        if sub.resync_pending:
            return
        try:
            sub.queue.put_nowait(event)
        except asyncio.QueueFull:
            # Drop stale backlog and enqueue one resync marker; ignore new events until consumed.
            while not sub.queue.empty():
                try:
                    sub.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            sub.resync_pending = True
            resync_event = HubEvent(
                seq=None,
                type="stream.resync_required",
                agent_id=None,
                turn_id=None,
                timestamp=utc_now_iso(),
                payload={"reason": "subscriber_queue_overflow"},
            )
            with suppress(asyncio.QueueFull):
                sub.queue.put_nowait(resync_event)

    def subscribe(
        self,
        *,
        last_event_id: int | None = None,
        agent_id: str | None = None,
    ) -> EventSubscription:
        """Register subscriber IMMEDIATELY before querying SQLite replay (zero missed-event gap)."""
        sub = _Subscriber(queue=asyncio.Queue(maxsize=self._queue_size), agent_id=agent_id)
        self._subscribers.add(sub)
        last_emitted_seq = last_event_id if last_event_id is not None else -1
        replay = (
            self._store.list_events_after(last_event_id, agent_id=agent_id)
            if last_event_id is not None
            else []
        )
        return EventSubscription(
            bus=self,
            sub=sub,
            replay=replay,
            last_emitted_seq=last_emitted_seq,
        )
