/**
 * SSE EventSource client for /api/events with last_event_id resume
 * and bounded exponential reconnect backoff (1s -> 2s -> 4s -> 8s -> 15s max).
 */

export const SSE_EVENT_TYPES = Object.freeze([
  'project.created',
  'project.updated',
  'project.deleted',
  'agent.created',
  'agent.updated',
  'agent.deleted',
  'session.created',
  'session.updated',
  'session.activated',
  'session.deleted',
  'session.recreated',
  'session.compact_started',
  'session.compacted',
  'session.compact_cancelled',
  'session.compact_failed',
  'turn.started',
  'turn.thought_delta',
  'turn.tool_call',
  'turn.tool_call_update',
  'turn.message_delta',
  'turn.usage',
  'turn.completed',
  'turn.cancelled',
  'turn.error',
  'preset.created',
  'preset.updated',
  'preset.deleted',
  'settings.updated',
  'runtime.updated',
  'mcp.updated',
  'mcp.runtime_updated',
  'stream.resync_required',
]);

export const BACKOFF_STEPS_MS = Object.freeze([1000, 2000, 4000, 8000, 15000]);

function parseSeq(value) {
  if (value === undefined || value === null || value === '') return null;
  const num = Number(value);
  return Number.isInteger(num) && num >= 0 ? num : null;
}

export function createSseClient({
  url = '/api/events',
  onEvent,
  onStatusChange,
  onReconnectOpen,
} = {}) {
  let source = null;
  let reconnectTimer = null;
  let attempt = 0;
  let lastEventId = null;
  let status = 'connecting';
  let closed = false;
  let hasOpenedOnce = false;
  let needsResyncOnOpen = false;

  function setStatus(nextStatus) {
    if (status === nextStatus) return;
    status = nextStatus;
    onStatusChange?.(nextStatus);
  }

  function clearTimer() {
    if (reconnectTimer !== null) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
  }

  function closeSource() {
    if (source !== null) {
      try {
        source.close();
      } catch (_err) {
        // Ignore close errors on already-terminated stream.
      }
      source = null;
    }
  }

  function buildUrl() {
    if (lastEventId === null) return url;
    const sep = url.includes('?') ? '&' : '?';
    return `${url}${sep}last_event_id=${encodeURIComponent(String(lastEventId))}`;
  }

  function handleMessage(eventType, messageEvent) {
    let parsed;
    try {
      parsed = JSON.parse(messageEvent.data);
    } catch (_err) {
      return;
    }

    const resolvedType = parsed?.type || eventType;
    const hasBodySeq =
      parsed !== null &&
      typeof parsed === 'object' &&
      Object.prototype.hasOwnProperty.call(parsed, 'seq');
    // WHATWG EventSource keeps messageEvent.lastEventId sticky on subsequent frames
    // that omit `id:`. Explicit body `seq: null` marks ephemeral events (deltas, usage,
    // stream.resync_required) and must NOT inherit sticky lastEventId.
    const seq = hasBodySeq ? parseSeq(parsed.seq) : parseSeq(messageEvent.lastEventId);
    if (seq !== null && resolvedType !== 'stream.resync_required') {
      if (lastEventId !== null && seq <= lastEventId) {
        return;
      }
      lastEventId = seq;
    }

    const envelope = {
      seq,
      type: resolvedType,
      agent_id: parsed?.agent_id ?? null,
      turn_id: parsed?.turn_id ?? null,
      timestamp: parsed?.timestamp || new Date().toISOString(),
      payload: parsed?.payload && typeof parsed.payload === 'object' ? parsed.payload : {},
    };
    onEvent?.(envelope);
  }

  function scheduleReconnect() {
    if (closed) return;
    clearTimer();
    const delayMs = BACKOFF_STEPS_MS[Math.min(attempt, BACKOFF_STEPS_MS.length - 1)];
    attempt += 1;
    needsResyncOnOpen = true;
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      if (!closed) openStream(true);
    }, delayMs);
  }

  function openStream(isRetry) {
    if (closed) return;
    clearTimer();
    closeSource();
    setStatus(isRetry ? 'reconnecting' : 'connecting');

    let nextSource;
    try {
      nextSource = new EventSource(buildUrl());
    } catch (_err) {
      setStatus('error');
      scheduleReconnect();
      return;
    }

    source = nextSource;

    nextSource.onopen = () => {
      if (closed || source !== nextSource) return;
      const shouldResync = hasOpenedOnce && needsResyncOnOpen;
      hasOpenedOnce = true;
      needsResyncOnOpen = false;
      attempt = 0;
      setStatus('connected');
      if (shouldResync) {
        onReconnectOpen?.();
      }
    };

    nextSource.onerror = () => {
      if (closed || source !== nextSource) return;
      // Close broken EventSource immediately so native retry doesn't conflict with bounded backoff.
      closeSource();
      setStatus('error');
      scheduleReconnect();
    };

    for (const eventType of SSE_EVENT_TYPES) {
      nextSource.addEventListener(eventType, (msg) => {
        if (closed || source !== nextSource) return;
        handleMessage(eventType, msg);
      });
    }
  }

  return Object.freeze({
    connect() {
      closed = false;
      openStream(false);
    },

    reconnect() {
      closed = false;
      attempt = 0;
      needsResyncOnOpen = true;
      openStream(true);
    },

    close() {
      closed = true;
      clearTimer();
      closeSource();
    },

    getStatus() {
      return status;
    },

    getLastEventId() {
      return lastEventId;
    },
  });
}
