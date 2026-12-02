/**
 * Application entry point (v2): bootstraps REST + SSE, wires all pure UI callbacks,
 * coordinates race-safe loads (projects, agents, sessions, fs, usage, models, uploads),
 * preserves strict fail-closed Send/Stop (interrupt: false) and error-only toast channel.
 */

import { SLASH_COMMANDS, resolveAvailableModels } from '../ui/composer_popovers.js';
import { formatArgsValue, renderDrawer } from '../ui/drawer.js';
import { t } from '../ui/i18n.js';
import { ICONS } from '../ui/icons.js';
import { esc } from '../ui/markdown.js';
import { renderRail } from '../ui/rail.js';
import { renderWorkspace } from '../ui/workspace.js';
import { createApi } from './api.js';
import { dispatchSlashCommand } from './slash_commands.js';
import { createSseClient } from './sse.js';
import { createStore } from './store.js';

const railEl = document.getElementById('rail');
const railBackdropEl = document.getElementById('railBackdrop');
const workspaceEl = document.getElementById('workspace');
const drawerBackdropEl = document.getElementById('drawerBackdrop');
const errorToastEl = document.getElementById('errorToast');

const store = createStore();
const currentLocale = () => store.getState().locale;
const api = createApi({ getLocale: currentLocale });

function syncDocumentLocale(locale) {
  const lang = locale === 'zh' ? 'zh-CN' : 'en';
  if (document.documentElement.lang !== lang) {
    document.documentElement.lang = lang;
  }
  document.title = t('doc.title', {}, locale);
  if (railEl) {
    railEl.setAttribute('aria-label', t('doc.railAriaLabel', {}, locale));
  }
  if (drawerBackdropEl) {
    drawerBackdropEl.setAttribute('aria-label', t('doc.drawerAriaLabel', {}, locale));
  }
}

let detailReqSeq = 0;
let loadOlderReqSeq = 0;
let traceFetchEpoch = 0;
const traceFetchInFlight = new Map();
let catalogReqSeq = 0;
let historyReqSeq = 0;
let fsReqSeq = 0;
let usageReqSeq = 0;
let modelsReqSeq = 0;
let runtimeReqSeq = 0;
let settingsLoadSeq = 0;
let settingsPutSeq = 0;
const agentMcpsReqSeqByAgent = new Map();
let mcpsRuntimeReqSeq = 0;
let historySearchTimer = null;

function nextAgentMcpsSeq(agentId) {
  const next = (agentMcpsReqSeqByAgent.get(agentId) || 0) + 1;
  agentMcpsReqSeqByAgent.set(agentId, next);
  return next;
}

function getAgentMcpsSeq(agentId) {
  return agentMcpsReqSeqByAgent.get(agentId) || 0;
}
let fsPathInputDirty = false;
let resyncInFlight = null;
let errorToastTimer = null;
let copiedWaitTimer = null;
let lastErrorToastId = 0;

function resetTraceFetchState() {
  traceFetchEpoch += 1;
  traceFetchInFlight.clear();
}

function ensureModelsLoaded() {
  const st = store.getState();
  if (!st.modelsCatalog.loading && (!st.modelsCatalog.data || st.modelsCatalog.error)) {
    void loadModels({ refresh: false });
  }
}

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

function formatErrorBrief(err) {
  const fallback = t('common.operationFailed', {}, currentLocale());
  if (!err) return fallback;
  const code = err.code ? `[${err.code}] ` : '';
  return `${code}${err.message || fallback}`;
}

function isRealProjectId(projectId) {
  return Boolean(projectId) && !String(projectId).startsWith('cwd:');
}

function markCopiedWait(value) {
  store.setCopiedWaitCommand(value);
  if (copiedWaitTimer !== null) clearTimeout(copiedWaitTimer);
  copiedWaitTimer = setTimeout(() => {
    if (store.getState().copiedWaitCommand === value) {
      store.setCopiedWaitCommand(null);
    }
    copiedWaitTimer = null;
  }, 1600);
}

function copyText(text, label) {
  const value = String(text ?? '');
  if (!value) return;
  const resolvedLabel = label || t('common.copyContent', {}, currentLocale());
  const onSuccess = () => {
    // Zero success toast: inline checkmark feedback for wait command, quiet for snippets.
    if (value.startsWith('agy-agent wait')) {
      markCopiedWait(value);
    }
  };
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    navigator.clipboard
      .writeText(value)
      .then(onSuccess)
      .catch(() => fallbackCopy(value, resolvedLabel, onSuccess));
  } else {
    fallbackCopy(value, resolvedLabel, onSuccess);
  }
}

function fallbackCopy(value, label, onSuccess) {
  const ta = document.createElement('textarea');
  ta.value = value;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand('copy');
    onSuccess();
  } catch (_err) {
    store.showErrorToast(t('biz.copyFailed', { label }, currentLocale()));
  } finally {
    document.body.removeChild(ta);
  }
}

