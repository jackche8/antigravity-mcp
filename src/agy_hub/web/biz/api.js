/**
 * REST client for Antigravity Agent Hub Daemon (/api/*).
 * Always surfaces unified backend `{error: {code, message, details}}` errors loudly as ApiError.
 * Hard rule (Decision #9): Web UI sendMessage and retryTurn ALWAYS send `interrupt: false, wait: false`.
 */

import { t } from '../ui/i18n.js';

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

async function parseJsonResponse(response, method, path, locale) {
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
      throw new ApiError('INVALID_JSON', t('api.invalidJson', { method, path }, locale), {
        status: response.status,
      });
    }
  }

  if (!response.ok) {
    const errBody = parsed && typeof parsed === 'object' ? parsed.error : null;
    if (errBody && typeof errBody === 'object') {
      throw new ApiError(
        errBody.code || `HTTP_${response.status}`,
        errBody.message || response.statusText || t('api.requestFailed', {}, locale),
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

export function createApi({ getLocale } = {}) {
  const resolveLocale = () => (typeof getLocale === 'function' ? getLocale() : undefined);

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
      throw new ApiError('NETWORK_ERROR', err?.message || t('api.networkUnreachable', {}, resolveLocale()), {
        status: 0,
      });
    }

    return parseJsonResponse(response, method, path, resolveLocale());
  }

  async function requestFormData(path, formData, { method = 'POST', signal } = {}) {
    let response;
    try {
      response = await fetch(path, {
        method,
        headers: { Accept: 'application/json' },
        body: formData,
        signal,
      });
    } catch (err) {
      throw new ApiError('NETWORK_ERROR', err?.message || t('api.networkUnreachable', {}, resolveLocale()), {
        status: 0,
      });
    }

    return parseJsonResponse(response, method, path, resolveLocale());
  }

  return Object.freeze({
  getHealth(options) {
    return requestJson('/api/health', options);
  },

  getMeta(options) {
    return requestJson('/api/meta', options);
  },

  getSettings(options) {
    return requestJson('/api/settings', options);
  },

  updateSettings(payload, options) {
    return requestJson('/api/settings', {
      ...options,
      method: 'PUT',
      body: payload,
    });
  },

  getMcpCatalog(cwd, options) {
    const query = buildQuery({ cwd: cwd ? String(cwd).trim() : undefined });
    return requestJson(`/api/mcp-catalog${query}`, options);
  },

  getUsage({ refresh = false } = {}, options) {
    const query = buildQuery({ refresh: refresh ? 'true' : 'false' });
    return requestJson(`/api/usage${query}`, options);
  },

  getModels({ refresh = false } = {}, options) {
    const query = buildQuery({ refresh: refresh ? 'true' : 'false' });
    return requestJson(`/api/models${query}`, options);
  },

  // Runtime: agy CLI version, update & live ACP process switching
  getRuntime(options) {
    return requestJson('/api/runtime', options);
  },

  updateRuntime(options) {
    return requestJson('/api/runtime/update', { ...options, method: 'POST' });
  },

  recycleRuntimeProcesses(agentIds = null, options) {
    const body = {};
    if (Array.isArray(agentIds)) {
      const cleaned = agentIds.map((id) => String(id || '').trim()).filter(Boolean);
      if (cleaned.length > 0) body.agent_ids = cleaned;
    }
    return requestJson('/api/runtime/processes/recycle', {
      ...options,
      method: 'POST',
      body,
    });
  },

  interruptResumeRuntimeProcesses(agentIds = null, source = 'human', options) {
    const body = { source: String(source || 'human') };
    if (Array.isArray(agentIds)) {
      const cleaned = agentIds.map((id) => String(id || '').trim()).filter(Boolean);
      if (cleaned.length > 0) body.agent_ids = cleaned;
    }
    return requestJson('/api/runtime/processes/interrupt-resume', {
      ...options,
      method: 'POST',
      body,
    });
  },

  // Per-Agent MCP lifecycle & batch reconnect by MCP name
  getAgentMcps(agentId, options) {
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/mcps`, options);
  },

  startAgentMcp(agentId, { name, interrupt = false, source = 'human' } = {}, options) {
    const body = {
      name: String(name || '').trim(),
      interrupt: Boolean(interrupt),
      source: String(source || 'human'),
    };
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/mcps/start`, {
      ...options,
      method: 'POST',
      body,
    });
  },

  stopAgentMcp(agentId, { name, interrupt = false, source = 'human' } = {}, options) {
    const body = {
      name: String(name || '').trim(),
      interrupt: Boolean(interrupt),
      source: String(source || 'human'),
    };
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/mcps/stop`, {
      ...options,
      method: 'POST',
      body,
    });
  },

  reconnectAgentMcp(
    agentId,
    { name = null, interrupt = false, source = 'human' } = {},
    options,
  ) {
    const cleanedName = name == null ? null : String(name).trim() || null;
    const body = {
      name: cleanedName,
      interrupt: Boolean(interrupt),
      source: String(source || 'human'),
    };
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/mcps/reconnect`, {
      ...options,
      method: 'POST',
      body,
    });
  },

  getMcpsRuntime({ project_id, cwd, name } = {}, options) {
    const query = buildQuery({
      project_id: project_id ? String(project_id).trim() : undefined,
      cwd: cwd ? String(cwd).trim() : undefined,
      name: name ? String(name).trim() : undefined,
    });
    return requestJson(`/api/mcps/runtime${query}`, options);
  },

  batchReconnectMcp(
    { name, interrupt = false, only_running = false, project_id, cwd, source = 'human' } = {},
    options,
  ) {
    const body = {
      name: String(name || '').trim(),
      interrupt: Boolean(interrupt),
      only_running: Boolean(only_running),
      source: String(source || 'human'),
    };
    const cleanedProj = project_id ? String(project_id).trim() : '';
    const cleanedCwd = cwd ? String(cwd).trim() : '';
    if (cleanedProj) body.project_id = cleanedProj;
    if (cleanedCwd) body.cwd = cleanedCwd;
    return requestJson('/api/mcps/reconnect', {
      ...options,
      method: 'POST',
      body,
    });
  },

  // Projects & Local Directory Browser
  listProjects(options) {
    return requestJson('/api/projects', options);
  },

  ensureProject({ cwd, name } = {}, options) {
    const body = { cwd };
    const cleanedName = String(name || '').trim();
    if (cleanedName) body.name = cleanedName;
    return requestJson('/api/projects', { ...options, method: 'POST', body });
  },

  updateProject(projectId, { name } = {}, options) {
    return requestJson(`/api/projects/${encodeURIComponent(projectId)}`, {
      ...options,
      method: 'PATCH',
      body: { name },
    });
  },

  deleteProject(projectId, options) {
    return requestJson(`/api/projects/${encodeURIComponent(projectId)}`, {
      ...options,
      method: 'DELETE',
    });
  },

  listFs({ path, include_hidden = false } = {}, options) {
    const query = buildQuery({
      path: path ? String(path).trim() : undefined,
      include_hidden: include_hidden ? 'true' : 'false',
    });
    return requestJson(`/api/fs/list${query}`, options);
  },

  // Agents
  listAgents({ project_id, cwd, status, created_by, q } = {}, options) {
    const query = buildQuery({ project_id, cwd, status, created_by, q });
    return requestJson(`/api/agents${query}`, options);
  },

  createAgent(payload, options) {
    const body = { ...payload, created_by: payload?.created_by || 'human' };
    return requestJson('/api/agents', { ...options, method: 'POST', body });
  },

  getAgent(
    agentId,
    { session_id, include_turns = true, turn_limit = 10, trace_mode = 'summary' } = {},
    options,
  ) {
    const query = buildQuery({ session_id, include_turns, turn_limit, trace_mode });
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
    // Hard rule (Decision #9): Web UI ALWAYS dispatches fail-closed (interrupt: false, wait: false).
    const body = {
      prompt: payload.prompt,
      source: 'human',
      interrupt: false,
      wait: false,
    };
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

  getMessages(
    agentId,
    { session_id, turn_id, before_turn_id, limit, offset, include_trace, trace_mode } = {},
    options,
  ) {
    const query = buildQuery({
      session_id,
      turn_id,
      before_turn_id,
      limit,
      offset,
      include_trace,
      trace_mode,
    });
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/messages${query}`, options);
  },

  retryTurn(agentId, turnId, _payload = {}, options) {
    // Hard rule (Decision #9): Web UI retry ALWAYS dispatches fail-closed (interrupt: false, wait: false).
    const body = {
      source: 'human',
      interrupt: false,
      wait: false,
    };
    return requestJson(
      `/api/agents/${encodeURIComponent(agentId)}/turns/${encodeURIComponent(turnId)}/retry`,
      { ...options, method: 'POST', body },
    );
  },

  uploadAttachment(agentId, file, options) {
    const formData = new FormData();
    formData.append('file', file, file?.name || 'attachment.bin');
    return requestFormData(
      `/api/agents/${encodeURIComponent(agentId)}/uploads`,
      formData,
      { ...options, method: 'POST' },
    );
  },

  // Hub Multi-Session History
  listSessions(agentId, { q } = {}, options) {
    const query = buildQuery({ q: q ? String(q).trim() : undefined });
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/sessions${query}`, options);
  },

  createSession(agentId, payload = {}, options) {
    const body = {};
    if (payload?.title && String(payload.title).trim()) {
      body.title = String(payload.title).trim();
    }
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/sessions`, {
      ...options,
      method: 'POST',
      body,
    });
  },

  activateSession(
    agentId,
    sessionId,
    { turn_limit = 10, trace_mode = 'summary' } = {},
    options,
  ) {
    const query = buildQuery({ turn_limit, trace_mode });
    return requestJson(
      `/api/agents/${encodeURIComponent(agentId)}/sessions/${encodeURIComponent(sessionId)}/activate${query}`,
      { ...options, method: 'POST' },
    );
  },

  compactSession(agentId, { focus, wait = false } = {}, options) {
    const body = { wait: Boolean(wait) };
    const cleanedFocus = String(focus || '').trim();
    if (cleanedFocus) {
      body.focus = cleanedFocus;
    }
    return requestJson(`/api/agents/${encodeURIComponent(agentId)}/compact`, {
      ...options,
      method: 'POST',
      body,
    });
  },

  deleteSession(agentId, sessionId, options) {
    return requestJson(
      `/api/agents/${encodeURIComponent(agentId)}/sessions/${encodeURIComponent(sessionId)}`,
      { ...options, method: 'DELETE' },
    );
  },

  // Role Presets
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
}
