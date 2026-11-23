/**
 * Application entry point: bootstraps REST + SSE, wires all pure UI callbacks,
 * coordinates race-safe detail/catalog loads, snapshot resyncs, and 1s running ticker.
 */

import { formatArgsValue, renderDrawer } from '../ui/drawer.js';
import { renderRail } from '../ui/rail.js';
import { renderWorkspace } from '../ui/workspace.js';
import { api } from './api.js';
import { createSseClient } from './sse.js';
import { createStore } from './store.js';

const railEl = document.getElementById('rail');
const railBackdropEl = document.getElementById('railBackdrop');
const workspaceEl = document.getElementById('workspace');
const drawerBackdropEl = document.getElementById('drawerBackdrop');
const toastEl = document.getElementById('toast');

const store = createStore();

let detailReqSeq = 0;
let catalogReqSeq = 0;
let resyncInFlight = null;
let toastTimer = null;
let lastToastId = 0;

function toEditableMcpRows(servers) {
  return (servers || []).map((srv) => ({
    name: srv.name || '',
    transport: srv.transport === 'http' ? 'http' : 'stdio',
    command: srv.command || '',
    args_text: formatArgsValue(srv.args || []),
    cwd: srv.cwd || '',
    url: srv.url || '',
    enabled: srv.enabled !== false,
    env_keys: Array.isArray(srv.env_keys) ? [...srv.env_keys] : [],
    header_keys: Array.isArray(srv.header_keys) ? [...srv.header_keys] : [],
    env_text: '',
    headers_text: '',
  }));
}

function defaultToolsFromMeta(meta) {
  const readOnly = meta?.tool_profiles?.read_only?.tools;
  if (Array.isArray(readOnly)) return [...readOnly];
  return [];
}

function formatErrorBrief(err) {
  if (!err) return '操作失败';
  const code = err.code ? `[${err.code}] ` : '';
  return `${code}${err.message || '操作失败'}`;
}

function copyText(text, label = '内容') {
  const value = String(text ?? '');
  if (!value) return;
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    navigator.clipboard
      .writeText(value)
      .then(() => store.showToast(`已复制${label}`))
      .catch(() => fallbackCopy(value, label));
  } else {
    fallbackCopy(value, label);
  }
}

function fallbackCopy(value, label) {
  const ta = document.createElement('textarea');
  ta.value = value;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand('copy');
    store.showToast(`已复制${label}`);
  } catch (_err) {
    store.showToast(`复制${label}失败，请手动复制`);
  } finally {
    document.body.removeChild(ta);
  }
}

async function loadAgentDetail(agentId, { silentLoading = false } = {}) {
  if (!agentId) return;
  const reqId = ++detailReqSeq;
  if (!silentLoading) {
    store.setDetailLoading(true);
  }
  try {
    const detail = await api.getAgent(agentId, { include_turns: true, turn_limit: 50 });
    if (reqId !== detailReqSeq) return;
    store.setAgentDetail(detail);
  } catch (err) {
    if (reqId !== detailReqSeq) return;
    store.setDetailLoading(false);
    store.setComposerError(err);
    store.showToast(`加载会话失败：${formatErrorBrief(err)}`);
  }
}

async function loadMcpCatalog(cwd) {
  const reqId = ++catalogReqSeq;
  const cleanedCwd = String(cwd || '').trim();
  store.setMcpCatalog({
    loading: true,
    cwd: cleanedCwd || null,
    error: null,
  });
  try {
    const res = await api.getMcpCatalog(cleanedCwd || undefined);
    if (reqId !== catalogReqSeq) return;
    store.setMcpCatalog({
      loading: false,
      cwd: res.cwd ?? (cleanedCwd || null),
      items: Array.isArray(res.items) ? res.items : [],
      warnings: Array.isArray(res.warnings) ? res.warnings : [],
      error: null,
    });
  } catch (err) {
    if (reqId !== catalogReqSeq) return;
    store.setMcpCatalog({
      loading: false,
      items: [],
      warnings: [],
      error: { code: err.code, message: err.message },
    });
  }
}

