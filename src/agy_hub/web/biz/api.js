/**
 * REST client for Antigravity Agent Hub Daemon (/api/*).
 * Always surfaces unified backend `{error: {code, message, details}}` errors loudly as ApiError.
 */

export class ApiError extends Error {
  constructor(code, message, { status = 0, details = {} } = {}) {
    super(message || code || 'Request failed');
    this.name = 'ApiError';
    this.code = String(code || 'UNKNOWN_ERROR');
    this.status = status;
    this.details = details && typeof details === 'object' ? details : {};
  }
}

function buildQuery(params) {
  const qs = new URLSearchParams();
  for (const [key, value] of Object.entries(params || {})) {
    if (value === undefined || value === null || value === '') continue;
    qs.set(key, String(value));
  }
  const encoded = qs.toString();
  return encoded ? `?${encoded}` : '';
}

async function requestJson(path, { method = 'GET', body, signal } = {}) {
  const headers = { Accept: 'application/json' };
  const init = { method, headers, signal };

  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }

  let response;
  try {
    response = await fetch(path, init);
  } catch (err) {
    throw new ApiError('NETWORK_ERROR', err?.message || '无法连接到本地 Antigravity Hub 守护进程。', {
      status: 0,
    });
  }

  const rawText = await response.text();
  let parsed = null;
  if (rawText) {
    try {
      parsed = JSON.parse(rawText);
    } catch (_parseErr) {
      if (!response.ok) {
        throw new ApiError(`HTTP_${response.status}`, rawText.slice(0, 240) || response.statusText, {
          status: response.status,
        });
      }
      throw new ApiError('INVALID_JSON', `响应不是有效的 JSON (${method} ${path})`, {
        status: response.status,
      });
    }
  }

  if (!response.ok) {
    const errBody = parsed && typeof parsed === 'object' ? parsed.error : null;
    if (errBody && typeof errBody === 'object') {
      throw new ApiError(
        errBody.code || `HTTP_${response.status}`,
        errBody.message || response.statusText || '请求失败',
        { status: response.status, details: errBody.details || {} },
      );
    }
    throw new ApiError(
      `HTTP_${response.status}`,
      response.statusText || `HTTP ${response.status} (${method} ${path})`,
      { status: response.status },
    );
  }

  return parsed;
}

export const api = Object.freeze({
  getHealth(options) {
    return requestJson('/api/health', options);
  },

  getMeta(options) {
    return requestJson('/api/meta', options);
  },

  getMcpCatalog(cwd, options) {
    const query = buildQuery({ cwd: cwd ? String(cwd).trim() : undefined });
    return requestJson(`/api/mcp-catalog${query}`, options);
  },

  listAgents({ cwd, status, created_by, q } = {}, options) {
    const query = buildQuery({ cwd, status, created_by, q });
    return requestJson(`/api/agents${query}`, options);
  },

  createAgent(payload, options) {
    const body = { ...payload, created_by: payload?.created_by || 'human' };
    return requestJson('/api/agents', { ...options, method: 'POST', body });
  },

  getAgent(agentId, { include_turns = true, turn_limit = 50 } = {}, options) {
    const query = buildQuery({ include_turns, turn_limit });
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}${query}`, options);
  },

  updateAgent(agentId, payload, options) {
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}`, {
      ...options,
      method: 'PATCH',
      body: payload,
    });
  },

  cloneAgent(agentId, payload = {}, options) {
    const body = { ...payload, created_by: payload?.created_by || 'human' };
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/clone`, {
      ...options,
      method: 'POST',
      body,
    });
  },

  sendMessage(agentId, payload, options) {
    const body = {
      prompt: payload.prompt,
      source: payload.source || 'human',
      interrupt: payload.interrupt !== false,
      wait: Boolean(payload.wait),
    };
    if (payload.timeout_sec !== undefined) {
      body.timeout_sec = payload.timeout_sec;
    }
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/send`, {
      ...options,
      method: 'POST',
      body,
    });
  },

  cancelAgent(agentId, reason, options) {
    const body = reason ? { reason } : {};
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/cancel`, {
      ...options,
      method: 'POST',
      body,
    });
  },

  closeAgent(agentId, options) {
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/close`, {
      ...options,
      method: 'POST',
    });
  },

  reopenAgent(agentId, options) {
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/reopen`, {
      ...options,
      method: 'POST',
    });
  },

  deleteAgent(agentId, options) {
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}`, {
      ...options,
      method: 'DELETE',
    });
  },

  getMessages(agentId, { turn_id, limit, offset, include_trace } = {}, options) {
    const query = buildQuery({ turn_id, limit, offset, include_trace });
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/messages${query}`, options);
  },

  retryTurn(agentId, turnId, payload = {}, options) {
    const body = {
      source: payload.source || 'human',
      interrupt: payload.interrupt !== false,
      wait: Boolean(payload.wait),
    };
    if (payload.timeout_sec !== undefined) {
      body.timeout_sec = payload.timeout_sec;
    }
    return requestJson(
      `/api/agents/${encodeURIComponent(agentId)}/turns/${encodeURIComponent(turnId)}/retry`,
      { ...options, method: 'POST', body },
    );
  },

  listPresets({ created_by } = {}, options) {
    const query = buildQuery({ created_by });
    return requestJson(`/api/presets${query}`, options);
  },

  getPreset(presetId, options) {
    return requestJson(`/api/presets/${encodeURIComponent(presetId)}`, options);
  },

  createPreset(payload, options) {
    const body = { ...payload, created_by: payload?.created_by || 'human' };
    return requestJson('/api/presets', { ...options, method: 'POST', body });
  },

  updatePreset(presetId, payload, options) {
    return requestJson(`/api/presets/${encodeURIComponent(presetId)}`, {
      ...options,
      method: 'PATCH',
      body: payload,
    });
  },

  deletePreset(presetId, options) {
    return requestJson(`/api/presets/${encodeURIComponent(presetId)}`, {
      ...options,
      method: 'DELETE',
    });
  },
});