async function loadAgentDetail(agentId, { silentLoading = false } = {}) {
  if (!agentId) return;
  const reqId = ++detailReqSeq;
  loadOlderReqSeq += 1;
  resetTraceFetchState();
  if (!silentLoading) {
    store.setDetailLoading(true);
  }
  const cachedMcps = store.getState().agentMcpsByAgent?.[agentId];
  void loadAgentMcps(agentId, { silent: silentLoading || Boolean(cachedMcps?.data) });
  try {
    const detail = await api.getAgent(agentId, {
      include_turns: true,
      turn_limit: 10,
      trace_mode: 'summary',
    });
    if (reqId !== detailReqSeq) return;
    store.setAgentDetail(detail);
  } catch (err) {
    if (reqId !== detailReqSeq) return;
    store.setDetailLoading(false);
    store.setComposerError(err);
    store.showErrorToast(
      t('biz.loadSessionFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
  }
}

async function handleLoadOlderTurns(agentId) {
  const st = store.getState();
  const detail = st.selectedAgentDetail;
  if (!agentId || !detail || detail.agent_id !== agentId) return;
  if (st.pagination.loading || !detail.has_more_turns || !detail.oldest_turn_id) return;

  const sessionId = detail.active_session_id || '';
  const beforeTurnId = detail.oldest_turn_id;
  const reqId = ++loadOlderReqSeq;
  store.setPaginationState({ loading: true, error: null });
  try {
    const res = await api.getMessages(agentId, {
      session_id: sessionId || undefined,
      before_turn_id: beforeTurnId,
      limit: 10,
      trace_mode: 'summary',
    });
    const latest = store.getState().selectedAgentDetail;
    if (
      reqId !== loadOlderReqSeq ||
      !latest ||
      latest.agent_id !== agentId ||
      String(latest.active_session_id || '') !== String(sessionId)
    ) {
      return;
    }
    store.prependOlderMessages(agentId, sessionId, res);
  } catch (err) {
    const latest = store.getState().selectedAgentDetail;
    if (
      reqId !== loadOlderReqSeq ||
      !latest ||
      latest.agent_id !== agentId ||
      String(latest.active_session_id || '') !== String(sessionId)
    ) {
      return;
    }
    store.setPaginationState({
      loading: false,
      error: { code: err.code, message: err.message },
    });
  }
}

async function handleFetchTurnTrace(agentId, turnId) {
  const detail = store.getState().selectedAgentDetail;
  if (!agentId || !turnId || !detail || detail.agent_id !== agentId) return;
  const sessionId = detail.active_session_id || '';
  const inflightKey = `${agentId}:${sessionId}:${turnId}`;
  if (traceFetchInFlight.has(inflightKey)) return;

  const epoch = traceFetchEpoch;
  traceFetchInFlight.set(inflightKey, epoch);
  store.setTraceFetchState(turnId, { loading: true, error: null });
  try {
    const res = await api.getMessages(agentId, {
      session_id: sessionId || undefined,
      turn_id: turnId,
      trace_mode: 'full',
    });
    const latest = store.getState().selectedAgentDetail;
    if (
      epoch !== traceFetchEpoch ||
      !latest ||
      latest.agent_id !== agentId ||
      String(latest.active_session_id || '') !== String(sessionId)
    ) {
      return;
    }
    const turns = Array.isArray(res?.turns) ? res.turns : [];
    const fullTurn = turns.find((t) => t.turn_id === turnId) || turns[0] || null;
    if (!fullTurn) {
      store.setTraceFetchState(turnId, {
        loading: false,
        error: { code: 'TURN_NOT_FOUND', message: t('biz.turnNotFound', {}, currentLocale()) },
      });
      return;
    }
    store.applyTurnFullTrace(agentId, sessionId, fullTurn);
  } catch (err) {
    const latest = store.getState().selectedAgentDetail;
    if (
      epoch !== traceFetchEpoch ||
      !latest ||
      latest.agent_id !== agentId ||
      String(latest.active_session_id || '') !== String(sessionId)
    ) {
      return;
    }
    store.setTraceFetchState(turnId, {
      loading: false,
      error: { code: err.code, message: err.message },
    });
  } finally {
    if (traceFetchInFlight.get(inflightKey) === epoch) {
      traceFetchInFlight.delete(inflightKey);
    }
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

async function loadUsage({ refresh = false } = {}) {
  const reqId = ++usageReqSeq;
  store.setUsage({ loading: true, error: null });
  try {
    const data = await api.getUsage({ refresh });
    if (reqId !== usageReqSeq) return;
    store.setUsage({ loading: false, error: null, data });
  } catch (err) {
    if (reqId !== usageReqSeq) return;
    store.setUsage({
      loading: false,
      error: { code: err.code, message: err.message },
    });
  }
}

async function loadModels({ refresh = false } = {}) {
  const reqId = ++modelsReqSeq;
  store.setModelsCatalog({ loading: true, error: null });
  try {
    const data = await api.getModels({ refresh });
    if (reqId !== modelsReqSeq) return;
    store.setModelsCatalog({ loading: false, error: null, data });
  } catch (err) {
    if (reqId !== modelsReqSeq) return;
    store.setModelsCatalog({
      loading: false,
      error: { code: err.code, message: err.message },
    });
  }
}

async function loadRuntime({ silent = false } = {}) {
  const reqId = ++runtimeReqSeq;
  if (!silent) {
    store.setRuntime({ loading: true, error: null });
  }
  try {
    const data = await api.getRuntime();
    if (reqId !== runtimeReqSeq) return;
    store.setRuntime({
      loading: false,
      updating: data?.update_status === 'updating',
      error: null,
      data,
    });
  } catch (err) {
    if (reqId !== runtimeReqSeq) return;
    store.setRuntime({
      loading: false,
      error: { code: err.code, message: err.message },
    });
  }
}

function applySettingsOutcome(reqId, outcome, { silentError = false } = {}) {
  if (reqId !== settingsLoadSeq) return;
  if (outcome.ok) {
    const mode = outcome.data?.system_prompt_mode ?? null;
    store.setSettingsState({
      systemPromptMode: mode,
      settingsEditable: Boolean(mode),
    });
    return;
  }
  const repairable = outcome.err?.code === 'INVALID_STORED_SETTING';
  store.setSettingsState({
    systemPromptMode: null,
    settingsEditable: repairable,
  });
  if (!silentError || repairable) {
    store.showErrorToast(
      t('biz.loadPromptModeFailed', { error: formatErrorBrief(outcome.err) }, currentLocale()),
    );
  }
}

async function loadSettings({ silentError = false } = {}) {
  const reqId = ++settingsLoadSeq;
  const outcome = await api.getSettings().then(
    (data) => ({ ok: true, data }),
    (err) => ({ ok: false, err }),
  );
  applySettingsOutcome(reqId, outcome, { silentError });
}

async function handleSystemPromptModeChange(nextMode) {
  const cleaned = String(nextMode || '').trim();
  if (!cleaned) {
    store.setSettingsState({});
    return;
  }
  settingsLoadSeq += 1;
  const putId = ++settingsPutSeq;
  store.setSettingsState({ settingsSaving: true });
  try {
    const updated = await api.updateSettings({ system_prompt_mode: cleaned });
    if (putId !== settingsPutSeq) return;
    store.setSettingsState({
      systemPromptMode: updated?.system_prompt_mode ?? null,
      settingsEditable: Boolean(updated?.system_prompt_mode),
      settingsSaving: false,
    });
  } catch (err) {
    if (putId !== settingsPutSeq) return;
    store.setSettingsState({ settingsSaving: false });
    store.showErrorToast(
      t('biz.switchPromptModeFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
  }
}

function summarizeProcessActionResult(kind, res) {
  const locale = currentLocale();
  const results = Array.isArray(res?.results) ? res.results : [];
  const recycled = Number(res?.recycled_count) || 0;
  const resumed = Number(res?.resumed_count) || 0;
  const failed = Number(res?.failed_count) || 0;
  const firstFailed = results.find((item) => item?.outcome === 'failed') || null;
  const actionError =
    failed > 0
      ? {
          code: firstFailed?.error?.code || 'PROCESS_SWITCH_FAILED',
          message:
            firstFailed?.error?.message ||
            firstFailed?.reason ||
            t('biz.procFailedCount', { count: failed }, locale),
        }
      : null;

  let actionNotice = '';
  if (kind === 'recycle') {
    if (recycled > 0) {
      actionNotice = t('biz.recycledIdleNotice', { count: recycled }, locale);
    } else if (failed === 0) {
      actionNotice = t('biz.noIdleOutdatedNotice', {}, locale);
    }
  } else if (resumed > 0 && recycled > 0) {
    actionNotice = t('biz.resumedAndRecycledNotice', { resumed, recycled }, locale);
  } else if (resumed > 0) {
    actionNotice = t('biz.resumedRunningNotice', { resumed }, locale);
  } else if (recycled > 0) {
    actionNotice = t('biz.recycledCompletedNotice', { recycled }, locale);
  } else if (failed === 0) {
    actionNotice = t('biz.noRunningOutdatedNotice', {}, locale);
  }

  return { actionNotice, actionError };
}

async function handleUpdateRuntime() {
  const rtState = store.getState().runtime;
  if (rtState.updating) return;
  store.setRuntime(
    { updating: true, error: null, actionError: null, actionNotice: '' },
    { reason: 'runtime-ui' },
  );
  try {
    const res = await api.updateRuntime();
    runtimeReqSeq += 1;
    const recycled = Number(res?.recycled_count) || 0;
    const notice =
      recycled > 0 ? t('biz.updateAutoRecycledNotice', { count: recycled }, currentLocale()) : '';
    store.setRuntime({
      loading: false,
      updating: res?.runtime?.update_status === 'updating',
      error: null,
      data: res?.runtime || store.getState().runtime.data,
      actionNotice: notice,
    });
    if (res?.changed) {
      void loadModels({ refresh: false });
    }
  } catch (err) {
    if (err?.code === 'UPDATE_IN_PROGRESS') {
      store.setRuntime(
        { actionError: { code: err.code, message: err.message } },
        { reason: 'runtime-ui' },
      );
      void loadRuntime({ silent: true });
      return;
    }
    store.setRuntime({
      updating: false,
      error: { code: err.code, message: err.message },
    });
  }
}

async function handleRecycleOutdatedIdle() {
  const rtState = store.getState().runtime;
  if (rtState.updating || rtState.pendingBatch) return;
  store.setRuntime(
    { pendingBatch: 'recycle-idle', actionError: null, actionNotice: '' },
    { reason: 'runtime-ui' },
  );
  try {
    const res = await api.recycleRuntimeProcesses();
    runtimeReqSeq += 1;
    const { actionNotice, actionError } = summarizeProcessActionResult('recycle', res);
    store.setRuntime({
      pendingBatch: null,
      data: res?.runtime || store.getState().runtime.data,
      actionNotice,
      actionError,
    });
  } catch (err) {
    store.setRuntime(
      { pendingBatch: null, actionError: { code: err.code, message: err.message } },
      { reason: 'runtime-ui' },
    );
  }
}

async function handleInterruptResumeOutdatedRunning() {
  const rtState = store.getState().runtime;
  if (rtState.updating || rtState.pendingBatch) return;
  store.setRuntime(
    { pendingBatch: 'resume-running', actionError: null, actionNotice: '' },
    { reason: 'runtime-ui' },
  );
  try {
    const res = await api.interruptResumeRuntimeProcesses(null, 'human');
    runtimeReqSeq += 1;
    const { actionNotice, actionError } = summarizeProcessActionResult('resume', res);
    store.setRuntime({
      pendingBatch: null,
      data: res?.runtime || store.getState().runtime.data,
      actionNotice,
      actionError,
    });
  } catch (err) {
    store.setRuntime(
      { pendingBatch: null, actionError: { code: err.code, message: err.message } },
      { reason: 'runtime-ui' },
    );
  }
}

async function handleRecycleRuntimeAgent(agentId) {
  const rtState = store.getState().runtime;
  if (!agentId || rtState.updating || rtState.pendingAgents?.[agentId]) return;
  store.setRuntimeAgentPending(agentId, 'recycle');
  store.setRuntime({ actionError: null, actionNotice: '' }, { reason: 'runtime-ui' });
  try {
    const res = await api.recycleRuntimeProcesses([agentId]);
    runtimeReqSeq += 1;
    const { actionNotice, actionError } = summarizeProcessActionResult('recycle', res);
    store.setRuntimeAgentPending(agentId, null);
    store.setRuntime({
      data: res?.runtime || store.getState().runtime.data,
      actionNotice,
      actionError,
    });
  } catch (err) {
    store.setRuntimeAgentPending(agentId, null);
    store.setRuntime(
      { actionError: { code: err.code, message: err.message } },
      { reason: 'runtime-ui' },
    );
  }
}

async function handleInterruptResumeRuntimeAgent(agentId) {
  const rtState = store.getState().runtime;
  if (!agentId || rtState.updating || rtState.pendingAgents?.[agentId]) return;
  store.setRuntimeAgentPending(agentId, 'resume');
  store.setRuntime({ actionError: null, actionNotice: '' }, { reason: 'runtime-ui' });
  try {
    const res = await api.interruptResumeRuntimeProcesses([agentId], 'human');
    runtimeReqSeq += 1;
    const { actionNotice, actionError } = summarizeProcessActionResult('resume', res);
    store.setRuntimeAgentPending(agentId, null);
    store.setRuntime({
      data: res?.runtime || store.getState().runtime.data,
      actionNotice,
      actionError,
    });
  } catch (err) {
    store.setRuntimeAgentPending(agentId, null);
    store.setRuntime(
      { actionError: { code: err.code, message: err.message } },
      { reason: 'runtime-ui' },
    );
  }
}

async function loadAgentMcps(agentId, { silent = false } = {}) {
  if (!agentId) return;
  const reqId = nextAgentMcpsSeq(agentId);
  if (!silent) {
    store.setAgentMcps(agentId, { loading: true, error: null });
  }
  try {
    const data = await api.getAgentMcps(agentId);
    if (reqId !== getAgentMcpsSeq(agentId)) return;
    store.setAgentMcps(agentId, { loading: false, data, error: null });
  } catch (err) {
    if (reqId !== getAgentMcpsSeq(agentId)) return;
    store.setAgentMcps(agentId, {
      loading: false,
      error: { code: err.code, message: err.message },
    });
  }
}

async function loadMcpsRuntime({ silent = false } = {}) {
  const reqId = ++mcpsRuntimeReqSeq;
  if (!silent) {
    store.setMcpsRuntime({ loading: true, error: null });
  }
  try {
    const data = await api.getMcpsRuntime();
    if (reqId !== mcpsRuntimeReqSeq) return;
    store.setMcpsRuntime({ loading: false, data, error: null });
  } catch (err) {
    if (reqId !== mcpsRuntimeReqSeq) return;
    store.setMcpsRuntime({
      loading: false,
      error: { code: err.code, message: err.message },
    });
  }
}

function summarizeSingleMcpNotice(kind, name, res) {
  const locale = currentLocale();
  const pidPart =
    res?.acp_pid != null ? t('biz.mcpPidPart', { pid: res.acp_pid }, locale) : '';
  if (kind === 'start') {
    return t('biz.mcpStartedNotice', { name, pidPart }, locale);
  }
  if (kind === 'stop') {
    const stopPid =
      res?.acp_pid != null ? t('biz.mcpStopPidPart', { pid: res.acp_pid }, locale) : '';
    return t('biz.mcpStoppedNotice', { name, stopPid }, locale);
  }
  if (res?.resumed_turn_id) {
    const label = name
      ? t('biz.mcpSingleLabel', { name }, locale)
      : t('biz.mcpAllLabel', {}, locale);
    return t('biz.mcpInterruptReconnectNotice', { label, pidPart }, locale);
  }
  if (name) {
    return t('biz.mcpReconnectedNotice', { name, pidPart }, locale);
  }
  return t('biz.mcpReconnectedAllNotice', { pidPart }, locale);
}

async function runSingleAgentMcpAction(agentId, { kind, name = null, interrupt = false }) {
  if (!agentId) return;
  const pendingEntry = store.getState().mcpPending?.singleByAgent?.[agentId];
  if (pendingEntry && (pendingEntry.wholeAgent || (pendingEntry.names || []).length > 0)) {
    return;
  }
  const wholeAgent = name == null;
  store.setSingleMcpPending(agentId, { wholeAgent, name, active: true });
  store.setAgentMcps(agentId, { actionError: null, actionNotice: '' });
  try {
    let res;
    if (kind === 'start') {
      res = await api.startAgentMcp(agentId, { name, interrupt: Boolean(interrupt), source: 'human' });
    } else if (kind === 'stop') {
      res = await api.stopAgentMcp(agentId, { name, interrupt: Boolean(interrupt), source: 'human' });
    } else {
      res = await api.reconnectAgentMcp(agentId, {
        name,
        interrupt: Boolean(interrupt),
        source: 'human',
      });
    }
    nextAgentMcpsSeq(agentId);
    const notice = summarizeSingleMcpNotice(kind, name, res);
    store.setAgentMcps(agentId, {
      loading: false,
      data: res?.agent_mcps || store.getState().agentMcpsByAgent?.[agentId]?.data || null,
      error: null,
      actionNotice: notice,
      actionError: null,
    });
  } catch (err) {
    store.setAgentMcps(agentId, {
      actionError: { code: err.code, message: err.message },
      actionNotice: '',
    });
    // Sync authoritative connection_state & last_error even if SSE delivery lagged.
    void loadAgentMcps(agentId, { silent: true });
  } finally {
    store.setSingleMcpPending(agentId, { wholeAgent, name, active: false });
  }
}

function summarizeBatchMcpNotice(mcpName, res) {
  const locale = currentLocale();
  const reconnected = Array.isArray(res?.reconnected_ids) ? res.reconnected_ids.length : 0;
  const resumed = Array.isArray(res?.resumed_ids) ? res.resumed_ids.length : 0;
  const totalReconnected = reconnected + resumed;
  const skippedRunning = Array.isArray(res?.skipped_running_ids)
    ? res.skipped_running_ids.length
    : 0;
  const skippedClosed = Array.isArray(res?.skipped_closed_ids)
    ? res.skipped_closed_ids.length
    : 0;
  const failedCount = Array.isArray(res?.failed) ? res.failed.length : 0;

  const parts = [];
  if (resumed > 0 && reconnected > 0) {
    parts.push(
      t('biz.batchReconnectedWithResumed', { total: totalReconnected, resumed }, locale),
    );
  } else if (resumed > 0) {
    parts.push(t('biz.batchResumedRunning', { resumed }, locale));
  } else {
    parts.push(t('biz.batchReconnectedIdle', { total: totalReconnected }, locale));
  }
  if (skippedRunning > 0) {
    parts.push(t('biz.batchSkippedRunning', { count: skippedRunning }, locale));
  }
  if (skippedClosed > 0) {
    parts.push(t('biz.batchSkippedClosed', { count: skippedClosed }, locale));
  }
  if (failedCount > 0) {
    parts.push(t('biz.batchFailedCount', { count: failedCount }, locale));
  }
  const summary = parts.join(t('biz.listComma', {}, locale));
  return t('biz.batchNoticeWrap', { name: mcpName, summary }, locale);
}

async function handleBatchReconnectMcp(mcpName, { interrupt = false, onlyRunning = false } = {}) {
  if (!mcpName) return;
  const batchMap = store.getState().mcpPending?.batchByKey || {};
  if (Object.values(batchMap).some(Boolean)) return;

  const mode = interrupt ? 'interrupt' : 'idle';
  store.setBatchMcpPending(mcpName, mode, true);
  store.setMcpsRuntime({ actionError: null, actionNotice: '' });
  try {
    const res = await api.batchReconnectMcp({
      name: mcpName,
      interrupt: Boolean(interrupt),
      only_running: Boolean(onlyRunning),
      source: 'human',
    });
    mcpsRuntimeReqSeq += 1;
    const notice = summarizeBatchMcpNotice(mcpName, res);
    store.setMcpsRuntime({
      loading: false,
      data: res?.runtime || store.getState().mcpsRuntime.data,
      error: null,
      actionNotice: notice,
      actionError: null,
    });
  } catch (err) {
    store.setMcpsRuntime({
      actionError: { code: err.code, message: err.message },
      actionNotice: '',
    });
    void loadMcpsRuntime({ silent: true });
  } finally {
    store.setBatchMcpPending(mcpName, mode, false);
  }
}

async function loadSessions(agentId, q = '') {
  if (!agentId) return;
  const reqId = ++historyReqSeq;
  store.setHistory({ agentId, loading: true, error: null, query: q });
  try {
    const res = await api.listSessions(agentId, { q });
    if (reqId !== historyReqSeq) return;
    store.setHistory({
      agentId,
      loading: false,
      error: null,
      sessions: Array.isArray(res.items) ? res.items : [],
    });
  } catch (err) {
    if (reqId !== historyReqSeq) return;
    store.setHistory({
      agentId,
      loading: false,
      error: { code: err.code, message: err.message },
    });
  }
}

async function loadFsList(path = '') {
  const reqId = ++fsReqSeq;
  fsPathInputDirty = false;
  store.setFsBrowser({ loading: true, error: null, submitError: null });
  try {
    const res = await api.listFs({ path: path || undefined, include_hidden: false });
    if (reqId !== fsReqSeq) return;
    const patch = {
      loading: false,
      error: null,
      current_path: res.current_path || '',
      parent_path: res.parent_path || null,
      entries: Array.isArray(res.entries) ? res.entries : [],
      projectName: '',
      submitError: null,
    };
    if (!fsPathInputDirty) {
      patch.pathInput = res.current_path || '';
    }
    store.setFsBrowser(patch);
  } catch (err) {
    if (reqId !== fsReqSeq) return;
    store.setFsBrowser({
      loading: false,
      error: { code: err.code, message: err.message },
    });
  }
}

function openCreateAgentDrawer({
  presetId = '',
  projectId = null,
  cwd = '',
  projectName = '',
  lockCwd = false,
} = {}) {
  const st = store.getState();
  const preset = presetId ? st.presets.find((p) => p.preset_id === presetId) : null;
  const fallbackCwd =
    st.projects[0]?.cwd || st.meta?.known_projects?.[0] || '';
  const initialCwd = String(cwd || '').trim() || fallbackCwd;

  const form = {
    preset_id: preset ? preset.preset_id : '',
    name: preset ? `${preset.name} #${st.agents.length + 1}` : '',
    cwd: initialCwd,
    model: preset ? preset.model : st.meta?.default_model || '',
    system_prompt: preset ? preset.system_prompt : '',
    inherit_mcp: preset ? Boolean(preset.inherit_mcp) : false,
    catalog_refs: preset ? (preset.catalog_refs || []).map((r) => ({ ...r })) : [],
    mcp_servers: preset ? toEditableMcpRows(preset.mcp_servers) : [],
  };

  store.setDrawer({
    type: 'create',
    lockCwd: Boolean(lockCwd),
    projectId: isRealProjectId(projectId) ? projectId : null,
    projectName: projectName || '',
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
  if (agent.status === 'closed') {
    store.showErrorToast(t('biz.editClosedToast', {}, currentLocale()));
    return;
  }

  const form = {
    agent_id: agent.agent_id,
    name: agent.name || '',
    cwd: agent.cwd || '',
    model: agent.model || st.meta?.default_model || '',
    system_prompt: agent.system_prompt || '',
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
  const previewCwd = st.projects[0]?.cwd || st.meta?.known_projects?.[0] || '';

  const form = existing
    ? {
        preset_id: existing.preset_id,
        name: existing.name || '',
        description: existing.description || '',
        cwd: previewCwd,
        model: existing.model || st.meta?.default_model || '',
        system_prompt: existing.system_prompt || '',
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
        system_prompt: '',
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

function openHistoryDrawer(agentId) {
  if (!agentId) return;
  store.setDrawer({
    type: 'history',
    agentId,
    query: '',
    error: null,
    confirmDeleteSessionId: null,
  });
  loadSessions(agentId, '');
}

function openInspectorDrawer(agentId, { focusSection = null } = {}) {
  if (!agentId) return;
  store.setDrawer({
    type: 'inspector',
    agentId,
    focusSection: focusSection || null,
    openedAt: Date.now(),
    opSnippetTab: 'send',
    error: null,
    confirmDeleteAgentId: null,
  });
  const cached = store.getState().agentMcpsByAgent?.[agentId];
  void loadAgentMcps(agentId, { silent: Boolean(cached?.data) });
}

function openQuotaDrawer() {
  store.setDrawer({
    type: 'quota',
    modelQuery: '',
  });
  const st = store.getState();
  if (!st.runtime.loading) {
    void loadRuntime({ silent: Boolean(st.runtime.data) });
  }
  if (!st.mcpsRuntime.loading) {
    void loadMcpsRuntime({ silent: Boolean(st.mcpsRuntime.data) });
  }
  if (!st.usage.loading && (!st.usage.data || st.usage.error)) {
    void loadUsage({ refresh: false });
  }
  if (!st.modelsCatalog.loading) {
    void loadModels({ refresh: false });
  }
}

function openFsBrowserDrawer(initialPath = '') {
  store.setDrawer({
    type: 'fs-browser',
    error: null,
  });
  loadFsList(initialPath);
}

async function resyncSnapshot({ includeMeta = false } = {}) {
  if (resyncInFlight) return resyncInFlight;
  resyncInFlight = (async () => {
    try {
      const needMeta = includeMeta || !store.getState().meta;
      const [meta, projectList, agentList, presetList] = await Promise.all([
        needMeta ? api.getMeta() : Promise.resolve(null),
        api.listProjects(),
        api.listAgents(),
        api.listPresets(),
      ]);
      store.applySnapshot({
        meta: meta || undefined,
        projectList,
        agentList,
        presetList,
        preserveSelection: true,
      });
      const selectedId = store.getState().selectedAgentId;
      if (selectedId) {
        await loadAgentDetail(selectedId, { silentLoading: true });
      }
      void loadRuntime({ silent: true });
      void loadMcpsRuntime({ silent: true });
      void loadSettings({ silentError: true });
    } catch (err) {
      if (store.getState().agents.length === 0 && store.getState().projects.length === 0) {
        store.setBootstrapError(err);
      } else {
        store.showErrorToast(
          t('biz.refreshSnapshotFailed', { error: formatErrorBrief(err) }, currentLocale()),
        );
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
      return;
    }
    if (outcome.reloadDetailForAgentId) {
      loadAgentDetail(outcome.reloadDetailForAgentId, { silentLoading: true });
    }
    if (outcome.runtimeVersionChanged) {
      void loadModels({ refresh: false });
    }
    if (outcome.mcpUpdatedAgentId) {
      nextAgentMcpsSeq(outcome.mcpUpdatedAgentId);
    }
    if (outcome.mcpsRuntimeUpdated) {
      mcpsRuntimeReqSeq += 1;
    }
    if (outcome.settingsUpdated) {
      settingsLoadSeq += 1;
    }
    if (outcome.updatedAgentId) {
      const curState = store.getState();
      const pendingEntry = curState.mcpPending?.singleByAgent?.[outcome.updatedAgentId];
      const isPending = Boolean(
        pendingEntry && (pendingEntry.wholeAgent || (pendingEntry.names || []).length > 0),
      );
      const isRelevant =
        outcome.updatedAgentId === curState.selectedAgentId ||
        (curState.drawer?.type === 'inspector' &&
          curState.drawer.agentId === outcome.updatedAgentId);
      if (isRelevant && !isPending) {
        void loadAgentMcps(outcome.updatedAgentId, { silent: true });
      }
    }
  },
});

async function bootstrap({ reconnectStream = false } = {}) {
  store.setBootstrapLoading(true);
  const settingsReqId = ++settingsLoadSeq;
  try {
    // Critical path: NEVER await /api/usage here (can take 10-22s on cold CLI call).
    const [meta, projectList, agentList, presetList, settingsResult] = await Promise.all([
      api.getMeta(),
      api.listProjects(),
      api.listAgents(),
      api.listPresets(),
      api.getSettings().then(
        (data) => ({ ok: true, data }),
        (err) => ({ ok: false, err }),
      ),
    ]);
    applySettingsOutcome(settingsReqId, settingsResult);
    store.applySnapshot({
      meta,
      projectList,
      agentList,
      presetList,
      preserveSelection: true,
    });

    const selectedId = store.getState().selectedAgentId;
    if (selectedId) {
      await loadAgentDetail(selectedId);
    }

    if (reconnectStream) {
      sseClient.reconnect();
    } else {
      sseClient.connect();
    }

    // Background non-blocking Runtime, MCP Runtime & Quota warm-up
    void loadRuntime();
    void loadMcpsRuntime({ silent: true });
    void loadUsage({ refresh: false });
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

// ---------------------------------------------------------------------------
// Project Actions (Zero Success Toast)
// ---------------------------------------------------------------------------

async function handleDropProjectPath(cwd) {
  const cleaned = String(cwd || '').trim();
  if (!cleaned) {
    openFsBrowserDrawer();
    return;
  }
  try {
    const res = await api.ensureProject({ cwd: cleaned });
    if (res?.project) {
      store.upsertProjectRecord(res.project);
      store.expandProject(res.project.project_id);
    }
  } catch (err) {
    store.showErrorToast(
      t('biz.addProjectFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
  }
}

async function handleConfirmAddProject({ cwd, name }) {
  store.setFsBrowser({ submitting: true, submitError: null });
  try {
    const res = await api.ensureProject({ cwd, name });
    if (res?.project) {
      store.upsertProjectRecord(res.project);
      store.expandProject(res.project.project_id);
    }
    store.setFsBrowser({ submitting: false, submitError: null });
    store.setDrawer(null);
  } catch (err) {
    store.setFsBrowser({
      submitting: false,
      submitError: { code: err.code, message: err.message },
    });
    store.showErrorToast(
      t('biz.addProjectFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
  }
}

async function handleCommitRenameProject(projectId, nextName) {
  const st = store.getState();
  const current = st.projects.find((p) => p.project_id === projectId);
  store.setRenamingProjectId(null);
  const trimmed = String(nextName || '').trim();
  if (!current || !trimmed || trimmed === current.name) return;
  try {
    const updated = await api.updateProject(projectId, { name: trimmed });
    store.upsertProjectRecord(updated);
  } catch (err) {
    store.showErrorToast(
      t('biz.renameProjectFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
  }
}

async function handleDeleteProject(projectId) {
  if (!isRealProjectId(projectId)) return;
  try {
    await api.deleteProject(projectId);
    store.removeProjectRecord(projectId);
  } catch (err) {
    store.showErrorToast(
      t('biz.deleteProjectFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
  }
}

// ---------------------------------------------------------------------------
// Messaging, Strict Dual-State Stop, Model Switch & Temp File Upload
// ---------------------------------------------------------------------------

async function handleSendMessage(agentId, { prompt }) {
  const cleaned = String(prompt || '').trim();
  if (!cleaned) {
    store.setComposerError({
      code: 'EMPTY_PROMPT',
      message: t('biz.emptyPrompt', {}, currentLocale()),
    });
    return;
  }
  store.setComposerError(null);
  store.setComposerSending(true);
  try {
    // Hard rule (Decision #9): api.sendMessage strictly sends interrupt: false, wait: false.
    const res = await api.sendMessage(agentId, { prompt: cleaned });
    store.clearDraft(agentId);
    store.recordDispatchedTurn(agentId, res);
  } catch (err) {
    store.setComposerError(err);
    store.showErrorToast(t('biz.sendFailed', { error: formatErrorBrief(err) }, currentLocale()));
  } finally {
    store.setComposerSending(false);
  }
}

async function handleCancelAgent(agentId) {
  try {
    await api.cancelAgent(agentId, t('biz.cancelReason', {}, currentLocale()));
  } catch (err) {
    store.setComposerError(err);
    store.showErrorToast(t('biz.stopFailed', { error: formatErrorBrief(err) }, currentLocale()));
  }
}

async function handleRetryTurn(agentId, turnId) {
  store.setComposerError(null);
  store.setComposerSending(true);
  try {
    // Hard rule (Decision #9): api.retryTurn strictly sends interrupt: false, wait: false.
    const res = await api.retryTurn(agentId, turnId);
    store.recordDispatchedTurn(agentId, res);
  } catch (err) {
    store.setComposerError(err);
    store.showErrorToast(t('biz.retryFailed', { error: formatErrorBrief(err) }, currentLocale()));
  } finally {
    store.setComposerSending(false);
  }
}

async function handleSwitchAgentModel(agentId, modelId) {
  const cleaned = String(modelId || '').trim();
  if (!agentId || !cleaned) return;
  const st = store.getState();
  const agent =
    st.selectedAgentDetail?.agent_id === agentId
      ? st.selectedAgentDetail
      : st.agents.find((a) => a.agent_id === agentId);
  if (agent && agent.model === cleaned) {
    store.closePopover();
    return;
  }

  store.setSwitchingModel(agentId, true);
  try {
    const detail = await api.updateAgent(agentId, { model: cleaned });
    store.recordRecentModelUsed(detail.model || cleaned);
    store.mergeAgentSummary(detail);
    store.setComposerError(null);
    store.closePopover();
  } catch (err) {
    store.setComposerError(err);
    store.showErrorToast(
      t('biz.switchModelFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
  } finally {
    store.setSwitchingModel(agentId, false);
  }
}

async function handleUploadFiles(agentId, rawFiles, selection) {
  const targetAgentId = agentId;
  const files = Array.from(rawFiles || []).filter(Boolean);
  if (!targetAgentId || files.length === 0) return;

  const insertSelection = {
    selectionStart: selection?.selectionStart,
    selectionEnd: selection?.selectionEnd,
  };

  store.beginUpload(targetAgentId, files.length);
  const uploadedPaths = [];
  try {
    for (const file of files) {
      try {
        const res = await api.uploadAttachment(targetAgentId, file);
        if (res && res.path) {
          uploadedPaths.push(res.path);
        }
      } catch (err) {
        const locale = currentLocale();
        store.showErrorToast(
          t(
            'biz.uploadFailed',
            {
              name: file?.name || t('common.fileFallback', {}, locale),
              error: formatErrorBrief(err),
            },
            locale,
          ),
        );
      }
    }
  } finally {
    // Safe against mid-upload agent switch: splices strictly into targetAgentId's draft!
    store.completeUpload(targetAgentId, files.length, uploadedPaths, insertSelection);
  }
}

// ---------------------------------------------------------------------------
// Session Actions (Zero Success Toast)
// ---------------------------------------------------------------------------

async function handleNewSession(agentId, { title } = {}) {
  if (!agentId) return;
  try {
    const cleanedTitle = String(title || '').trim();
    await api.createSession(agentId, cleanedTitle ? { title: cleanedTitle } : {});
    store.closePopover();
    store.setComposerError(null);
    if (store.getState().drawer?.type === 'history') {
      store.setDrawer(null);
    }
    await loadAgentDetail(agentId, { silentLoading: true });
  } catch (err) {
    store.setComposerError(err);
    store.showErrorToast(
      t('biz.newSessionFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
  }
}

async function handleCompactSession(agentId, { focus } = {}) {
  if (!agentId) return;
  store.setComposerError(null);
  store.closePopover();
  try {
    const res = await api.compactSession(agentId, { focus, wait: false });
    store.markCompactStartedFromRest(agentId, res, focus);
  } catch (err) {
    store.setComposerError(err);
    store.showErrorToast(
      t('biz.compactFailedToast', { error: formatErrorBrief(err) }, currentLocale()),
    );
  }
}

function handleExecuteSlashCommand(agentId, rawInput) {
  const wsState = store.getWorkspaceState();
  const agent = wsState.selectedAgent;
  const availableModels = resolveAvailableModels(agent, wsState);
  const res = dispatchSlashCommand({
    rawInput,
    agent,
    availableModels,
    locale: currentLocale(),
    handlers: {
      onNewSession: (aid, opts) => handleNewSession(aid, opts),
      onCompactSession: (aid, opts) => handleCompactSession(aid, opts),
      onSwitchAgentModel: (aid, modelId) => handleSwitchAgentModel(aid, modelId),
      onOpenModelPopover: ({ initialQuery }) => {
        store.openModelPopover({ initialQuery });
        ensureModelsLoaded();
      },
      onOpenHistory: (aid) => openHistoryDrawer(aid),
      onOpenQuota: () => openQuotaDrawer(),
      onOpenHelpPopover: () => store.openHelpPopover(),
      onError: (err) => store.setComposerError(err),
    },
  });
  if (!res.handled) return;
  if (res.ok) {
    store.setComposerError(null);
    if (res.clearDraft && agentId) {
      store.clearDraft(agentId, { focus: false });
    }
    if (res.closePopover) {
      store.closePopover();
    }
  } else {
    store.closePopover();
  }
}

function handleInsertSlashCommand(agentId, cmdName) {
  if (!agentId || !cmdName) return;
  const spec = SLASH_COMMANDS.find((c) => c.name === cmdName);
  const nextDraft = spec?.argKey ? `${cmdName} ` : cmdName;
  store.setDraftAndFocus(agentId, nextDraft, { closePopover: true });
}

async function handleSwitchSession(agentId, sessionId) {
  if (!agentId || !sessionId) return;
  loadOlderReqSeq += 1;
  resetTraceFetchState();
  try {
    const detail = await api.activateSession(agentId, sessionId, {
      turn_limit: 10,
      trace_mode: 'summary',
    });
    store.setAgentDetail(detail);
    store.setDrawer(null);
  } catch (err) {
    store.patchDrawer({ error: { code: err.code, message: err.message } });
    store.showErrorToast(
      t('biz.switchHistoryFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
  }
}

async function handleConfirmDeleteSession(agentId, sessionId) {
  if (!agentId || !sessionId) return;
  try {
    await api.deleteSession(agentId, sessionId);
    store.applyEvent({
      type: 'session.deleted',
      agent_id: agentId,
      payload: { agent_id: agentId, session_id: sessionId },
    });
    store.patchDrawer({ confirmDeleteSessionId: null, error: null });
  } catch (err) {
    store.patchDrawer({ error: { code: err.code, message: err.message } });
    store.showErrorToast(
      t('biz.deleteHistoryFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
  }
}

// ---------------------------------------------------------------------------
// Agent & Preset CRUD Actions (Zero Success Toast)
// ---------------------------------------------------------------------------

async function handleCloseAgent(agentId) {
  try {
    const summary = await api.closeAgent(agentId);
    store.applyEvent({
      type: 'agent.updated',
      agent_id: summary.agent_id,
      payload: { agent: summary },
    });
    void loadAgentMcps(agentId, { silent: true });
    void loadMcpsRuntime({ silent: true });
  } catch (err) {
    store.patchDrawer({ error: { code: err.code, message: err.message } });
    store.showErrorToast(
      t('biz.closeAgentFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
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
    void loadAgentMcps(agentId, { silent: true });
    void loadMcpsRuntime({ silent: true });
  } catch (err) {
    store.patchDrawer({ error: { code: err.code, message: err.message } });
    store.setComposerError(err);
    store.showErrorToast(
      t('biz.reopenAgentFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
  }
}

async function handleCloneAgent(agentId) {
  try {
    const detail = await api.cloneAgent(agentId, { created_by: 'human' });
    if (detail.project_id) {
      store.expandProject(detail.project_id);
    }
    store.setSelectedAgent(detail.agent_id);
    store.setAgentDetail(detail);
    store.setDrawer(null);
    void loadAgentMcps(detail.agent_id);
    void loadMcpsRuntime({ silent: true });
  } catch (err) {
    store.patchDrawer({ error: { code: err.code, message: err.message } });
    store.showErrorToast(
      t('biz.cloneAgentFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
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
  } catch (err) {
    store.patchDrawer({ error: { code: err.code, message: err.message } });
    store.showErrorToast(
      t('biz.deleteAgentFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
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
  } catch (err) {
    store.patchDrawer({ error: { code: err.code, message: err.message } });
    store.showErrorToast(
      t('biz.deletePresetFailed', { error: formatErrorBrief(err) }, currentLocale()),
    );
  }
}

async function handleSubmitAgentCreate(payload) {
  const drawer = store.getState().drawer;
  const reqBody = { ...payload };
  if (isRealProjectId(drawer?.projectId)) {
    reqBody.project_id = drawer.projectId;
  }

  store.patchDrawer({ submitting: true, error: null, validationError: null });
  try {
    const detail = await api.createAgent(reqBody);
    if (detail.project_id) {
      const hasProj = store.getState().projects.some((p) => p.project_id === detail.project_id);
      if (!hasProj) {
        try {
          const projectList = await api.listProjects();
          for (const proj of projectList.items || []) {
            store.upsertProjectRecord(proj);
          }
        } catch (_err) {
          // SSE project.created will reconcile if list refresh fails.
        }
      }
      store.expandProject(detail.project_id);
    }
    store.setSelectedAgent(detail.agent_id);
    store.setAgentDetail(detail);
    store.setDrawer(null);
    void loadAgentMcps(detail.agent_id);
    void loadMcpsRuntime({ silent: true });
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
    if (payload?.model && detail?.model) {
      store.recordRecentModelUsed(detail.model);
    }
    store.mergeAgentSummary(detail);
    store.setDrawer(null);
    void loadAgentMcps(agentId, { silent: true });
    void loadMcpsRuntime({ silent: true });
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
  } catch (err) {
    store.patchDrawer({
      submitting: false,
      error: { code: err.code, message: err.message },
    });
  }
}

// ---------------------------------------------------------------------------
// Pure-UI Callback Wiring
// ---------------------------------------------------------------------------

const railCallbacks = {
  onToggleLocale() {
    store.toggleLocale();
  },
  onSystemPromptModeChange(mode) {
    handleSystemPromptModeChange(mode);
  },
  onOpenPresets() {
    openPresetsDrawer();
  },
  onOpenFsBrowser() {
    openFsBrowserDrawer();
  },
  onDropProjectPath(cwd) {
    handleDropProjectPath(cwd);
  },
  onToggleProjectCollapse(projectId) {
    store.toggleProjectCollapse(projectId);
  },
  onOpenCreateInProject(projectId, cwd, projectName) {
    store.expandProject(projectId);
    openCreateAgentDrawer({
      projectId,
      cwd,
      projectName,
      lockCwd: true,
    });
  },
  onStartRenameProject(projectId) {
    store.setRenamingProjectId(projectId);
  },
  onCommitRenameProject(projectId, name) {
    handleCommitRenameProject(projectId, name);
  },
  onCancelRenameProject() {
    store.setRenamingProjectId(null);
  },
  onDeleteProject(projectId) {
    handleDeleteProject(projectId);
  },
  onSelectAgent(agentId) {
    store.setSelectedAgent(agentId);
    loadAgentDetail(agentId);
  },
  onFilterOrigin(origin) {
    store.setFilter({ origin });
  },
  onSearchChange(search) {
    store.setFilter({ search });
  },
  onResetFilters() {
    store.resetFilters();
  },
  onOpenQuota() {
    openQuotaDrawer();
  },
  onReconnect() {
    handleReconnect();
  },
};

const workspaceCallbacks = {
  onToggleMobileRail() {
    store.setMobileRailOpen(!store.getState().mobileRailOpen);
  },
  onOpenFsBrowser() {
    openFsBrowserDrawer();
  },
  onOpenCreate() {
    openCreateAgentDrawer();
  },
  onRevealProject(projectId) {
    store.expandProject(projectId);
  },
  onOpenInspector(agentId, opts) {
    openInspectorDrawer(agentId, opts);
  },
  onOpenHistory(agentId) {
    openHistoryDrawer(agentId);
  },
  onNewSession(agentId, opts) {
    handleNewSession(agentId, opts);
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
  onLoadOlderTurns(agentId) {
    handleLoadOlderTurns(agentId);
  },
  onToggleThinking(turnId, thinkingId) {
    const res = store.toggleThinking(turnId, thinkingId);
    const activeId = store.getState().selectedAgentId;
    if (res?.needsFetch && activeId) {
      handleFetchTurnTrace(activeId, turnId);
    }
  },
  onToggleToolCall(turnId, toolCallId) {
    const res = store.toggleToolCall(turnId, toolCallId);
    const activeId = store.getState().selectedAgentId;
    if (res?.needsFetch && activeId) {
      handleFetchTurnTrace(activeId, turnId);
    }
  },
  onRetryTraceDetail(agentId, turnId) {
    handleFetchTurnTrace(agentId, turnId);
  },
  onToggleCompactCard(compactId) {
    store.toggleCompactCard(compactId);
  },
  onRetryTurn(agentId, turnId) {
    handleRetryTurn(agentId, turnId);
  },
  onDraftChange(value) {
    const activeId = store.getState().selectedAgentId;
    if (activeId) store.setDraft(activeId, value);
  },
  onSendMessage(agentId, opts) {
    handleSendMessage(agentId, opts);
  },
  onToggleModelPopover() {
    const opened = store.toggleModelPopover();
    if (opened) ensureModelsLoaded();
  },
  onToggleSlashMenu() {
    store.toggleSlashMenu();
  },
  onClosePopover() {
    store.closePopover();
  },
  onModelSearchChange(query) {
    store.setModelQuery(query, { syncInput: query === '' });
  },
  onRefreshModels({ force = true } = {}) {
    loadModels({ refresh: Boolean(force) });
  },
  onSlashNav(delta) {
    store.moveSlashSelection(delta);
  },
  onExecuteSlashCommand(agentId, rawInput) {
    handleExecuteSlashCommand(agentId, rawInput);
  },
  onInsertSlashCommand(agentId, cmdName) {
    handleInsertSlashCommand(agentId, cmdName);
  },
  onSwitchAgentModel(agentId, modelId) {
    handleSwitchAgentModel(agentId, modelId);
  },
  onUploadFiles(agentId, files, selection) {
    handleUploadFiles(agentId, files, selection);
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
    openCreateAgentDrawer({ presetId });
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
        system_prompt: preset.system_prompt || '',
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

  // History sub-drawer callbacks
  onNewSession(agentId) {
    handleNewSession(agentId);
  },
  onRefreshHistory(agentId) {
    const query = store.getState().history?.query || '';
    loadSessions(agentId, query);
  },
  onSwitchSession(agentId, sessionId) {
    handleSwitchSession(agentId, sessionId);
  },
  onHistorySearchChange(query) {
    const agentId = store.getState().drawer?.agentId || store.getState().selectedAgentId;
    store.setHistory({ query });
    if (historySearchTimer !== null) clearTimeout(historySearchTimer);
    historySearchTimer = setTimeout(() => {
      historySearchTimer = null;
      if (agentId && store.getState().drawer?.type === 'history') {
        loadSessions(agentId, query);
      }
    }, 180);
  },
  onRequestDeleteSession(sessionId) {
    store.patchDrawer({ confirmDeleteSessionId: sessionId });
  },
  onCancelDeleteSession() {
    store.patchDrawer({ confirmDeleteSessionId: null });
  },
  onConfirmDeleteSession(agentId, sessionId) {
    handleConfirmDeleteSession(agentId, sessionId);
  },

  // Runtime, Quota & Models sub-drawer callbacks
  onRefreshRuntime({ force = true } = {}) {
    loadRuntime({ silent: !force && Boolean(store.getState().runtime.data) });
  },
  onUpdateRuntime() {
    handleUpdateRuntime();
  },
  onRecycleOutdatedIdle() {
    handleRecycleOutdatedIdle();
  },
  onInterruptResumeOutdatedRunning() {
    handleInterruptResumeOutdatedRunning();
  },
  onRecycleRuntimeAgent(agentId) {
    handleRecycleRuntimeAgent(agentId);
  },
  onInterruptResumeRuntimeAgent(agentId) {
    handleInterruptResumeRuntimeAgent(agentId);
  },
  onDismissRuntimeNotice() {
    store.setRuntime({ actionNotice: '' }, { reason: 'runtime-ui' });
  },
  onDismissRuntimeError() {
    store.setRuntime({ actionError: null }, { reason: 'runtime-ui' });
  },

  // Per-Agent MCP lifecycle & OP snippet callbacks (Inspector)
  onRefreshAgentMcps(agentId) {
    loadAgentMcps(agentId, { silent: false });
  },
  onStartAgentMcp(agentId, name, { interrupt = false } = {}) {
    runSingleAgentMcpAction(agentId, { kind: 'start', name, interrupt });
  },
  onStopAgentMcp(agentId, name, { interrupt = false } = {}) {
    runSingleAgentMcpAction(agentId, { kind: 'stop', name, interrupt });
  },
  onReconnectAgentMcp(agentId, nameOrNull, { interrupt = false } = {}) {
    runSingleAgentMcpAction(agentId, {
      kind: 'reconnect',
      name: nameOrNull ?? null,
      interrupt,
    });
  },
  onDismissAgentMcpNotice(agentId) {
    store.setAgentMcps(agentId, { actionNotice: '' });
  },
  onDismissAgentMcpError(agentId) {
    store.setAgentMcps(agentId, { actionError: null });
  },
  onSelectOpSnippetTab(tab) {
    store.patchDrawer({ opSnippetTab: tab === 'reconnect' ? 'reconnect' : 'send' });
  },

  // Batch Reconnect by MCP Name callbacks (Runtime & Quota drawer)
  onRefreshMcpsRuntime({ force = true } = {}) {
    loadMcpsRuntime({ silent: !force && Boolean(store.getState().mcpsRuntime.data) });
  },
  onBatchReconnectMcp(mcpName, { interrupt = false, onlyRunning = false } = {}) {
    handleBatchReconnectMcp(mcpName, { interrupt, onlyRunning });
  },
  onDismissMcpsRuntimeNotice() {
    store.setMcpsRuntime({ actionNotice: '' });
  },
  onDismissMcpsRuntimeError() {
    store.setMcpsRuntime({ actionError: null });
  },
  onRefreshQuota({ force = true } = {}) {
    loadUsage({ refresh: Boolean(force) });
  },
  onRefreshModels({ force = true } = {}) {
    loadModels({ refresh: Boolean(force) });
  },
  onQuotaModelSearchChange(modelQuery) {
    store.patchDrawer({ modelQuery });
  },
  onSwitchAgentModel(agentId, modelId) {
    handleSwitchAgentModel(agentId, modelId);
  },

  // Local Directory Browser sub-drawer callbacks
  onBrowseFs(path) {
    loadFsList(path);
  },
  onFsPathInputChange(pathInput) {
    fsPathInputDirty = true;
    store.setFsBrowser({ pathInput }, { rerender: false });
  },
  onFsProjectNameChange(projectName) {
    store.setFsBrowser({ projectName }, { rerender: false });
  },
  onConfirmAddProject(payload) {
    handleConfirmAddProject(payload);
  },
};

function renderErrorToast(errorToast) {
  if (!errorToastEl || !errorToast || errorToast.id === lastErrorToastId) return;
  lastErrorToastId = errorToast.id;
  errorToastEl.innerHTML = `${ICONS.alert}<span>${esc(errorToast.message)}</span>`;
  errorToastEl.classList.add('show');
  if (errorToastTimer !== null) clearTimeout(errorToastTimer);
  errorToastTimer = setTimeout(() => {
    errorToastEl.classList.remove('show');
    errorToastTimer = null;
  }, 3800);
}

function render(reason, meta = {}) {
  const st = store.getState();
  if (reason === 'error-toast') {
    renderErrorToast(st.errorToast);
    return;
  }

  if (reason === 'locale') {
    syncDocumentLocale(st.locale);
    renderRail(railEl, store.getRailState(), railCallbacks);
    renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, {
      reason: 'locale',
    });
    renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    return;
  }

  if (railBackdropEl) {
    railBackdropEl.classList.toggle('open', Boolean(st.mobileRailOpen));
  }

  if (
    reason === 'mobile-rail' ||
    reason === 'filter' ||
    reason === 'project-tree' ||
    reason === 'settings' ||
    reason === 'sse:settings.updated'
  ) {
    renderRail(railEl, store.getRailState(), railCallbacks);
    return;
  }

  if (reason === 'usage') {
    renderRail(railEl, store.getRailState(), railCallbacks);
    if (st.drawer?.type === 'quota') {
      renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    }
    return;
  }

  if (reason === 'runtime' || reason === 'runtime-ui' || reason === 'sse:runtime.updated') {
    renderRail(railEl, store.getRailState(), railCallbacks);
    if (st.drawer?.type === 'quota') {
      renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    }
    return;
  }

  if (reason === 'mcps-runtime' || reason === 'sse:mcp.runtime_updated') {
    renderRail(railEl, store.getRailState(), railCallbacks);
    if (st.drawer?.type === 'quota') {
      renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    }
    return;
  }

  if (reason === 'agent-mcps' || reason === 'sse:mcp.updated') {
    if (!meta?.agentId || meta.agentId === st.selectedAgentId) {
      renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, { reason });
    }
    if (
      st.drawer?.type === 'inspector' &&
      (!meta?.agentId || !st.drawer.agentId || meta.agentId === st.drawer.agentId)
    ) {
      renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    }
    return;
  }

  if (reason === 'mcp-pending') {
    renderRail(railEl, store.getRailState(), railCallbacks);
    if (!meta?.agentId || meta.agentId === st.selectedAgentId) {
      renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, {
        reason: 'mcp-pending',
      });
    }
    if (st.drawer?.type === 'inspector' || st.drawer?.type === 'quota') {
      renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    }
    return;
  }

  if (reason === 'models') {
    renderRail(railEl, store.getRailState(), railCallbacks);
    if (st.popover?.type === 'model') {
      renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, {
        reason: 'popover',
      });
    }
    if (st.drawer?.type === 'quota') {
      renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    }
    return;
  }

  if (
    reason === 'drawer' ||
    reason === 'drawer-form' ||
    reason === 'mcp-catalog' ||
    reason === 'history' ||
    reason === 'fs-browser'
  ) {
    renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    return;
  }

  if (
    reason === 'upload-state' ||
    reason === 'composer-sending' ||
    reason === 'composer-error' ||
    reason === 'clear-draft' ||
    reason === 'draft-change' ||
    reason === 'popover' ||
    reason === 'model-search' ||
    reason === 'slash-nav' ||
    reason === 'copied-wait'
  ) {
    renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, { reason });
    return;
  }

  if (
    reason === 'toggle-trace' ||
    reason === 'trace-fetch' ||
    reason === 'patch-trace' ||
    reason === 'prepend-older' ||
    reason === 'load-older-state' ||
    reason === 'toggle-compact'
  ) {
    renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, {
      reason,
      targetTurnId: meta.targetTurnId ?? null,
      targetCompactId: meta.targetCompactId ?? null,
    });
    return;
  }

  if (reason === 'switching-model') {
    renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, {
      reason: 'switching-model',
    });
    if (st.drawer?.type === 'quota' || st.drawer?.type === 'inspector') {
      renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    }
    return;
  }

  if (reason === 'agent-summary' || reason === 'sse:agent.updated') {
    renderRail(railEl, store.getRailState(), railCallbacks);
    renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, {
      reason: 'agent-summary',
    });
    if (st.drawer) {
      renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    }
    return;
  }

  if (reason === 'tick') {
    renderRail(railEl, store.getRailState(), railCallbacks);
    renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, { reason: 'tick' });
    return;
  }

  if (
    reason === 'sse:turn.thought_delta' ||
    reason === 'sse:turn.message_delta' ||
    reason === 'sse:turn.tool_call' ||
    reason === 'sse:turn.tool_call_update' ||
    reason === 'sse:turn.usage'
  ) {
    renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, {
      reason: 'patch-turn',
      targetTurnId: meta.targetTurnId ?? null,
    });
    return;
  }

  if (
    reason === 'dispatched-turn' ||
    reason === 'sse:turn.started' ||
    reason === 'sse:turn.completed' ||
    reason === 'sse:turn.cancelled' ||
    reason === 'sse:turn.error'
  ) {
    renderRail(railEl, store.getRailState(), railCallbacks);
    renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, {
      reason: 'patch-turn',
      targetTurnId: meta.targetTurnId ?? null,
    });
    if (st.drawer) {
      renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    }
    return;
  }

  if (reason === 'compact-state' || reason === 'patch-compact') {
    renderRail(railEl, store.getRailState(), railCallbacks);
    renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, {
      reason,
      targetCompactId: meta.targetCompactId ?? null,
    });
    if (st.drawer) {
      renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
    }
    return;
  }

  renderRail(railEl, store.getRailState(), railCallbacks);
  renderWorkspace(workspaceEl, store.getWorkspaceState(), workspaceCallbacks, { reason: 'full' });
  renderDrawer(drawerBackdropEl, store.getDrawerState(), drawerCallbacks);
  renderErrorToast(st.errorToast);
}

store.subscribe((_state, reason, meta) => {
  render(reason, meta);
});

if (railBackdropEl) {
  railBackdropEl.addEventListener('click', () => {
    store.setMobileRailOpen(false);
  });
}

// Prevent missed file/folder drops anywhere on the page from navigating away from the SPA.
window.addEventListener('dragover', (event) => {
  event.preventDefault();
});
window.addEventListener('drop', (event) => {
  event.preventDefault();
});

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape') {
    if (store.getState().drawer) {
      store.setDrawer(null);
      return;
    }
    if (store.getState().popover?.type) {
      store.closePopover();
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
  if (historySearchTimer !== null) clearTimeout(historySearchTimer);
  if (errorToastTimer !== null) clearTimeout(errorToastTimer);
  if (copiedWaitTimer !== null) clearTimeout(copiedWaitTimer);
  sseClient.close();
});

// Initial document locale + render (shows dimension-preserving skeletons) + bootstrap
syncDocumentLocale(store.getState().locale);
render('init');
bootstrap();