function openCreateAgentDrawer(presetId = '') {
  const st = store.getState();
  const preset = presetId ? st.presets.find((p) => p.preset_id === presetId) : null;
  const initialCwd =
    st.filters.cwd !== 'ALL' ? st.filters.cwd : st.projects[0] || st.meta?.known_projects?.[0] || '';

  const form = {
    preset_id: preset ? preset.preset_id : '',
    name: preset ? `${preset.name} #${st.agents.length + 1}` : '',
    cwd: initialCwd,
    model: preset ? preset.model : st.meta?.default_model || '',
    exclude_default_components: preset ? preset.exclude_default_components : true,
    system_prompt: preset ? preset.system_prompt : '',
    tools: preset ? [...(preset.tools || [])] : defaultToolsFromMeta(st.meta),
    inherit_mcp: preset ? Boolean(preset.inherit_mcp) : false,
    catalog_refs: preset ? (preset.catalog_refs || []).map((r) => ({ ...r })) : [],
    mcp_servers: preset ? toEditableMcpRows(preset.mcp_servers) : [],
  };

  store.setDrawer({
    type: 'create',
    form,
    submitting: false,
    error: null,
    validationError: null,
  });
  loadMcpCatalog(initialCwd);
}

function openEditAgentDrawer(agentId) {
  const st = store.getState();
  const agent =
    st.selectedAgentDetail?.agent_id === agentId
      ? st.selectedAgentDetail
      : st.agents.find((a) => a.agent_id === agentId);
  if (!agent) return;

  const form = {
    agent_id: agent.agent_id,
    name: agent.name || '',
    cwd: agent.cwd || '',
    model: agent.model || st.meta?.default_model || '',
    exclude_default_components: agent.exclude_default_components !== false,
    system_prompt: agent.system_prompt || '',
    tools: [...(agent.tools || [])],
    inherit_mcp: Boolean(agent.inherit_mcp),
    catalog_refs: (agent.catalog_refs || []).map((r) => ({ ...r })),
    mcp_servers: toEditableMcpRows(agent.mcp_servers),
  };

  store.setDrawer({
    type: 'edit',
    agentId: agent.agent_id,
    form,
    submitting: false,
    error: null,
    validationError: null,
  });
  loadMcpCatalog(agent.cwd);
}

function openPresetsDrawer() {
  store.setDrawer({
    type: 'presets',
    error: null,
    confirmDeletePresetId: null,
  });
}

function openPresetFormDrawer(presetId = '') {
  const st = store.getState();
  const existing = presetId ? st.presets.find((p) => p.preset_id === presetId) : null;
  const previewCwd =
    st.filters.cwd !== 'ALL' ? st.filters.cwd : st.projects[0] || st.meta?.known_projects?.[0] || '';

  const form = existing
    ? {
        preset_id: existing.preset_id,
        name: existing.name || '',
        description: existing.description || '',
        cwd: previewCwd,
        model: existing.model || st.meta?.default_model || '',
        exclude_default_components: existing.exclude_default_components !== false,
        system_prompt: existing.system_prompt || '',
        tools: [...(existing.tools || [])],
        inherit_mcp: Boolean(existing.inherit_mcp),
        catalog_refs: (existing.catalog_refs || []).map((r) => ({ ...r })),
        mcp_servers: toEditableMcpRows(existing.mcp_servers),
      }
    : {
        preset_id: '',
        name: '',
        description: '',
        cwd: previewCwd,
        model: st.meta?.default_model || '',
        exclude_default_components: true,
        system_prompt: '',
        tools: defaultToolsFromMeta(st.meta),
        inherit_mcp: false,
        catalog_refs: [],
        mcp_servers: [],
      };

  store.setDrawer({
    type: 'preset-form',
    presetId: existing?.preset_id || null,
    form,
    submitting: false,
    error: null,
    validationError: null,
  });
  loadMcpCatalog(previewCwd);
}

