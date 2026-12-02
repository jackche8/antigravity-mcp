/**
 * Centralized frontend state store for Antigravity Agent Hub (v2).
 * Holds authoritative snapshots from REST + incremental live mutations from SSE.
 * Never recomputes backend business rules. Error-only toast channel (zero success toasts).
 */

import { filterSlashCommands, isSlashAutocompleteActive } from '../ui/composer_popovers.js';
import { normalizeLocale, t } from '../ui/i18n.js';
import { DEFAULT_THINKING_EXPANDED } from '../ui/stream_renderer.js';
import { loadRecentModels, recordRecentModel } from './slash_commands.js';

const COLLAPSED_PROJECTS_STORAGE_KEY = 'agy_hub_collapsed_projects_v2';
export const LOCALE_STORAGE_KEY = 'agy_hub_locale_v1';

function loadLocale() {
  try {
    if (typeof window === 'undefined' || !window.localStorage) {
      return normalizeLocale(null);
    }
    return normalizeLocale(window.localStorage.getItem(LOCALE_STORAGE_KEY));
  } catch (_err) {
    return normalizeLocale(null);
  }
}

function saveLocale(locale) {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return;
    window.localStorage.setItem(LOCALE_STORAGE_KEY, normalizeLocale(locale));
  } catch (_err) {
    // Ignore storage quota or private-mode restrictions.
  }
}

function loadCollapsedProjects() {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return new Set();
    const raw = window.localStorage.getItem(COLLAPSED_PROJECTS_STORAGE_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set();
    return new Set(parsed.map((id) => String(id)).filter(Boolean));
  } catch (_err) {
    return new Set();
  }
}

function saveCollapsedProjects(collapsedSet) {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return;
    window.localStorage.setItem(
      COLLAPSED_PROJECTS_STORAGE_KEY,
      JSON.stringify(Array.from(collapsedSet)),
    );
  } catch (_err) {
    // Ignore storage quota or private-mode restrictions.
  }
}

function sortAgentsByActivity(agents) {
  return [...agents].sort((a, b) => {
    const ta = String(a.last_activity_at || a.created_at || '');
    const tb = String(b.last_activity_at || b.created_at || '');
    if (ta === tb) return String(a.agent_id || '').localeCompare(String(b.agent_id || ''));
    return tb.localeCompare(ta);
  });
}

function upsertProject(projects, project) {
  if (!project || !project.project_id) return projects;
  const idx = projects.findIndex((p) => p.project_id === project.project_id);
  if (idx >= 0) {
    return projects.map((p, i) => (i === idx ? { ...p, ...project } : p));
  }
  return [project, ...projects];
}

function upsertAgentSummary(agents, summary) {
  if (!summary || !summary.agent_id) return agents;
  const idx = agents.findIndex((a) => a.agent_id === summary.agent_id);
  const next =
    idx >= 0
      ? agents.map((a, i) => (i === idx ? { ...a, ...summary } : a))
      : [summary, ...agents];
  return sortAgentsByActivity(next);
}

function upsertPreset(presets, preset) {
  if (!preset || !preset.preset_id) return presets;
  const idx = presets.findIndex((p) => p.preset_id === preset.preset_id);
  if (idx >= 0) {
    return presets.map((p, i) => (i === idx ? { ...preset } : p));
  }
  return [preset, ...presets];
}

function upsertSessionSummary(sessions, session, { activate = false } = {}) {
  if (!session || !session.session_id) return sessions;
  let found = false;
  const next = sessions.map((item) => {
    if (item.session_id === session.session_id) {
      found = true;
      return { ...item, ...session, ...(activate ? { is_active: true } : {}) };
    }
    return activate ? { ...item, is_active: false } : item;
  });
  if (!found) {
    next.unshift({ ...session, ...(activate ? { is_active: true } : {}) });
  }
  return next;
}

function upsertTurn(turns, turn) {
  if (!turn || !turn.turn_id) return turns;
  const idx = turns.findIndex((t) => t.turn_id === turn.turn_id);
  if (idx >= 0) {
    return turns.map((t, i) => (i === idx ? { ...turn } : t));
  }
  return [...turns, { ...turn }];
}

function upsertCompact(compacts, checkpoint) {
  if (!checkpoint || !checkpoint.compact_id) return compacts;
  const idx = compacts.findIndex((c) => c.compact_id === checkpoint.compact_id);
  if (idx >= 0) {
    return compacts.map((c, i) => (i === idx ? { ...checkpoint } : c));
  }
  return [...compacts, { ...checkpoint }];
}

function mergeCompactsChronological(existing, incoming) {
  const byId = new Map();
  for (const cp of incoming || []) {
    if (cp && cp.compact_id) byId.set(cp.compact_id, { ...cp });
  }
  for (const cp of existing || []) {
    if (cp && cp.compact_id) byId.set(cp.compact_id, { ...cp });
  }
  return Array.from(byId.values()).sort((a, b) =>
    String(a.created_at || '').localeCompare(String(b.created_at || '')),
  );
}

function reconcileCompactingState(state, agentRecord) {
  if (!agentRecord || !agentRecord.agent_id) return;
  const aid = agentRecord.agent_id;
  if (agentRecord.status === 'running' && !agentRecord.active_turn_id) {
    if (!state.compactingByAgent[aid]) {
      const usage = agentRecord.token_usage || {};
      const tokensBefore =
        (Number(usage.input) || 0) + (Number(usage.output) || 0) + (Number(usage.thinking) || 0);
      state.compactingByAgent[aid] = {
        compact_id: '',
        session_id: agentRecord.active_session_id || '',
        focus: '',
        covered_turns: 0,
        tokens_before: tokensBefore,
        active_step: agentRecord.active_step || '',
      };
    }
    return;
  }
  if (state.compactingByAgent[aid]) {
    delete state.compactingByAgent[aid];
  }
}

function syncAgentMcpsStatus(state, agentId, status) {
  if (!agentId || !status) return;
  const entry = state.agentMcpsByAgent?.[agentId];
  if (entry?.data && entry.data.agent_status !== status) {
    state.agentMcpsByAgent = {
      ...state.agentMcpsByAgent,
      [agentId]: {
        ...entry,
        data: { ...entry.data, agent_status: status },
      },
    };
  }
}

function updateAgentFields(state, agentId, patch) {
  let changed = false;
  const nextAgents = state.agents.map((agent) => {
    if (agent.agent_id !== agentId) return agent;
    changed = true;
    return { ...agent, ...patch };
  });
  if (changed) {
    state.agents = patch.last_activity_at ? sortAgentsByActivity(nextAgents) : nextAgents;
  }
  if (state.selectedAgentDetail && state.selectedAgentDetail.agent_id === agentId) {
    state.selectedAgentDetail = { ...state.selectedAgentDetail, ...patch };
    changed = true;
  }
  if (patch.status) {
    syncAgentMcpsStatus(state, agentId, patch.status);
  }
  return changed;
}

function turnSessionMatchesDetail(detail, turnSessionId) {
  if (!detail) return false;
  if (!turnSessionId || !detail.active_session_id) return true;
  return String(turnSessionId) === String(detail.active_session_id);
}

function splicePathsIntoDraft(currentDraft, paths, { selectionStart, selectionEnd } = {}) {
  const base = String(currentDraft || '');
  const len = base.length;
  const start =
    typeof selectionStart === 'number' && Number.isFinite(selectionStart)
      ? Math.max(0, Math.min(len, Math.trunc(selectionStart)))
      : len;
  const end =
    typeof selectionEnd === 'number' && Number.isFinite(selectionEnd)
      ? Math.max(start, Math.min(len, Math.trunc(selectionEnd)))
      : start;

  const before = base.slice(0, start);
  const after = base.slice(end);
  const joined = paths.join(' ');
  const leadSep = before.length > 0 && !/\s$/.test(before) ? ' ' : '';
  const trailSep = after.length > 0 && !/^\s/.test(after) ? ' ' : '';
  const nextDraft = `${before}${leadSep}${joined}${trailSep}${after}`;
  const caretPos = before.length + leadSep.length + joined.length;
  return { nextDraft, caretPos };
}

