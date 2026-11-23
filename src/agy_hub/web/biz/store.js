/**
 * Centralized frontend state store for Antigravity Agent Hub.
 * Holds authoritative snapshots from REST + incremental live mutations from SSE.
 * Never recomputes backend business rules.
 */

function mergeProjects(existingProjects, agents, knownProjects) {
  const seen = new Set();
  const ordered = [];
  const add = (dir) => {
    const cleaned = String(dir || '').trim();
    if (!cleaned || seen.has(cleaned)) return;
    seen.add(cleaned);
    ordered.push(cleaned);
  };
  for (const agent of agents || []) add(agent.cwd);
  for (const dir of existingProjects || []) add(dir);
  for (const dir of knownProjects || []) add(dir);
  return ordered;
}

function sortAgentsByActivity(agents) {
  return [...agents].sort((a, b) => {
    const ta = String(a.last_activity_at || a.created_at || '');
    const tb = String(b.last_activity_at || b.created_at || '');
    if (ta === tb) return String(a.agent_id || '').localeCompare(String(b.agent_id || ''));
    return tb.localeCompare(ta);
  });
}

function upsertAgentSummary(agents, summary) {
  if (!summary || !summary.agent_id) return agents;
  const idx = agents.findIndex((a) => a.agent_id === summary.agent_id);
  const next = idx >= 0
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

export function createStore() {
  const listeners = new Set();

  const state = {
    meta: null,
    agents: [],
    projects: [],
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
    filters: {
      cwd: 'ALL',
      origin: 'all',
      search: '',
    },
    drawer: null,
    draftsByAgent: {},
    composerOptions: {
      interrupt: true,
      wait: false,
    },
    composerSending: false,
    composerError: null,
    latestWaitByAgent: {},
    loading: true,
    detailLoading: false,
    hubStatus: 'connecting',
    error: null,
    mobileRailOpen: false,
    expandedTraceIds: new Set(),
    collapsedTraceIds: new Set(),
    toast: null,
  };

  let toastSeq = 0;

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
        agents: state.agents,
        projects: state.projects,
        selectedAgentId: state.selectedAgentId,
        filters: state.filters,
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
      return {
        hubStatus: state.hubStatus,
        meta: state.meta,
        agents: state.agents,
        selectedAgent: activeDetail,
        loading: state.loading,
        detailLoading: state.detailLoading,
        error: state.error,
        composer: {
          draft: activeId ? state.draftsByAgent[activeId] || '' : '',
          interrupt: state.composerOptions.interrupt,
          wait: state.composerOptions.wait,
          sending: state.composerSending,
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

    applySnapshot({ meta, agentList, presetList, preserveSelection = true }) {
      if (meta) {
        state.meta = meta;
      }
      if (agentList) {
        state.agents = sortAgentsByActivity(agentList.items || []);
        state.projects = mergeProjects(
          agentList.projects,
          state.agents,
          state.meta?.known_projects,
        );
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
      state.projects = mergeProjects(state.projects, state.agents, state.meta?.known_projects);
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

    setMobileRailOpen(open) {
      state.mobileRailOpen = Boolean(open);
      emit('mobile-rail');
    },

    setDraft(agentId, text) {
      if (!agentId) return;
      state.draftsByAgent[agentId] = String(text ?? '');
      // No full DOM re-render needed while typing into textarea.
    },

    clearDraft(agentId) {
      if (!agentId) return;
      state.draftsByAgent[agentId] = '';
      emit('clear-draft');
    },

    setComposerOptions(patch) {
      state.composerOptions = { ...state.composerOptions, ...patch };
      emit('composer-options');
    },

    setComposerSending(sending) {
      state.composerSending = Boolean(sending);
      emit('composer-sending');
    },

    setComposerError(error) {
      state.composerError = error ? { code: error.code, message: error.message } : null;
      emit('composer-error');
    },

    recordDispatchedTurn(agentId, sendResponse) {
      if (!sendResponse || !sendResponse.turn) return;
      const turn = sendResponse.turn;
      if (sendResponse.wait_command) {
        state.latestWaitByAgent[agentId] = sendResponse.wait_command;
      }
      if (state.selectedAgentDetail && state.selectedAgentDetail.agent_id === agentId) {
        state.selectedAgentDetail = {
          ...state.selectedAgentDetail,
          turns: upsertTurn(state.selectedAgentDetail.turns || [], turn),
        };
      }
      emit('dispatched-turn');
    },

    toggleThinking(turnId, thinkingId) {
      const key = `th:${turnId}:${thinkingId}`;
      const turn = state.selectedAgentDetail?.turns?.find((t) => t.turn_id === turnId);
      const block = turn?.thinking?.find((b) => b.id === thinkingId);
      const defaultOpen = Boolean(block?.streaming);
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
        // Mutate form in place when skipping re-render so mounted drawer context
        // stays single-source without breaking input focus or IME composition.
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

    showToast(message) {
      toastSeq += 1;
      state.toast = { id: toastSeq, message: String(message || '') };
      emit('toast');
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

        case 'agent.created': {
          const created = payload.agent;
          if (!created) return { needsResync: false };
          state.agents = upsertAgentSummary(state.agents, created);
          state.projects = mergeProjects(state.projects, state.agents, state.meta?.known_projects);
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
          state.projects = mergeProjects(state.projects, state.agents, state.meta?.known_projects);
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
            (state.drawer.type === 'inspector' || state.drawer.type === 'edit') &&
            state.drawer.agentId === deletedId
          ) {
            state.drawer = null;
          }
          emit('sse:agent.deleted');
          return { needsResync: false, selectionChanged, nextSelectedId };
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
          });
          if (state.selectedAgentDetail && state.selectedAgentDetail.agent_id === agentId) {
            state.selectedAgentDetail = {
              ...state.selectedAgentDetail,
              turns: upsertTurn(state.selectedAgentDetail.turns || [], turn),
            };
          }
          emit('sse:turn.started');
          return { needsResync: false };
        }

        case 'turn.thought_delta': {
          if (!state.selectedAgentDetail || state.selectedAgentDetail.agent_id !== agentId) {
            return { needsResync: false };
          }
          const turnId = payload.turn_id || ev.turn_id;
          const thinkingId = payload.thinking_id;
          if (!turnId || !thinkingId) return { needsResync: false };

          const turns = (state.selectedAgentDetail.turns || []).map((t) => {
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
          state.selectedAgentDetail = { ...state.selectedAgentDetail, turns };
          emit('sse:turn.thought_delta');
          return { needsResync: false };
        }

        case 'turn.tool_call':
        case 'turn.tool_call_update': {
          if (agentId && payload.active_step !== undefined) {
            updateAgentFields(state, agentId, { active_step: payload.active_step });
          }
          if (state.selectedAgentDetail && state.selectedAgentDetail.agent_id === agentId) {
            const turnId = payload.turn_id || ev.turn_id;
            const call = payload.tool_call;
            if (turnId && call && call.id) {
              const turns = (state.selectedAgentDetail.turns || []).map((t) => {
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
              state.selectedAgentDetail = { ...state.selectedAgentDetail, turns };
            }
          }
          emit(`sse:${ev.type}`);
          return { needsResync: false };
        }

        case 'turn.message_delta': {
          if (!state.selectedAgentDetail || state.selectedAgentDetail.agent_id !== agentId) {
            return { needsResync: false };
          }
          const turnId = payload.turn_id || ev.turn_id;
          const delta = payload.delta || '';
          if (!turnId || !delta) return { needsResync: false };
          const turns = (state.selectedAgentDetail.turns || []).map((t) =>
            t.turn_id === turnId
              ? { ...t, assistant_markdown: `${t.assistant_markdown || ''}${delta}` }
              : t,
          );
          state.selectedAgentDetail = { ...state.selectedAgentDetail, turns };
          emit('sse:turn.message_delta');
          return { needsResync: false };
        }

        case 'turn.usage': {
          if (agentId && payload.token_usage) {
            updateAgentFields(state, agentId, { token_usage: payload.token_usage });
          }
          if (
            state.selectedAgentDetail &&
            state.selectedAgentDetail.agent_id === agentId &&
            payload.token_delta
          ) {
            const turnId = payload.turn_id || ev.turn_id;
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
          if (turn && state.selectedAgentDetail && state.selectedAgentDetail.agent_id === agentId) {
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