async function resyncSnapshot({ includeMeta = false } = {}) {
  if (resyncInFlight) return resyncInFlight;
  resyncInFlight = (async () => {
    try {
      const needMeta = includeMeta || !store.getState().meta;
      const [meta, agentList, presetList] = await Promise.all([
        needMeta ? api.getMeta() : Promise.resolve(null),
        api.listAgents(),
        api.listPresets(),
      ]);
      store.applySnapshot({
        meta: meta || undefined,
        agentList,
        presetList,
        preserveSelection: true,
      });
      const selectedId = store.getState().selectedAgentId;
      if (selectedId) {
        await loadAgentDetail(selectedId, { silentLoading: true });
      }
    } catch (err) {
      if (store.getState().agents.length === 0) {
        store.setBootstrapError(err);
      } else {
        store.showToast(`刷新快照失败：${formatErrorBrief(err)}`);
      }
    } finally {
      resyncInFlight = null;
    }
  })();
  return resyncInFlight;
}

const sseClient = createSseClient({
  url: '/api/events',
  onStatusChange(status) {
    store.setHubStatus(status);
  },
  onReconnectOpen() {
    resyncSnapshot({ includeMeta: !store.getState().meta });
  },
  onEvent(ev) {
    const outcome = store.applyEvent(ev);
    if (outcome.needsResync) {
      resyncSnapshot();
      return;
    }
    if (outcome.autoSelectedId) {
      loadAgentDetail(outcome.autoSelectedId);
      return;
    }
    if (outcome.selectionChanged && outcome.nextSelectedId) {
      loadAgentDetail(outcome.nextSelectedId);
    }
  },
});

async function bootstrap({ reconnectStream = false } = {}) {
  store.setBootstrapLoading(true);
  try {
    const [meta, agentList, presetList] = await Promise.all([
      api.getMeta(),
      api.listAgents(),
      api.listPresets(),
    ]);
    store.applySnapshot({ meta, agentList, presetList, preserveSelection: true });

    const selectedId = store.getState().selectedAgentId;
    if (selectedId) {
      await loadAgentDetail(selectedId);
    }

    if (reconnectStream) {
      sseClient.reconnect();
    } else {
      sseClient.connect();
    }
  } catch (err) {
    store.setBootstrapError(err);
  }
}

async function handleReconnect() {
  if (!store.getState().meta) {
    await bootstrap({ reconnectStream: true });
    return;
  }
  sseClient.reconnect();
  await resyncSnapshot({ includeMeta: true });
}

async function handleSendMessage(agentId, { prompt, interrupt, wait }) {
  const cleaned = String(prompt || '').trim();
  if (!cleaned) {
    store.setComposerError({ code: 'EMPTY_PROMPT', message: '请先输入指令内容。' });
    return;
  }
  store.setComposerError(null);
  store.setComposerSending(true);
  try {
    const res = await api.sendMessage(agentId, {
      prompt: cleaned,
      source: 'human',
      interrupt: interrupt !== false,
      wait: Boolean(wait),
    });
    store.clearDraft(agentId);
    store.recordDispatchedTurn(agentId, res);
    if (res.interrupted_turn_id) {
      store.showToast(`已打断 ${res.interrupted_turn_id} 并派发 ${res.turn_id}`);
    } else if (wait && !res.timed_out) {
      store.showToast(`轮次 ${res.turn_id} 已完成`);
    } else {
      store.showToast(`已派发 ${res.turn_id}（可复制 wait 命令）`);
    }
  } catch (err) {
    store.setComposerError(err);
    store.showToast(`发送失败：${formatErrorBrief(err)}`);
  } finally {
    store.setComposerSending(false);
  }
}

async function handleCancelAgent(agentId) {
  try {
    const res = await api.cancelAgent(agentId, '用户在控制台点击立即打断');
    if (res.cancelled_turn_id) {
      store.showToast(`已发送打断信号 (${res.cancelled_turn_id})`);
    } else {
      store.showToast('当前无运行中轮次');
    }
  } catch (err) {
    store.setComposerError(err);
    store.showToast(`打断失败：${formatErrorBrief(err)}`);
  }
}