export function createStore() {
  const listeners = new Set();

  const state = {
    locale: loadLocale(),
    meta: null,
    systemPromptMode: null,
    settingsEditable: false,
    settingsSaving: false,
    projects: [],
    agents: [],
    selectedAgentId: null,
    selectedAgentDetail: null,
    presets: [],
    mcpCatalog: {
      loading: false,
      cwd: null,
      items: [],
      warnings: [],
      error: null,
    },
    collapsedProjectIds: loadCollapsedProjects(),
    renamingProjectId: null,
    filters: {
      origin: 'all',
      search: '',
    },
    usage: {
      loading: false,
      error: null,
      data: null,
    },
    modelsCatalog: {
      loading: false,
      error: null,
      data: null,
    },
    runtime: {
      loading: false,
      data: null,
      updating: false,
      error: null,
      pendingBatch: null,
      pendingAgents: {},
      actionNotice: '',
      actionError: null,
    },
    agentMcpsByAgent: {},
    mcpsRuntime: {
      loading: false,
      data: null,
      error: null,
      actionNotice: '',
      actionError: null,
    },
    mcpPending: {
      singleByAgent: {},
      batchByKey: {},
    },
    recentModels: loadRecentModels(),
    popover: {
      type: null,
      modelQuery: '',
      modelQuerySyncSeq: 0,
      slashSelectedIdx: 0,
    },
    pagination: {
      loading: false,
      error: null,
    },
    traceFetchByTurn: {},
    compactingByAgent: {},
    history: {
      agentId: null,
      loading: false,
      error: null,
      query: '',
      sessions: [],
    },
    fsBrowser: {
      loading: false,
      error: null,
      current_path: '',
      parent_path: null,
      entries: [],
      pathInput: '',
      projectName: '',
      submitting: false,
      submitError: null,
    },
    drawer: null,
    draftsByAgent: {},
    draftSyncByAgent: {},
    uploadingCountByAgent: {},
    switchingModelByAgent: {},
    composerSending: false,
    composerError: null,
    latestWaitByAgent: {},
    copiedWaitCommand: null,
    loading: true,
    detailLoading: false,
    hubStatus: 'connecting',
    error: null,
    mobileRailOpen: false,
    expandedTraceIds: new Set(),
    collapsedTraceIds: new Set(),
    expandedCompactIds: new Set(),
    errorToast: null,
  };

  let errorToastSeq = 0;
  let draftSyncCounter = 0;
  let modelQuerySyncCounter = 0;
  const settledTurnIds = new Set();
  const settledCompactIds = new Set();
  const MAX_SETTLED_TURN_IDS = 200;
  const MAX_SETTLED_COMPACT_IDS = 100;

  function rememberSettledId(set, id, maxSize) {
    if (!id) return;
    set.delete(id);
    set.add(id);
    while (set.size > maxSize) {
      const oldest = set.values().next().value;
      if (oldest === undefined) break;
      set.delete(oldest);
    }
  }

  function emit(reason = 'state', meta = {}) {
    for (const listener of listeners) {
      listener(state, reason, meta);
    }
  }

  function findSelectedSummary() {
    if (!state.selectedAgentId) return null;
    return state.agents.find((a) => a.agent_id === state.selectedAgentId) || null;
  }

  function ensureAgentMcpsEntry(agentId) {
    const existing = state.agentMcpsByAgent[agentId];
    if (existing) return existing;
    return {
      loading: false,
      data: null,
      error: null,
      actionNotice: '',
      actionError: null,
    };
  }

  return Object.freeze({
    getState() {
      return state;
    },

    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },

    setLocale(nextLocale) {
      const normalized = normalizeLocale(nextLocale);
      if (state.locale === normalized) return;
      state.locale = normalized;
      saveLocale(normalized);
      emit('locale');
    },

    toggleLocale() {
      const next = state.locale === 'zh' ? 'en' : 'zh';
      state.locale = next;
      saveLocale(next);
      emit('locale');
    },

    getRailState() {
      return {
        locale: state.locale,
        hubStatus: state.hubStatus,
        meta: state.meta,
        systemPromptMode: state.systemPromptMode,
        settingsEditable: state.settingsEditable && !state.settingsSaving,
        projects: state.projects,
        agents: state.agents,
        selectedAgentId: state.selectedAgentId,
        collapsedProjectIds: state.collapsedProjectIds,
        renamingProjectId: state.renamingProjectId,
        filters: state.filters,
        usage: state.usage,
        modelsCatalog: state.modelsCatalog,
        runtime: state.runtime,
        mcpsRuntime: state.mcpsRuntime,
        mcpPending: state.mcpPending,
        loading: state.loading,
        error: state.error,
        mobileOpen: state.mobileRailOpen,
      };
    },

    getWorkspaceState() {
      const activeDetail =
        state.selectedAgentDetail && state.selectedAgentDetail.agent_id === state.selectedAgentId
          ? state.selectedAgentDetail
          : findSelectedSummary();
      const activeId = activeDetail?.agent_id || state.selectedAgentId || '';
      const uploadCount = activeId ? Number(state.uploadingCountByAgent[activeId]) || 0 : 0;
      const syncMeta = activeId ? state.draftSyncByAgent[activeId] : null;
      return {
        locale: state.locale,
        hubStatus: state.hubStatus,
        meta: state.meta,
        projects: state.projects,
        agents: state.agents,
        selectedAgent: activeDetail,
        agentMcpsByAgent: state.agentMcpsByAgent,
        mcpPending: state.mcpPending,
        modelsCatalog: state.modelsCatalog,
        recentModels: state.recentModels,
        pagination: state.pagination,
        traceFetchByTurn: state.traceFetchByTurn,
        compacting: activeId ? state.compactingByAgent[activeId] || null : null,
        loading: state.loading,
        detailLoading: state.detailLoading,
        error: state.error,
        copiedWaitCommand: state.copiedWaitCommand,
        composer: {
          draft: activeId ? state.draftsByAgent[activeId] || '' : '',
          draftSyncSeq: syncMeta ? syncMeta.seq : 0,
          caretPos: syncMeta ? syncMeta.caretPos : null,
          sending: state.composerSending,
          uploading: uploadCount > 0,
          uploadingCount: uploadCount,
          switchingModel: activeId ? Boolean(state.switchingModelByAgent[activeId]) : false,
          error: state.composerError,
        },
        popover: state.popover,
        expandedTraceIds: state.expandedTraceIds,
        collapsedTraceIds: state.collapsedTraceIds,
        expandedCompactIds: state.expandedCompactIds,
        latestWaitCommand: activeId ? state.latestWaitByAgent[activeId] || null : null,
      };
    },

    getDrawerState() {
      const drawer = state.drawer;
      const targetAgentId = drawer?.agentId || state.selectedAgentId;
      let agent = null;
      if (targetAgentId) {
        if (state.selectedAgentDetail?.agent_id === targetAgentId) {
          agent = state.selectedAgentDetail;
        } else {
          agent = state.agents.find((a) => a.agent_id === targetAgentId) || null;
        }
      }
      return {
        locale: state.locale,
        drawer,
        meta: state.meta,
        projects: state.projects,
        mcpCatalog: state.mcpCatalog,
        usage: state.usage,
        modelsCatalog: state.modelsCatalog,
        runtime: state.runtime,
        agentMcpsByAgent: state.agentMcpsByAgent,
        mcpsRuntime: state.mcpsRuntime,
        mcpPending: state.mcpPending,
        history: state.history,
        fsBrowser: state.fsBrowser,
        agent,
        presets: state.presets,
      };
    },

    setBootstrapLoading(isLoading) {
      state.loading = Boolean(isLoading);
      if (isLoading) state.error = null;
      emit('bootstrap');
    },

    setBootstrapError(error) {
      state.loading = false;
      state.hubStatus = 'error';
      state.error = error ? { code: error.code, message: error.message } : null;
      emit('bootstrap-error');
    },

    applySnapshot({ meta, projectList, agentList, presetList, preserveSelection = true }) {
      if (meta) {
        state.meta = meta;
        if (!state.modelsCatalog.data && Array.isArray(meta.models)) {
          state.modelsCatalog = {
            loading: false,
            error: null,
            data: {
              default_model: meta.default_model,
              models: meta.models,
              models_error: meta.models_error || null,
              cached: true,
            },
          };
        }
      }
      if (projectList) {
        state.projects = Array.isArray(projectList.items) ? [...projectList.items] : [];
      }
      if (agentList) {
        state.agents = sortAgentsByActivity(agentList.items || []);
        for (const ag of state.agents) {
          reconcileCompactingState(state, ag);
          syncAgentMcpsStatus(state, ag.agent_id, ag.status);
        }
      }
      if (presetList) {
        state.presets = [...(presetList.items || [])];
      }
      state.loading = false;
      state.error = null;

      const hasSelected =
        preserveSelection &&
        state.selectedAgentId &&
        state.agents.some((a) => a.agent_id === state.selectedAgentId);
      if (!hasSelected) {
        state.selectedAgentId = state.agents[0]?.agent_id || null;
        if (
          state.selectedAgentDetail &&
          state.selectedAgentDetail.agent_id !== state.selectedAgentId
        ) {
          state.selectedAgentDetail = null;
        }
      }
      emit('snapshot');
    },

    setHubStatus(hubStatus) {
      if (state.hubStatus === hubStatus) return;
      state.hubStatus = hubStatus;
      if (hubStatus === 'connected') {
        state.error = null;
      }
      emit('hub-status');
    },

    setSettingsState(patch) {
      if (Object.prototype.hasOwnProperty.call(patch, 'systemPromptMode')) {
        state.systemPromptMode = patch.systemPromptMode ?? null;
      }
      if (Object.prototype.hasOwnProperty.call(patch, 'settingsEditable')) {
        state.settingsEditable = Boolean(patch.settingsEditable);
      }
      if (Object.prototype.hasOwnProperty.call(patch, 'settingsSaving')) {
        state.settingsSaving = Boolean(patch.settingsSaving);
      }
      emit('settings');
    },

    // Project Tree collapse/rename/CRUD state (NEVER mutates selectedAgentId on toggle!)
    toggleProjectCollapse(projectId) {
      if (!projectId) return;
      const next = new Set(state.collapsedProjectIds);
      if (next.has(projectId)) {
        next.delete(projectId);
      } else {
        next.add(projectId);
      }
      state.collapsedProjectIds = next;
      saveCollapsedProjects(next);
      emit('project-tree');
    },

    expandProject(projectId) {
      if (!projectId) return;
      if (!state.collapsedProjectIds.has(projectId)) return;
      const next = new Set(state.collapsedProjectIds);
      next.delete(projectId);
      state.collapsedProjectIds = next;
      saveCollapsedProjects(next);
      emit('project-tree');
    },

    setRenamingProjectId(projectId) {
      state.renamingProjectId = projectId || null;
      emit('project-tree');
    },

    upsertProjectRecord(project) {
      if (!project || !project.project_id) return;
      state.projects = upsertProject(state.projects, project);
      emit('project-updated');
    },

    removeProjectRecord(projectId) {
      if (!projectId) return;
      state.projects = state.projects.filter((p) => p.project_id !== projectId);
      if (state.collapsedProjectIds.has(projectId)) {
        const next = new Set(state.collapsedProjectIds);
        next.delete(projectId);
        state.collapsedProjectIds = next;
        saveCollapsedProjects(next);
      }
      if (state.renamingProjectId === projectId) {
        state.renamingProjectId = null;
      }
      emit('project-deleted');
    },

    setSelectedAgent(agentId) {
      const changed = state.selectedAgentId !== (agentId || null);
      state.selectedAgentId = agentId || null;
      state.composerError = null;
      state.mobileRailOpen = false;
      state.popover = { ...state.popover, type: null, slashSelectedIdx: 0 };
      if (changed) {
        state.pagination = { loading: false, error: null };
        state.traceFetchByTurn = {};
        state.expandedTraceIds = new Set();
        state.collapsedTraceIds = new Set();
        state.expandedCompactIds = new Set();
      }
      if (state.selectedAgentDetail && state.selectedAgentDetail.agent_id !== agentId) {
        state.selectedAgentDetail = null;
      }
      emit('select-agent');
    },

    setDetailLoading(isLoading) {
      state.detailLoading = Boolean(isLoading);
      emit('detail-loading');
    },

    setAgentDetail(detail) {
      if (!detail || !detail.agent_id) return;
      const { turns, compacts, ...summary } = detail;
      state.agents = upsertAgentSummary(state.agents, summary);
      reconcileCompactingState(state, detail);
      syncAgentMcpsStatus(state, detail.agent_id, detail.status);
      if (state.selectedAgentId === detail.agent_id) {
        const prev = state.selectedAgentDetail;
        const switchedSession =
          !prev ||
          prev.agent_id !== detail.agent_id ||
          String(prev.active_session_id || '') !== String(detail.active_session_id || '');
        state.traceFetchByTurn = {};
        state.pagination = { loading: false, error: null };
        if (switchedSession) {
          state.expandedTraceIds = new Set();
          state.collapsedTraceIds = new Set();
          state.expandedCompactIds = new Set();
        }
        state.selectedAgentDetail = {
          ...detail,
          turns: Array.isArray(turns) ? [...turns] : [],
          compacts: Array.isArray(compacts) ? [...compacts] : [],
        };
        state.detailLoading = false;
      }
      emit('agent-detail');
    },

    mergeAgentSummary(detail) {
      if (!detail || !detail.agent_id) return;
      const {
        turns: _turns,
        compacts: _compacts,
        total_turns: _totalTurns,
        has_more_turns: _hasMore,
        remaining_turns: _remaining,
        oldest_turn_id: _oldest,
        ...summary
      } = detail;
      state.agents = upsertAgentSummary(state.agents, summary);
      reconcileCompactingState(state, summary);
      syncAgentMcpsStatus(state, detail.agent_id, summary.status);
      if (state.selectedAgentDetail && state.selectedAgentDetail.agent_id === detail.agent_id) {
        state.selectedAgentDetail = {
          ...state.selectedAgentDetail,
          ...summary,
          turns: state.selectedAgentDetail.turns,
          compacts: state.selectedAgentDetail.compacts,
          total_turns: state.selectedAgentDetail.total_turns,
          has_more_turns: state.selectedAgentDetail.has_more_turns,
          remaining_turns: state.selectedAgentDetail.remaining_turns,
          oldest_turn_id: state.selectedAgentDetail.oldest_turn_id,
        };
      }
      emit('agent-summary');
    },

    setFilter(patch) {
      state.filters = { ...state.filters, ...patch };
      emit('filter');
    },

    resetFilters() {
      state.filters = { origin: 'all', search: '' };
      emit('filter');
    },

    setMobileRailOpen(open) {
      state.mobileRailOpen = Boolean(open);
      emit('mobile-rail');
    },

    setDraft(agentId, text) {
      if (!agentId) return;
      const nextText = String(text ?? '');
      state.draftsByAgent[agentId] = nextText;
      if (state.selectedAgentId !== agentId) return;

      if (isSlashAutocompleteActive(nextText)) {
        const list = filterSlashCommands(nextText);
        const wasSlash = state.popover.type === 'slash';
        const nextIdx = wasSlash
          ? Math.min(state.popover.slashSelectedIdx, Math.max(0, list.length - 1))
          : 0;
        state.popover = { ...state.popover, type: 'slash', slashSelectedIdx: nextIdx };
        emit('popover');
      } else if (state.popover.type === 'slash') {
        state.popover = { ...state.popover, type: null, slashSelectedIdx: 0 };
        emit('popover');
      }
      // Plain text typing emits nothing so focus & IME stay completely untouched.
    },

    setDraftAndFocus(agentId, text, { closePopover = true } = {}) {
      if (!agentId) return;
      const nextText = String(text ?? '');
      state.draftsByAgent[agentId] = nextText;
      draftSyncCounter += 1;
      state.draftSyncByAgent[agentId] = { seq: draftSyncCounter, caretPos: nextText.length };
      if (closePopover && state.popover.type) {
        state.popover = { ...state.popover, type: null, slashSelectedIdx: 0 };
      }
      emit('draft-change');
    },

    clearDraft(agentId, { focus = true } = {}) {
      if (!agentId) return;
      state.draftsByAgent[agentId] = '';
      if (focus) {
        draftSyncCounter += 1;
        state.draftSyncByAgent[agentId] = { seq: draftSyncCounter, caretPos: 0 };
      }
      emit('clear-draft');
    },

    recordRecentModelUsed(modelId) {
      state.recentModels = recordRecentModel(state.recentModels, modelId);
    },

    openModelPopover({ initialQuery = '' } = {}) {
      modelQuerySyncCounter += 1;
      state.popover = {
        type: 'model',
        modelQuery: String(initialQuery || ''),
        modelQuerySyncSeq: modelQuerySyncCounter,
        slashSelectedIdx: 0,
      };
      emit('popover');
    },

    toggleModelPopover() {
      if (state.popover.type === 'model') {
        state.popover = { ...state.popover, type: null };
        emit('popover');
        return false;
      }
      modelQuerySyncCounter += 1;
      state.popover = {
        type: 'model',
        modelQuery: '',
        modelQuerySyncSeq: modelQuerySyncCounter,
        slashSelectedIdx: 0,
      };
      emit('popover');
      return true;
    },

    toggleSlashMenu() {
      if (state.popover.type === 'slash') {
        state.popover = { ...state.popover, type: null, slashSelectedIdx: 0 };
      } else {
        state.popover = { ...state.popover, type: 'slash', slashSelectedIdx: 0 };
      }
      emit('popover');
    },

    openHelpPopover() {
      state.popover = { ...state.popover, type: 'help', slashSelectedIdx: 0 };
      emit('popover');
    },

    closePopover() {
      if (!state.popover.type) return;
      state.popover = { ...state.popover, type: null, slashSelectedIdx: 0 };
      emit('popover');
    },

    setModelQuery(query, { syncInput = false } = {}) {
      const next = String(query ?? '');
      if (syncInput) {
        modelQuerySyncCounter += 1;
      }
      state.popover = {
        ...state.popover,
        modelQuery: next,
        ...(syncInput ? { modelQuerySyncSeq: modelQuerySyncCounter } : {}),
      };
      emit('model-search');
    },

    moveSlashSelection(delta) {
      if (state.popover.type !== 'slash') return;
      const activeId = state.selectedAgentId || '';
      const draft = activeId ? state.draftsByAgent[activeId] || '' : '';
      const list = filterSlashCommands(draft);
      if (list.length === 0) return;
      const cur = Math.max(0, Math.min(state.popover.slashSelectedIdx, list.length - 1));
      const nextIdx = (cur + delta + list.length) % list.length;
      state.popover = { ...state.popover, slashSelectedIdx: nextIdx };
      emit('slash-nav');
    },

    setPaginationState(patch) {
      state.pagination = { ...state.pagination, ...patch };
      emit('load-older-state');
    },

    prependOlderMessages(agentId, sessionId, response) {
      const detail = state.selectedAgentDetail;
      if (!detail || detail.agent_id !== agentId) return;
      if (String(detail.active_session_id || '') !== String(sessionId || '')) return;

      const existingTurns = Array.isArray(detail.turns) ? detail.turns : [];
      const existingIds = new Set(existingTurns.map((t) => t.turn_id));
      const olderTurns = Array.isArray(response?.turns)
        ? response.turns.filter((t) => t && t.turn_id && !existingIds.has(t.turn_id))
        : [];
      const mergedTurns = [...olderTurns, ...existingTurns];
      const mergedCompacts = mergeCompactsChronological(detail.compacts, response?.compacts);

      state.selectedAgentDetail = {
        ...detail,
        turns: mergedTurns,
        compacts: mergedCompacts,
        has_more_turns: Boolean(response?.has_more),
        remaining_turns: Math.max(0, Number(response?.remaining_turns) || 0),
        oldest_turn_id: response?.oldest_turn_id ?? (mergedTurns[0]?.turn_id || null),
        total_turns: Math.max(
          Number(response?.total) || 0,
          Number(detail.total_turns) || 0,
          mergedTurns.length,
        ),
      };
      state.pagination = { loading: false, error: null };
      emit('prepend-older');
    },

    setTraceFetchState(turnId, patch) {
      if (!turnId) return;
      state.traceFetchByTurn = {
        ...state.traceFetchByTurn,
        [turnId]: {
          loading: Boolean(patch?.loading),
          error: patch?.error ? { code: patch.error.code, message: patch.error.message } : null,
        },
      };
      emit('trace-fetch', { targetTurnId: turnId });
    },

    applyTurnFullTrace(agentId, sessionId, fullTurn) {
      const detail = state.selectedAgentDetail;
      if (!detail || detail.agent_id !== agentId || !fullTurn || !fullTurn.turn_id) return;
      if (String(detail.active_session_id || '') !== String(sessionId || '')) return;

      const turns = (detail.turns || []).map((t) =>
        t.turn_id === fullTurn.turn_id ? { ...fullTurn } : t,
      );
      const nextFetch = { ...state.traceFetchByTurn };
      delete nextFetch[fullTurn.turn_id];
      state.traceFetchByTurn = nextFetch;
      state.selectedAgentDetail = { ...detail, turns };
      emit('patch-trace', { targetTurnId: fullTurn.turn_id });
    },

    toggleCompactCard(compactId) {
      if (!compactId) return;
      const next = new Set(state.expandedCompactIds);
      if (next.has(compactId)) {
        next.delete(compactId);
      } else {
        next.add(compactId);
      }
      state.expandedCompactIds = next;
      emit('toggle-compact', { targetCompactId: compactId });
    },

    markCompactStartedFromRest(agentId, response, focus = '') {
      if (!agentId || !response || response.status !== 'running') return;
      const compactId = response.compact_id || '';
      const detail = state.selectedAgentDetail;
      const compactAlreadyInDetail =
        Boolean(compactId) &&
        detail?.agent_id === agentId &&
        (detail.compacts || []).some((c) => c.compact_id === compactId);
      if (
        (compactId && settledCompactIds.has(compactId)) ||
        compactAlreadyInDetail ||
        Boolean(state.compactingByAgent[agentId])
      ) {
        return;
      }
      const usage =
        detail?.agent_id === agentId
          ? detail.token_usage
          : state.agents.find((a) => a.agent_id === agentId)?.token_usage;
      const tokensBefore =
        (Number(usage?.input) || 0) + (Number(usage?.output) || 0) + (Number(usage?.thinking) || 0);
      state.compactingByAgent[agentId] = {
        compact_id: compactId,
        session_id: response.session_id || detail?.active_session_id || '',
        focus: String(focus || '').trim(),
        covered_turns: 0,
        tokens_before: tokensBefore,
        active_step: '',
      };
      updateAgentFields(state, agentId, {
        status: 'running',
        active_turn_id: null,
        active_step: '',
        elapsed_ms: 0,
      });
      emit('compact-state');
    },

    beginUpload(agentId, count = 1) {
      if (!agentId) return;
      const prev = Number(state.uploadingCountByAgent[agentId]) || 0;
      state.uploadingCountByAgent[agentId] = prev + Math.max(1, Number(count) || 1);
      emit('upload-state');
    },

    completeUpload(agentId, count, uploadedPaths, selection) {
      if (!agentId) return;
      const prev = Number(state.uploadingCountByAgent[agentId]) || 0;
      const remaining = Math.max(0, prev - Math.max(1, Number(count) || 1));
      if (remaining === 0) {
        delete state.uploadingCountByAgent[agentId];
      } else {
        state.uploadingCountByAgent[agentId] = remaining;
      }

      const validPaths = (uploadedPaths || []).map((p) => String(p || '').trim()).filter(Boolean);
      if (validPaths.length > 0) {
        const { nextDraft, caretPos } = splicePathsIntoDraft(
          state.draftsByAgent[agentId] || '',
          validPaths,
          selection,
        );
        state.draftsByAgent[agentId] = nextDraft;
        draftSyncCounter += 1;
        state.draftSyncByAgent[agentId] = { seq: draftSyncCounter, caretPos };
      }
      emit('upload-state');
    },

    setSwitchingModel(agentId, switching) {
      if (!agentId) return;
      if (switching) {
        state.switchingModelByAgent[agentId] = true;
      } else {
        delete state.switchingModelByAgent[agentId];
      }
      emit('switching-model');
    },

    setComposerSending(sending) {
      state.composerSending = Boolean(sending);
      emit('composer-sending');
    },

    setComposerError(error) {
      state.composerError = error ? { code: error.code, message: error.message } : null;
      emit('composer-error');
    },

    setCopiedWaitCommand(cmd) {
      state.copiedWaitCommand = cmd || null;
      emit('copied-wait');
    },

    recordDispatchedTurn(agentId, sendResponse) {
      if (!sendResponse || !sendResponse.turn) return;
      const turn = sendResponse.turn;
      if (sendResponse.wait_command && !state.latestWaitByAgent[agentId]) {
        state.latestWaitByAgent[agentId] = sendResponse.wait_command;
      }
      const existingTurnInDetail =
        state.selectedAgentDetail?.agent_id === agentId &&
        (state.selectedAgentDetail.turns || []).some((t) => t.turn_id === turn.turn_id);
      if (settledTurnIds.has(turn.turn_id) || existingTurnInDetail) {
        return;
      }
      delete state.compactingByAgent[agentId];
      if (sendResponse.wait_command) {
        state.latestWaitByAgent[agentId] = sendResponse.wait_command;
      }
      updateAgentFields(state, agentId, {
        status: 'running',
        active_turn_id: turn.turn_id,
        elapsed_ms: 0,
        last_activity_at: turn.created_at,
        ...(turn.source ? { last_called_by: turn.source } : {}),
      });
      if (
        state.selectedAgentDetail &&
        state.selectedAgentDetail.agent_id === agentId &&
        turnSessionMatchesDetail(state.selectedAgentDetail, turn.session_id)
      ) {
        const prevTurns = state.selectedAgentDetail.turns || [];
        const existed = prevTurns.some((t) => t.turn_id === turn.turn_id);
        const nextTurns = upsertTurn(prevTurns, turn);
        state.selectedAgentDetail = {
          ...state.selectedAgentDetail,
          turns: nextTurns,
          total_turns: Math.max(
            nextTurns.length,
            (Number(state.selectedAgentDetail.total_turns) || 0) + (existed ? 0 : 1),
          ),
          oldest_turn_id: state.selectedAgentDetail.oldest_turn_id || nextTurns[0]?.turn_id || null,
        };
      }
      emit('dispatched-turn', { targetTurnId: turn.turn_id });
    },

    toggleThinking(turnId, thinkingId) {
      const key = `th:${turnId}:${thinkingId}`;
      const turn = state.selectedAgentDetail?.turns?.find((t) => t.turn_id === turnId);
      const th = turn?.thinking?.find((b) => b.id === thinkingId);
      const defaultOpen =
        turn?.status === 'running' ? Boolean(th?.streaming) : DEFAULT_THINKING_EXPANDED;
      const currentlyOpen = state.expandedTraceIds.has(key)
        ? true
        : state.collapsedTraceIds.has(key)
          ? false
          : defaultOpen;

      if (currentlyOpen) {
        state.expandedTraceIds.delete(key);
        state.collapsedTraceIds.add(key);
      } else {
        state.collapsedTraceIds.delete(key);
        state.expandedTraceIds.add(key);
      }
      const nextExpanded = !currentlyOpen;
      emit('toggle-trace', { targetTurnId: turnId });
      return { expanded: nextExpanded, needsFetch: nextExpanded && th?.detail_loaded === false };
    },

    toggleToolCall(turnId, toolCallId) {
      const key = `tc:${turnId}:${toolCallId}`;
      const turn = state.selectedAgentDetail?.turns?.find((t) => t.turn_id === turnId);
      const call = turn?.tool_calls?.find((c) => c.id === toolCallId);
      // All historical tool calls (including error/cancelled) default collapsed; only live running expands.
      const defaultOpen = turn?.status === 'running' && call?.status === 'running';
      const currentlyOpen = state.expandedTraceIds.has(key)
        ? true
        : state.collapsedTraceIds.has(key)
          ? false
          : defaultOpen;

      if (currentlyOpen) {
        state.expandedTraceIds.delete(key);
        state.collapsedTraceIds.add(key);
      } else {
        state.collapsedTraceIds.delete(key);
        state.expandedTraceIds.add(key);
      }
      const nextExpanded = !currentlyOpen;
      emit('toggle-trace', { targetTurnId: turnId });
      return { expanded: nextExpanded, needsFetch: nextExpanded && call?.detail_loaded === false };
    },

    setMcpCatalog(patch) {
      state.mcpCatalog = { ...state.mcpCatalog, ...patch };
      emit('mcp-catalog');
    },

    setUsage(patch) {
      state.usage = { ...state.usage, ...patch };
      emit('usage');
    },

    setModelsCatalog(patch) {
      state.modelsCatalog = { ...state.modelsCatalog, ...patch };
      emit('models');
    },

    setRuntime(patch, { reason = 'runtime' } = {}) {
      const next = { ...state.runtime, ...patch };
      state.runtime = next;
      const diskVersion = next.data?.disk_version;
      if (diskVersion && state.meta && state.meta.agy_version !== diskVersion) {
        state.meta = { ...state.meta, agy_version: diskVersion };
      }
      emit(reason);
    },

    setRuntimeAgentPending(agentId, mode) {
      if (!agentId) return;
      const nextPending = { ...state.runtime.pendingAgents };
      if (mode) {
        nextPending[agentId] = mode;
      } else {
        delete nextPending[agentId];
      }
      state.runtime = { ...state.runtime, pendingAgents: nextPending };
      emit('runtime-ui');
    },

    setAgentMcps(agentId, patch, { reason = 'agent-mcps' } = {}) {
      if (!agentId) return;
      const prev = ensureAgentMcpsEntry(agentId);
      state.agentMcpsByAgent = {
        ...state.agentMcpsByAgent,
        [agentId]: { ...prev, ...patch },
      };
      emit(reason, { agentId });
    },

    setMcpsRuntime(patch, { reason = 'mcps-runtime' } = {}) {
      state.mcpsRuntime = { ...state.mcpsRuntime, ...patch };
      emit(reason);
    },

    setSingleMcpPending(agentId, { wholeAgent = false, name = null, active = false } = {}) {
      if (!agentId) return;
      const prevEntry = state.mcpPending.singleByAgent[agentId] || {
        wholeAgent: false,
        names: [],
      };
      const namesSet = new Set(Array.isArray(prevEntry.names) ? prevEntry.names : []);
      let nextWhole = Boolean(prevEntry.wholeAgent);
      if (wholeAgent) {
        nextWhole = Boolean(active);
      }
      if (name) {
        if (active) {
          namesSet.add(String(name));
        } else {
          namesSet.delete(String(name));
        }
      }
      const nextSingle = { ...state.mcpPending.singleByAgent };
      if (!nextWhole && namesSet.size === 0) {
        delete nextSingle[agentId];
      } else {
        nextSingle[agentId] = {
          wholeAgent: nextWhole,
          names: Array.from(namesSet),
        };
      }
      state.mcpPending = {
        ...state.mcpPending,
        singleByAgent: nextSingle,
      };
      emit('mcp-pending', { agentId });
    },

    setBatchMcpPending(mcpName, mode, active) {
      if (!mcpName || !mode) return;
      const key = `${mcpName}::${mode}`;
      const nextBatch = { ...state.mcpPending.batchByKey };
      if (active) {
        nextBatch[key] = true;
      } else {
        delete nextBatch[key];
      }
      state.mcpPending = {
        ...state.mcpPending,
        batchByKey: nextBatch,
      };
      emit('mcp-pending');
    },

    setHistory(patch) {
      state.history = { ...state.history, ...patch };
      emit('history');
    },

    setFsBrowser(patch, { rerender = true } = {}) {
      if (!rerender) {
        Object.assign(state.fsBrowser, patch);
        return;
      }
      state.fsBrowser = { ...state.fsBrowser, ...patch };
      emit('fs-browser');
    },

    setDrawer(drawer) {
      state.drawer = drawer;
      emit('drawer');
    },

    patchDrawer(patch, { rerender = true } = {}) {
      if (!state.drawer) return;
      state.drawer = { ...state.drawer, ...patch };
      if (rerender) emit('drawer');
    },

    patchDrawerForm(patch, { rerender = true } = {}) {
      if (!state.drawer || !state.drawer.form) return;
      if (!rerender) {
        Object.assign(state.drawer.form, patch);
        return;
      }
      state.drawer = {
        ...state.drawer,
        validationError: null,
        error: null,
        form: { ...state.drawer.form, ...patch },
      };
      emit('drawer-form');
    },

    showErrorToast(message) {
      errorToastSeq += 1;
      state.errorToast = {
        id: errorToastSeq,
        message: String(message || t('common.operationFailed', {}, state.locale)),
      };
      emit('error-toast');
    },

    tickElapsed(deltaMs = 1000) {
      let runningCount = 0;
      const nextAgents = state.agents.map((agent) => {
        if (agent.status !== 'running') return agent;
        runningCount += 1;
        return { ...agent, elapsed_ms: (Number(agent.elapsed_ms) || 0) + deltaMs };
      });
      if (runningCount === 0) return false;
      state.agents = nextAgents;
      if (state.selectedAgentDetail && state.selectedAgentDetail.status === 'running') {
        state.selectedAgentDetail = {
          ...state.selectedAgentDetail,
          elapsed_ms: (Number(state.selectedAgentDetail.elapsed_ms) || 0) + deltaMs,
        };
      }
      emit('tick');
      return true;
    },

    applyEvent(ev) {
      if (!ev || !ev.type) return { needsResync: false };
      const payload = ev.payload || {};
      const agentId = ev.agent_id || payload.agent_id || payload.agent?.agent_id || null;

      switch (ev.type) {
        case 'stream.resync_required':
          return { needsResync: true };

        case 'project.created':
        case 'project.updated': {
          if (payload.project) {
            state.projects = upsertProject(state.projects, payload.project);
            emit(`sse:${ev.type}`);
          }
          return { needsResync: false };
        }

        case 'project.deleted': {
          const projectId = payload.project_id;
          if (projectId) {
            state.projects = state.projects.filter((p) => p.project_id !== projectId);
            if (state.collapsedProjectIds.has(projectId)) {
              const next = new Set(state.collapsedProjectIds);
              next.delete(projectId);
              state.collapsedProjectIds = next;
              saveCollapsedProjects(next);
            }
            if (state.renamingProjectId === projectId) {
              state.renamingProjectId = null;
            }
            emit('sse:project.deleted');
          }
          return { needsResync: false };
        }

        case 'agent.created': {
          const created = payload.agent;
          if (!created) return { needsResync: false };
          state.agents = upsertAgentSummary(state.agents, created);
          let autoSelectedId = null;
          if (!state.selectedAgentId) {
            state.selectedAgentId = created.agent_id;
            autoSelectedId = created.agent_id;
          }
          emit('sse:agent.created');
          return { needsResync: false, autoSelectedId };
        }

        case 'agent.updated': {
          const updated = payload.agent;
          if (!updated) return { needsResync: false };
          state.agents = upsertAgentSummary(state.agents, updated);
          reconcileCompactingState(state, updated);
          syncAgentMcpsStatus(state, updated.agent_id, updated.status);
          if (state.selectedAgentDetail && state.selectedAgentDetail.agent_id === updated.agent_id) {
            state.selectedAgentDetail = {
              ...state.selectedAgentDetail,
              ...updated,
              turns: state.selectedAgentDetail.turns,
              compacts: state.selectedAgentDetail.compacts,
              total_turns: state.selectedAgentDetail.total_turns,
              has_more_turns: state.selectedAgentDetail.has_more_turns,
              remaining_turns: state.selectedAgentDetail.remaining_turns,
              oldest_turn_id: state.selectedAgentDetail.oldest_turn_id,
            };
          }
          emit('sse:agent.updated');
          return { needsResync: false, updatedAgentId: updated.agent_id };
        }

        case 'agent.deleted': {
          const deletedId = payload.agent_id || ev.agent_id;
          if (!deletedId) return { needsResync: false };
          state.agents = state.agents.filter((a) => a.agent_id !== deletedId);
          delete state.draftsByAgent[deletedId];
          delete state.draftSyncByAgent[deletedId];
          delete state.uploadingCountByAgent[deletedId];
          delete state.switchingModelByAgent[deletedId];
          delete state.latestWaitByAgent[deletedId];
          delete state.compactingByAgent[deletedId];
          if (Object.prototype.hasOwnProperty.call(state.agentMcpsByAgent, deletedId)) {
            const nextMcps = { ...state.agentMcpsByAgent };
            delete nextMcps[deletedId];
            state.agentMcpsByAgent = nextMcps;
          }
          if (Object.prototype.hasOwnProperty.call(state.mcpPending.singleByAgent, deletedId)) {
            const nextSingle = { ...state.mcpPending.singleByAgent };
            delete nextSingle[deletedId];
            state.mcpPending = { ...state.mcpPending, singleByAgent: nextSingle };
          }
          let nextSelectedId = null;
          let selectionChanged = false;
          if (state.selectedAgentId === deletedId) {
            state.selectedAgentId = state.agents[0]?.agent_id || null;
            state.selectedAgentDetail = null;
            state.composerError = null;
            state.popover = { ...state.popover, type: null, slashSelectedIdx: 0 };
            state.pagination = { loading: false, error: null };
            state.traceFetchByTurn = {};
            nextSelectedId = state.selectedAgentId;
            selectionChanged = true;
          }
          if (
            state.drawer &&
            (state.drawer.type === 'inspector' ||
              state.drawer.type === 'edit' ||
              state.drawer.type === 'history') &&
            (state.drawer.agentId === deletedId || !state.selectedAgentId)
          ) {
            state.drawer = null;
          }
          emit('sse:agent.deleted');
          return { needsResync: false, selectionChanged, nextSelectedId };
        }

        case 'session.created': {
          const session = payload.session;
          const updatedAgent = payload.agent;
          if (updatedAgent) {
            state.agents = upsertAgentSummary(state.agents, updatedAgent);
            reconcileCompactingState(state, updatedAgent);
          }
          if (agentId) {
            delete state.compactingByAgent[agentId];
          }
          if (agentId && session && state.history.agentId === agentId) {
            state.history = {
              ...state.history,
              sessions: upsertSessionSummary(state.history.sessions, session, { activate: true }),
            };
          }
          if (agentId && state.selectedAgentDetail?.agent_id === agentId) {
            state.selectedAgentDetail = {
              ...state.selectedAgentDetail,
              ...(updatedAgent || {}),
              active_session_id: session?.session_id || updatedAgent?.active_session_id || null,
              active_session_title:
                session?.title || updatedAgent?.active_session_title || '',
              turns: [],
              compacts: [],
              total_turns: 0,
              has_more_turns: false,
              remaining_turns: 0,
              oldest_turn_id: null,
            };
            state.traceFetchByTurn = {};
            state.pagination = { loading: false, error: null };
            state.expandedTraceIds = new Set();
            state.collapsedTraceIds = new Set();
            state.expandedCompactIds = new Set();
            state.composerError = null;
          }
          emit('sse:session.created');
          return { needsResync: false };
        }

        case 'session.updated': {
          const session = payload.session;
          if (!agentId || !session) return { needsResync: false };
          if (state.history.agentId === agentId) {
            state.history = {
              ...state.history,
              sessions: upsertSessionSummary(state.history.sessions, session, { activate: false }),
            };
          }
          const curAgent = state.agents.find((a) => a.agent_id === agentId);
          if (
            curAgent &&
            curAgent.active_session_id &&
            curAgent.active_session_id === session.session_id
          ) {
            updateAgentFields(state, agentId, {
              active_session_title: session.title,
            });
          }
          emit('sse:session.updated');
          return { needsResync: false };
        }

        case 'session.activated': {
          const session = payload.session;
          const updatedAgent = payload.agent;
          if (updatedAgent) {
            state.agents = upsertAgentSummary(state.agents, updatedAgent);
            reconcileCompactingState(state, updatedAgent);
          } else if (agentId) {
            delete state.compactingByAgent[agentId];
          }
          if (agentId && session && state.history.agentId === agentId) {
            state.history = {
              ...state.history,
              sessions: upsertSessionSummary(state.history.sessions, session, { activate: true }),
            };
          }
          let reloadDetailForAgentId = null;
          if (agentId && state.selectedAgentId === agentId) {
            const alreadyOnSession =
              state.selectedAgentDetail &&
              state.selectedAgentDetail.agent_id === agentId &&
              session?.session_id &&
              state.selectedAgentDetail.active_session_id === session.session_id;
            if (alreadyOnSession) {
              state.selectedAgentDetail = {
                ...state.selectedAgentDetail,
                ...(updatedAgent || {}),
              };
            } else {
              if (state.selectedAgentDetail && state.selectedAgentDetail.agent_id === agentId) {
                state.selectedAgentDetail = {
                  ...state.selectedAgentDetail,
                  ...(updatedAgent || {}),
                  active_session_id: session?.session_id || updatedAgent?.active_session_id || null,
                  active_session_title:
                    session?.title || updatedAgent?.active_session_title || '',
                  turns: [],
                  compacts: [],
                  total_turns: 0,
                  has_more_turns: false,
                  remaining_turns: 0,
                  oldest_turn_id: null,
                };
                state.traceFetchByTurn = {};
                state.pagination = { loading: false, error: null };
                state.expandedTraceIds = new Set();
                state.collapsedTraceIds = new Set();
                state.expandedCompactIds = new Set();
              }
              reloadDetailForAgentId = agentId;
            }
          }
          emit('sse:session.activated');
          return { needsResync: false, reloadDetailForAgentId };
        }

        case 'session.deleted': {
          const deletedSessionId = payload.session_id;
          if (!agentId || !deletedSessionId) return { needsResync: false };
          if (payload.session_count !== undefined) {
            updateAgentFields(state, agentId, { session_count: payload.session_count });
          }
          if (state.history.agentId === agentId) {
            state.history = {
              ...state.history,
              sessions: state.history.sessions.filter((s) => s.session_id !== deletedSessionId),
            };
          }
          if (state.drawer?.confirmDeleteSessionId === deletedSessionId) {
            state.drawer = { ...state.drawer, confirmDeleteSessionId: null };
          }
          emit('sse:session.deleted');
          return { needsResync: false };
        }

        case 'session.compact_started': {
          if (!agentId) return { needsResync: false };
          if (payload.compact_id && settledCompactIds.has(payload.compact_id)) {
            return { needsResync: false };
          }
          state.compactingByAgent[agentId] = {
            compact_id: payload.compact_id || '',
            session_id: payload.session_id || '',
            focus: payload.focus || '',
            covered_turns: Number(payload.covered_turns) || 0,
            tokens_before: Number(payload.tokens_before) || 0,
            active_step: payload.active_step || '',
          };
          updateAgentFields(state, agentId, {
            status: payload.agent_status || 'running',
            active_turn_id: null,
            active_step: payload.active_step || '',
            elapsed_ms: 0,
            last_activity_at: ev.timestamp,
          });
          emit('compact-state');
          return { needsResync: false };
        }

        case 'session.compacted': {
          if (!agentId) return { needsResync: false };
          delete state.compactingByAgent[agentId];
          const updatedAgent = payload.agent || null;
          const checkpoint = payload.checkpoint || null;
          rememberSettledId(
            settledCompactIds,
            checkpoint?.compact_id || payload.compact_id,
            MAX_SETTLED_COMPACT_IDS,
          );
          const tokenUsage = payload.token_usage || updatedAgent?.token_usage || null;
          if (updatedAgent) {
            state.agents = upsertAgentSummary(state.agents, {
              ...updatedAgent,
              ...(tokenUsage ? { token_usage: tokenUsage } : {}),
            });
          } else if (tokenUsage) {
            updateAgentFields(state, agentId, { token_usage: tokenUsage });
          }

          if (payload.session_id && state.history.agentId === agentId) {
            state.history = {
              ...state.history,
              sessions: state.history.sessions.map((s) =>
                s.session_id === payload.session_id && payload.compact_count !== undefined
                  ? { ...s, compact_count: payload.compact_count }
                  : s,
              ),
            };
          }

          if (state.selectedAgentDetail && state.selectedAgentDetail.agent_id === agentId) {
            const detail = state.selectedAgentDetail;
            const matchesSession =
              !payload.session_id ||
              !detail.active_session_id ||
              String(detail.active_session_id) === String(payload.session_id);
            const nextCompacts =
              matchesSession && checkpoint
                ? upsertCompact(detail.compacts || [], checkpoint)
                : detail.compacts || [];
            if (matchesSession && checkpoint?.compact_id) {
              const nextExpanded = new Set(state.expandedCompactIds);
              nextExpanded.add(checkpoint.compact_id);
              state.expandedCompactIds = nextExpanded;
            }
            state.selectedAgentDetail = {
              ...detail,
              ...(updatedAgent || {}),
              ...(tokenUsage ? { token_usage: tokenUsage } : {}),
              turns: detail.turns,
              compacts: nextCompacts,
              total_turns: detail.total_turns,
              has_more_turns: detail.has_more_turns,
              remaining_turns: detail.remaining_turns,
              oldest_turn_id: detail.oldest_turn_id,
            };
          }
          emit('patch-compact', { targetCompactId: checkpoint?.compact_id || null });
          return { needsResync: false };
        }

        case 'session.compact_cancelled': {
          if (!agentId) return { needsResync: false };
          delete state.compactingByAgent[agentId];
          rememberSettledId(settledCompactIds, payload.compact_id, MAX_SETTLED_COMPACT_IDS);
          const updatedAgent = payload.agent || null;
          if (updatedAgent) {
            state.agents = upsertAgentSummary(state.agents, updatedAgent);
            if (state.selectedAgentDetail && state.selectedAgentDetail.agent_id === agentId) {
              const detail = state.selectedAgentDetail;
              state.selectedAgentDetail = {
                ...detail,
                ...updatedAgent,
                turns: detail.turns,
                compacts: detail.compacts,
                total_turns: detail.total_turns,
                has_more_turns: detail.has_more_turns,
                remaining_turns: detail.remaining_turns,
                oldest_turn_id: detail.oldest_turn_id,
              };
            }
          } else {
            updateAgentFields(state, agentId, {
              status: 'interrupted',
              active_turn_id: null,
              active_step: payload.reason || '',
              elapsed_ms: 0,
            });
          }
          emit('compact-state');
          return { needsResync: false };
        }

        case 'session.compact_failed': {
          if (!agentId) return { needsResync: false };
          delete state.compactingByAgent[agentId];
          rememberSettledId(settledCompactIds, payload.compact_id, MAX_SETTLED_COMPACT_IDS);
          const updatedAgent = payload.agent || null;
          if (updatedAgent) {
            state.agents = upsertAgentSummary(state.agents, updatedAgent);
            if (state.selectedAgentDetail && state.selectedAgentDetail.agent_id === agentId) {
              const detail = state.selectedAgentDetail;
              state.selectedAgentDetail = {
                ...detail,
                ...updatedAgent,
                turns: detail.turns,
                compacts: detail.compacts,
                total_turns: detail.total_turns,
                has_more_turns: detail.has_more_turns,
                remaining_turns: detail.remaining_turns,
                oldest_turn_id: detail.oldest_turn_id,
              };
            }
          } else {
            updateAgentFields(state, agentId, {
              status: 'error',
              active_turn_id: null,
              active_step: '',
              elapsed_ms: 0,
            });
          }
          if (state.selectedAgentId === agentId && payload.error) {
            state.composerError = {
              code: payload.error.code || 'COMPACT_FAILED',
              message: payload.error.message || t('biz.compactFailed', {}, state.locale),
            };
          }
          emit('compact-state');
          return { needsResync: false };
        }

        case 'turn.started': {
          const turn = payload.turn;
          if (!agentId || !turn) return { needsResync: false };
          if (settledTurnIds.has(turn.turn_id)) {
            return { needsResync: false };
          }
          delete state.compactingByAgent[agentId];
          if (turn.wait_command) {
            state.latestWaitByAgent[agentId] = turn.wait_command;
          }
          updateAgentFields(state, agentId, {
            status: payload.agent_status || 'running',
            active_turn_id: turn.turn_id,
            active_step: payload.active_step ?? '',
            elapsed_ms: 0,
            last_activity_at: ev.timestamp || turn.created_at,
            ...(turn.source ? { last_called_by: turn.source } : {}),
          });
          if (
            state.selectedAgentDetail &&
            state.selectedAgentDetail.agent_id === agentId &&
            turnSessionMatchesDetail(state.selectedAgentDetail, turn.session_id)
          ) {
            const prevTurns = state.selectedAgentDetail.turns || [];
            const existed = prevTurns.some((t) => t.turn_id === turn.turn_id);
            const nextTurns = upsertTurn(prevTurns, turn);
            state.selectedAgentDetail = {
              ...state.selectedAgentDetail,
              turns: nextTurns,
              total_turns: Math.max(
                nextTurns.length,
                (Number(state.selectedAgentDetail.total_turns) || 0) + (existed ? 0 : 1),
              ),
              oldest_turn_id:
                state.selectedAgentDetail.oldest_turn_id || nextTurns[0]?.turn_id || null,
            };
          }
          emit('sse:turn.started', { targetTurnId: turn.turn_id });
          return { needsResync: false };
        }

        case 'turn.thought_delta': {
          const detail = state.selectedAgentDetail;
          if (!detail || detail.agent_id !== agentId) return { needsResync: false };
          if (!turnSessionMatchesDetail(detail, payload.session_id)) return { needsResync: false };
          const turnId = payload.turn_id || ev.turn_id;
          const thinkingId = payload.thinking_id;
          if (!turnId || !thinkingId) return { needsResync: false };
          if (!(detail.turns || []).some((t) => t.turn_id === turnId)) {
            return { needsResync: false };
          }

          const turns = (detail.turns || []).map((t) => {
            if (t.turn_id !== turnId) return t;
            const list = Array.isArray(t.thinking) ? [...t.thinking] : [];
            const idx = list.findIndex((b) => b.id === thinkingId);
            if (idx >= 0) {
              const prev = list[idx];
              list[idx] = {
                ...prev,
                summary: payload.summary || prev.summary,
                content: `${prev.content || ''}${payload.delta || ''}`,
                duration_ms:
                  payload.duration_ms !== undefined ? payload.duration_ms : prev.duration_ms,
                streaming: payload.streaming !== undefined ? Boolean(payload.streaming) : true,
                detail_loaded: true,
              };
            } else {
              list.push({
                id: thinkingId,
                summary: payload.summary || '',
                content: payload.delta || '',
                duration_ms: Number(payload.duration_ms) || 0,
                streaming: payload.streaming !== undefined ? Boolean(payload.streaming) : true,
                detail_loaded: true,
              });
            }
            return { ...t, thinking: list };
          });
          state.selectedAgentDetail = { ...detail, turns };
          emit('sse:turn.thought_delta', { targetTurnId: turnId });
          return { needsResync: false };
        }

        case 'turn.tool_call':
        case 'turn.tool_call_update': {
          if (agentId && payload.active_step !== undefined) {
            updateAgentFields(state, agentId, { active_step: payload.active_step });
          }
          const detail = state.selectedAgentDetail;
          const turnId = payload.turn_id || ev.turn_id;
          if (
            detail &&
            detail.agent_id === agentId &&
            turnSessionMatchesDetail(detail, payload.session_id)
          ) {
            const call = payload.tool_call;
            if (
              turnId &&
              call &&
              call.id &&
              (detail.turns || []).some((t) => t.turn_id === turnId)
            ) {
              const turns = (detail.turns || []).map((t) => {
                if (t.turn_id !== turnId) return t;
                const calls = Array.isArray(t.tool_calls) ? [...t.tool_calls] : [];
                const idx = calls.findIndex((c) => c.id === call.id);
                if (idx >= 0) {
                  calls[idx] = { ...calls[idx], ...call };
                } else {
                  calls.push({ ...call });
                }
                return { ...t, tool_calls: calls };
              });
              state.selectedAgentDetail = { ...detail, turns };
            }
          }
          emit(`sse:${ev.type}`, { targetTurnId: turnId || null });
          return { needsResync: false };
        }

        case 'turn.message_delta': {
          const detail = state.selectedAgentDetail;
          if (!detail || detail.agent_id !== agentId) return { needsResync: false };
          if (!turnSessionMatchesDetail(detail, payload.session_id)) return { needsResync: false };
          const turnId = payload.turn_id || ev.turn_id;
          const delta = payload.delta || '';
          if (!turnId || !delta) return { needsResync: false };
          if (!(detail.turns || []).some((t) => t.turn_id === turnId)) {
            return { needsResync: false };
          }
          const turns = (detail.turns || []).map((t) =>
            t.turn_id === turnId
              ? { ...t, assistant_markdown: `${t.assistant_markdown || ''}${delta}` }
              : t,
          );
          state.selectedAgentDetail = { ...detail, turns };
          emit('sse:turn.message_delta', { targetTurnId: turnId });
          return { needsResync: false };
        }

        case 'turn.usage': {
          const detail = state.selectedAgentDetail;
          const turnId = payload.turn_id || ev.turn_id;
          const matchesActiveDetail =
            detail &&
            detail.agent_id === agentId &&
            turnSessionMatchesDetail(detail, payload.session_id) &&
            (!turnId || (detail.turns || []).some((t) => t.turn_id === turnId));

          if (agentId && payload.token_usage) {
            const nextAgents = state.agents.map((a) =>
              a.agent_id === agentId ? { ...a, token_usage: payload.token_usage } : a,
            );
            state.agents = nextAgents;
            if (matchesActiveDetail) {
              state.selectedAgentDetail = {
                ...state.selectedAgentDetail,
                token_usage: payload.token_usage,
              };
            }
          }
          if (matchesActiveDetail && payload.token_delta && turnId) {
            const turns = (state.selectedAgentDetail.turns || []).map((t) =>
              t.turn_id === turnId ? { ...t, token_delta: payload.token_delta } : t,
            );
            state.selectedAgentDetail = { ...state.selectedAgentDetail, turns };
          }
          emit('sse:turn.usage', { targetTurnId: turnId || null });
          return { needsResync: false };
        }

        case 'turn.completed':
        case 'turn.cancelled':
        case 'turn.error': {
          const turn = payload.turn;
          if (!agentId) return { needsResync: false };
          rememberSettledId(settledTurnIds, turn?.turn_id || ev.turn_id, MAX_SETTLED_TURN_IDS);
          const fallbackStatus =
            ev.type === 'turn.completed'
              ? 'idle'
              : ev.type === 'turn.cancelled'
                ? 'interrupted'
                : 'error';
          updateAgentFields(state, agentId, {
            status: payload.agent_status || fallbackStatus,
            active_turn_id: null,
            active_step: payload.active_step ?? '',
            elapsed_ms: 0,
            last_activity_at: ev.timestamp || turn?.finished_at || turn?.created_at,
          });
          if (
            turn &&
            state.selectedAgentDetail &&
            state.selectedAgentDetail.agent_id === agentId &&
            turnSessionMatchesDetail(state.selectedAgentDetail, turn.session_id)
          ) {
            state.selectedAgentDetail = {
              ...state.selectedAgentDetail,
              turns: upsertTurn(state.selectedAgentDetail.turns || [], turn),
            };
          }
          emit(`sse:${ev.type}`, { targetTurnId: turn?.turn_id || ev.turn_id || null });
          return { needsResync: false };
        }

        case 'session.recreated': {
          if (agentId && payload.new_conversation_id) {
            updateAgentFields(state, agentId, {
              conversation_id: payload.new_conversation_id,
            });
            emit('sse:session.recreated');
          }
          return { needsResync: false };
        }

        case 'preset.created':
        case 'preset.updated': {
          if (payload.preset) {
            state.presets = upsertPreset(state.presets, payload.preset);
            emit(`sse:${ev.type}`);
          }
          return { needsResync: false };
        }

        case 'preset.deleted': {
          const presetId = payload.preset_id;
          if (presetId) {
            state.presets = state.presets.filter((p) => p.preset_id !== presetId);
            if (state.drawer?.confirmDeletePresetId === presetId) {
              state.drawer = { ...state.drawer, confirmDeletePresetId: null };
            }
            emit('sse:preset.deleted');
          }
          return { needsResync: false };
        }

        case 'settings.updated': {
          const nextMode = payload.settings?.system_prompt_mode;
          if (nextMode) {
            state.systemPromptMode = nextMode;
            state.settingsEditable = true;
            emit('sse:settings.updated');
            return { needsResync: false, settingsUpdated: true };
          }
          return { needsResync: false };
        }

        case 'runtime.updated': {
          const snap = payload.runtime;
          if (snap && typeof snap === 'object') {
            const prevStatus = state.runtime.data?.update_status || null;
            const prevDisk = state.runtime.data?.disk_version || null;
            const nextStatus = snap.update_status || null;
            const nextDisk = snap.disk_version || null;
            state.runtime = {
              ...state.runtime,
              loading: false,
              data: snap,
              updating: nextStatus === 'updating',
              error: null,
            };
            if (nextDisk && state.meta && state.meta.agy_version !== nextDisk) {
              state.meta = { ...state.meta, agy_version: nextDisk };
            }
            const runtimeVersionChanged = Boolean(
              (nextStatus === 'updated' && prevStatus !== 'updated') ||
                (prevDisk && nextDisk && prevDisk !== nextDisk),
            );
            emit('sse:runtime.updated');
            return { needsResync: false, runtimeVersionChanged };
          }
          return { needsResync: false };
        }

        case 'mcp.updated': {
          const view = payload.agent_mcps;
          const targetId = view?.agent_id || agentId;
          if (targetId && view && typeof view === 'object') {
            const prev = ensureAgentMcpsEntry(targetId);
            state.agentMcpsByAgent = {
              ...state.agentMcpsByAgent,
              [targetId]: {
                ...prev,
                loading: false,
                data: view,
                error: null,
              },
            };
            emit('sse:mcp.updated', { agentId: targetId });
            return { needsResync: false, mcpUpdatedAgentId: targetId };
          }
          return { needsResync: false };
        }

        case 'mcp.runtime_updated': {
          const snap = payload.runtime;
          if (snap && typeof snap === 'object') {
            state.mcpsRuntime = {
              ...state.mcpsRuntime,
              loading: false,
              data: snap,
              error: null,
            };
            emit('sse:mcp.runtime_updated');
            return { needsResync: false, mcpsRuntimeUpdated: true };
          }
          return { needsResync: false };
        }

        default:
          return { needsResync: false };
      }
    },
  });
}
