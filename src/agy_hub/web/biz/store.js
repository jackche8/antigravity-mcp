/**
 * Centralized frontend state store for Antigravity Agent Hub (v2).
 * Holds authoritative snapshots from REST + incremental live mutations from SSE.
 * Never recomputes backend business rules. Error-only toast channel (zero success toasts).
 */

import { DEFAULT_THINKING_EXPANDED } from '../ui/workspace.js';

const COLLAPSED_PROJECTS_STORAGE_KEY = 'agy_hub_collapsed_projects_v2';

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
    meta: null,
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
    errorToast: null,
  };

  let errorToastSeq = 0;
  let draftSyncCounter = 0;

  function emit(reason = 'state') {
    for (const listener of listeners) {
      listener(state, reason);
    }
  }

  function findSelectedSummary() {
    if (!state.selectedAgentId) return null;
    return state.agents.find((a) => a.agent_id === state.selectedAgentId) || null;
  }

  return Object.freeze({
    getState() {
      return state;
    },

    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },

    getRailState() {
      return {
        hubStatus: state.hubStatus,
        meta: state.meta,
        projects: state.projects,
        agents: state.agents,
        selectedAgentId: state.selectedAgentId,
        collapsedProjectIds: state.collapsedProjectIds,
        renamingProjectId: state.renamingProjectId,
        filters: state.filters,
        usage: state.usage,
        modelsCatalog: state.modelsCatalog,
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
        hubStatus: state.hubStatus,
        meta: state.meta,
        projects: state.projects,
        agents: state.agents,
        selectedAgent: activeDetail,
        modelsCatalog: state.modelsCatalog,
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
        expandedTraceIds: state.expandedTraceIds,
        collapsedTraceIds: state.collapsedTraceIds,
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
        drawer,
        meta: state.meta,
        projects: state.projects,
        mcpCatalog: state.mcpCatalog,
        usage: state.usage,
        modelsCatalog: state.modelsCatalog,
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
      state.selectedAgentId = agentId || null;
      state.composerError = null;
      state.mobileRailOpen = false;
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
      const { turns, ...summary } = detail;
      state.agents = upsertAgentSummary(state.agents, summary);
      if (state.selectedAgentId === detail.agent_id) {
        state.selectedAgentDetail = { ...detail, turns: Array.isArray(turns) ? [...turns] : [] };
        state.detailLoading = false;
      }
      emit('agent-detail');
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
      state.draftsByAgent[agentId] = String(text ?? '');
      // No DOM re-render while typing so focus & IME stay intact.
    },

    clearDraft(agentId) {
      if (!agentId) return;
      state.draftsByAgent[agentId] = '';
      draftSyncCounter += 1;
      state.draftSyncByAgent[agentId] = { seq: draftSyncCounter, caretPos: 0 };
      emit('clear-draft');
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
        state.selectedAgentDetail = {
          ...state.selectedAgentDetail,
          turns: upsertTurn(state.selectedAgentDetail.turns || [], turn),
        };
      }
      emit('dispatched-turn');
    },

    toggleThinking(turnId, thinkingId) {
      const key = `th:${turnId}:${thinkingId}`;
      const currentlyOpen = state.expandedTraceIds.has(key)
        ? true
        : state.collapsedTraceIds.has(key)
          ? false
          : DEFAULT_THINKING_EXPANDED;

      if (currentlyOpen) {
        state.expandedTraceIds.delete(key);
        state.collapsedTraceIds.add(key);
      } else {
        state.collapsedTraceIds.delete(key);
        state.expandedTraceIds.add(key);
      }
      emit('toggle-trace');
    },

    toggleToolCall(turnId, toolCallId) {
      const key = `tc:${turnId}:${toolCallId}`;
      const turn = state.selectedAgentDetail?.turns?.find((t) => t.turn_id === turnId);
      const call = turn?.tool_calls?.find((c) => c.id === toolCallId);
      const defaultOpen = call?.status === 'running' || call?.status === 'error';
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
      emit('toggle-trace');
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
      state.errorToast = { id: errorToastSeq, message: String(message || '操作失败') };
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
          if (state.selectedAgentDetail && state.selectedAgentDetail.agent_id === updated.agent_id) {
            state.selectedAgentDetail = {
              ...state.selectedAgentDetail,
              ...updated,
              turns: state.selectedAgentDetail.turns,
            };
          }
          emit('sse:agent.updated');
          return { needsResync: false };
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
          let nextSelectedId = null;
          let selectionChanged = false;
          if (state.selectedAgentId === deletedId) {
            state.selectedAgentId = state.agents[0]?.agent_id || null;
            state.selectedAgentDetail = null;
            state.composerError = null;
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
                session?.title || updatedAgent?.active_session_title || '新对话',
              turns: [],
            };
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
                    session?.title || updatedAgent?.active_session_title || '当前对话',
                  turns: [],
                };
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

        case 'turn.started': {
          const turn = payload.turn;
          if (!agentId || !turn) return { needsResync: false };
          if (turn.wait_command) {
            state.latestWaitByAgent[agentId] = turn.wait_command;
          }
          updateAgentFields(state, agentId, {
            status: payload.agent_status || 'running',
            active_turn_id: turn.turn_id,
            active_step: payload.active_step ?? '正在启动回合…',
            elapsed_ms: 0,
            last_activity_at: ev.timestamp || turn.created_at,
            ...(turn.source ? { last_called_by: turn.source } : {}),
          });
          if (
            state.selectedAgentDetail &&
            state.selectedAgentDetail.agent_id === agentId &&
            turnSessionMatchesDetail(state.selectedAgentDetail, turn.session_id)
          ) {
            state.selectedAgentDetail = {
              ...state.selectedAgentDetail,
              turns: upsertTurn(state.selectedAgentDetail.turns || [], turn),
            };
          }
          emit('sse:turn.started');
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
              };
            } else {
              list.push({
                id: thinkingId,
                summary: payload.summary || '思考中…',
                content: payload.delta || '',
                duration_ms: Number(payload.duration_ms) || 0,
                streaming: payload.streaming !== undefined ? Boolean(payload.streaming) : true,
              });
            }
            return { ...t, thinking: list };
          });
          state.selectedAgentDetail = { ...detail, turns };
          emit('sse:turn.thought_delta');
          return { needsResync: false };
        }

        case 'turn.tool_call':
        case 'turn.tool_call_update': {
          if (agentId && payload.active_step !== undefined) {
            updateAgentFields(state, agentId, { active_step: payload.active_step });
          }
          const detail = state.selectedAgentDetail;
          if (
            detail &&
            detail.agent_id === agentId &&
            turnSessionMatchesDetail(detail, payload.session_id)
          ) {
            const turnId = payload.turn_id || ev.turn_id;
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
          emit(`sse:${ev.type}`);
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
          emit('sse:turn.message_delta');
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
          emit('sse:turn.usage');
          return { needsResync: false };
        }

        case 'turn.completed':
        case 'turn.cancelled':
        case 'turn.error': {
          const turn = payload.turn;
          if (!agentId) return { needsResync: false };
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
          emit(`sse:${ev.type}`);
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

        default:
          return { needsResync: false };
      }
    },
  });
}