async function handleRetryTurn(agentId, turnId) {
  store.setComposerError(null);
  store.setComposerSending(true);
  try {
    const opts = store.getState().composerOptions;
    const res = await api.retryTurn(agentId, turnId, {
      source: 'human',
      interrupt: opts.interrupt !== false,
      wait: Boolean(opts.wait),
    });
    store.recordDispatchedTurn(agentId, res);
    store.showToast(`已重试并派发 ${res.turn_id}`);
  } catch (err) {
    store.setComposerError(err);
    store.showToast(`重试失败：${formatErrorBrief(err)}`);
  } finally {
    store.setComposerSending(false);
  }
}

async function handleCloseAgent(agentId) {
  try {
    const summary = await api.closeAgent(agentId);
    store.applyEvent({
      type: 'agent.updated',
      agent_id: summary.agent_id,
      payload: { agent: summary },
    });
    store.showToast(`已关闭 Agent：${summary.name}`);
  } catch (err) {
    store.patchDrawer({ error: { code: err.code, message: err.message } });
    store.showToast(`关闭失败：${formatErrorBrief(err)}`);
  }
}

async function handleReopenAgent(agentId) {
  try {
    const summary = await api.reopenAgent(agentId);
    store.applyEvent({
      type: 'agent.updated',
      agent_id: summary.agent_id,
      payload: { agent: summary },
    });
    store.setComposerError(null);
    store.showToast(`已重新激活 Agent：${summary.name}`);
  } catch (err) {
    store.patchDrawer({ error: { code: err.code, message: err.message } });
    store.setComposerError(err);
    store.showToast(`激活失败：${formatErrorBrief(err)}`);
  }
}

async function handleCloneAgent(agentId) {
  try {
    const detail = await api.cloneAgent(agentId, { created_by: 'human' });
    store.setSelectedAgent(detail.agent_id);
    store.setAgentDetail(detail);
    store.setDrawer(null);
    store.showToast(`已克隆 Agent：${detail.name}`);
  } catch (err) {
    store.patchDrawer({ error: { code: err.code, message: err.message } });
    store.showToast(`克隆失败：${formatErrorBrief(err)}`);
  }
}

async function handleConfirmDeleteAgent(agentId) {
  try {
    await api.deleteAgent(agentId);
    const outcome = store.applyEvent({
      type: 'agent.deleted',
      agent_id: null,
      payload: { agent_id: agentId },
    });
    store.setDrawer(null);
    if (outcome.selectionChanged && outcome.nextSelectedId) {
      loadAgentDetail(outcome.nextSelectedId);
    }
    store.showToast('已删除常驻 Agent');
  } catch (err) {
    store.patchDrawer({ error: { code: err.code, message: err.message } });
    store.showToast(`删除失败：${formatErrorBrief(err)}`);
  }
}

async function handleConfirmDeletePreset(presetId) {
  try {
    await api.deletePreset(presetId);
    store.applyEvent({
      type: 'preset.deleted',
      payload: { preset_id: presetId },
    });
    store.patchDrawer({ confirmDeletePresetId: null, error: null });
    store.showToast('已删除角色预设');
  } catch (err) {
    store.patchDrawer({ error: { code: err.code, message: err.message } });
    store.showToast(`删除预设失败：${formatErrorBrief(err)}`);
  }
}

async function handleSubmitAgentCreate(payload) {
  store.patchDrawer({ submitting: true, error: null, validationError: null });
  try {
    const detail = await api.createAgent(payload);
    store.setSelectedAgent(detail.agent_id);
    store.setAgentDetail(detail);
    store.setDrawer(null);
    store.showToast(`已创建常驻 Agent：${detail.name}`);
  } catch (err) {
    store.patchDrawer({
      submitting: false,
      error: { code: err.code, message: err.message },
    });
  }
}

async function handleSubmitAgentUpdate(agentId, payload) {
  store.patchDrawer({ submitting: true, error: null, validationError: null });
  try {
    const detail = await api.updateAgent(agentId, payload);
    store.setAgentDetail(detail);
    store.setDrawer(null);
    store.showToast(`已更新配置：${detail.name}`);
  } catch (err) {
    store.patchDrawer({
      submitting: false,
      error: { code: err.code, message: err.message },
    });
  }
}

async function handleSubmitPresetCreate(payload) {
  store.patchDrawer({ submitting: true, error: null, validationError: null });
  try {
    const created = await api.createPreset(payload);
    store.applyEvent({ type: 'preset.created', payload: { preset: created } });
    openPresetsDrawer();
    store.showToast(`已新建预设：${created.name}`);
  } catch (err) {
    store.patchDrawer({
      submitting: false,
      error: { code: err.code, message: err.message },
    });
  }
}

async function handleSubmitPresetUpdate(presetId, payload) {
  store.patchDrawer({ submitting: true, error: null, validationError: null });
  try {
    const updated = await api.updatePreset(presetId, payload);
    store.applyEvent({ type: 'preset.updated', payload: { preset: updated } });
    openPresetsDrawer();
    store.showToast(`已更新预设：${updated.name}`);
  } catch (err) {
    store.patchDrawer({
      submitting: false,
      error: { code: err.code, message: err.message },
    });
  }
}

const railCallbacks = {
  onSelectAgent(agentId) {
    store.setSelectedAgent(agentId);
    loadAgentDetail(agentId);
  },
  onFilterProject(cwd) {
    store.setFilter({ cwd });
  },
  onFilterOrigin(origin) {
    store.setFilter({ origin });
  },
  onSearchChange(search) {
    store.setFilter({ search });
  },
  onOpenCreate() {
    openCreateAgentDrawer();
  },
  onOpenPresets() {
    openPresetsDrawer();
  },
  onReconnect() {
    handleReconnect();
  },
};

const workspaceCallbacks = {
  onToggleMobileRail() {
    store.setMobileRailOpen(!store.getState().mobileRailOpen);
  },
  onOpenCreate() {
    openCreateAgentDrawer();
  },
  onOpenInspector(agentId) {
    store.setDrawer({
      type: 'inspector',
      agentId,
      error: null,
      confirmDeleteAgentId: null,
    });
  },
  onCancelAgent(agentId) {
    handleCancelAgent(agentId);
  },
  onReopenAgent(agentId) {
    handleReopenAgent(agentId);
  },
  onCopyText(text, label) {
    copyText(text, label);
  },
  onToggleThinking(turnId, thinkingId) {
    store.toggleThinking(turnId, thinkingId);
  },
  onToggleToolCall(turnId, toolCallId) {
    store.toggleToolCall(turnId, toolCallId);
  },
  onRetryTurn(agentId, turnId) {
    handleRetryTurn(agentId, turnId);
  },
  onDraftChange(value) {
    const activeId = store.getState().selectedAgentId;
    if (activeId) store.setDraft(activeId, value);
  },
  onToggleInterrupt(checked) {
    store.setComposerOptions({ interrupt: checked });
  },
  onToggleWait(checked) {
    store.setComposerOptions({ wait: checked });
  },
  onSendMessage(agentId, opts) {
    handleSendMessage(agentId, opts);
  },
  onDismissComposerError() {
    store.setComposerError(null);
  },
  onReconnect() {
    handleReconnect();
  },
};

const drawerCallbacks = {
  onClose() {
    store.setDrawer(null);
  },
  onCopyText(text, label) {
    copyText(text, label);
  },
  onEditAgent(agentId) {
    openEditAgentDrawer(agentId);
  },
  onCloneAgent(agentId) {
    handleCloneAgent(agentId);
  },
  onCloseAgent(agentId) {
    handleCloseAgent(agentId);
  },
  onReopenAgent(agentId) {
    handleReopenAgent(agentId);
  },
  onRequestDeleteAgent(agentId) {
    store.patchDrawer({ confirmDeleteAgentId: agentId });
  },
  onCancelDeleteAgent() {
    store.patchDrawer({ confirmDeleteAgentId: null });
  },
  onConfirmDeleteAgent(agentId) {
    handleConfirmDeleteAgent(agentId);
  },
  onUsePreset(presetId) {
    openCreateAgentDrawer(presetId);
  },
  onNewPreset() {
    openPresetFormDrawer();
  },
  onEditPreset(presetId) {
    openPresetFormDrawer(presetId);
  },
  onRequestDeletePreset(presetId) {
    store.patchDrawer({ confirmDeletePresetId: presetId });
  },
  onCancelDeletePreset() {
    store.patchDrawer({ confirmDeletePresetId: null });
  },
  onConfirmDeletePreset(presetId) {
    handleConfirmDeletePreset(presetId);
  },
  onFormChange(patch, opts) {
    store.patchDrawerForm(patch, opts);
  },
  onFormValidationError(message) {
    store.patchDrawer({ validationError: message, error: null });
  },
  onApplyPresetToForm(presetId) {
    const st = store.getState();
    const form = st.drawer?.form;
    if (!form) return;
    if (!presetId) {
      store.patchDrawerForm({ preset_id: '' }, { rerender: true });
      return;
    }
    const preset = st.presets.find((p) => p.preset_id === presetId);
    if (!preset) return;
    store.patchDrawerForm(
      {
        preset_id: preset.preset_id,
        name: form.name || `${preset.name} #${st.agents.length + 1}`,
        model: preset.model || st.meta?.default_model || '',
        exclude_default_components: preset.exclude_default_components !== false,
        system_prompt: preset.system_prompt || '',
        tools: [...(preset.tools || [])],
        inherit_mcp: Boolean(preset.inherit_mcp),
        catalog_refs: (preset.catalog_refs || []).map((r) => ({ ...r })),
        mcp_servers: toEditableMcpRows(preset.mcp_servers),
      },
      { rerender: true },
    );
  },
  onRefreshMcpCatalog(cwd) {
    loadMcpCatalog(cwd);
  },
  onSubmitAgentCreate(payload) {
    handleSubmitAgentCreate(payload);
  },
  onSubmitAgentUpdate(agentId, payload) {
    handleSubmitAgentUpdate(agentId, payload);
  },
  onSubmitPresetCreate(payload) {
    handleSubmitPresetCreate(payload);
  },
  onSubmitPresetUpdate(presetId, payload) {
    handleSubmitPresetUpdate(presetId, payload);
  },
};

function renderToast(toast) {
  if (!toastEl || !toast || toast.id === lastToastId) return;
  lastToastId = toast.id;
  toastEl.textContent = toast.message;
  toastEl.classList.add('show');
  if (toastTimer !== null) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toastEl.classList.remove('show');
    toastTimer = null;
  }, 2400);
}

function render(reason) {
  const st = store.getState();
  if (reason === 'toast') {
    renderToast(st.toast);
    return;
  }

  if (railBackdropEl) {
    railBackdropEl.classList.toggle('open', Boolean(st.mobileRailOpen));
  }

  if (reason === 'mobile-rail') {
    renderRail(railEl, store.getRailState(), railCallbacks);
    return;
  }

  if (reason === 'filter') {
    renderRail(railEl, store.getRailState(), railCallbacks);
    return;
  }

  if (reason === 'drawer' || reason === 'drawer-form' || reason === 'mcp-catalog') {
    renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    return;
  }

  if (reason === 'tick') {
    renderRail(railEl, store.getRailState(), railCallbacks);
    renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks);
    return;
  }

  renderRail(railEl, store.getRailState(), railCallbacks);
  renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks);
  renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
  renderToast(st.toast);
}

store.subscribe((_state, reason) => {
  render(reason);
});

if (railBackdropEl) {
  railBackdropEl.addEventListener('click', () => {
    store.setMobileRailOpen(false);
  });
}

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') {
    if (store.getState().drawer) {
      store.setDrawer(null);
      return;
    }
    if (store.getState().mobileRailOpen) {
      store.setMobileRailOpen(false);
    }
  }
});

// Live 1-second visual elapsed timer (fires render ONLY when an agent has status === 'running').
const tickerId = setInterval(() => {
  store.tickElapsed(1000);
}, 1000);

window.addEventListener('beforeunload', () => {
  clearInterval(tickerId);
  sseClient.close();
});

// Initial render (shows dimension-preserving skeletons) + bootstrap
render('init');
bootstrap();
