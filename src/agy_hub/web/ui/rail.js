/**
 * Pure UI component: Left rail with MYAI `.mx-tree` collapsible Project -> Agent tree,
 * drag-and-drop project dropzone, origin/search filters, and footer Quota & Models trigger.
 * Data in via `state`, user intents out via `callbacks`. Zero network, zero localStorage.
 */

import { hasAnyBatchMcpPending } from './drawer_mcps.js';
import { DEFAULT_LOCALE, t } from './i18n.js';
import {
  ICONS,
  ORIGIN_META,
  formatCompactElapsed,
  formatCompactRelativeTime,
  formatVersionTag,
  renderCompactOriginTag,
  shortProjectName,
} from './icons.js';
import { esc } from './markdown.js';

const mountedCtx = new WeakMap();

function buildOriginFilterOptions(locale = DEFAULT_LOCALE) {
  return [
    { id: 'all', label: t('origin.all', {}, locale) },
    ...Object.entries(ORIGIN_META).map(([id, meta]) => ({
      id,
      label: t(meta.labelKey, {}, locale),
    })),
  ];
}

function getHubPillDisplay(hubStatus, meta, locale = DEFAULT_LOCALE) {
  const endpoint = String(meta?.hub_endpoint || '');
  const portMatch = endpoint.match(/:(\d+)(?:\/|$)/);
  const label = portMatch ? portMatch[1] : t('rail.hubOnline', {}, locale);
  if (hubStatus === 'error') {
    return { cls: 'hub-pill is-error mono', text: t('rail.hubOffline', {}, locale) };
  }
  if (hubStatus === 'connecting' || hubStatus === 'reconnecting') {
    return { cls: 'hub-pill is-connecting mono', text: t('rail.hubSyncing', {}, locale) };
  }
  return { cls: 'hub-pill mono', text: label };
}

function isProjectCollapsed(collapsedProjectIds, projectId) {
  if (!collapsedProjectIds) return false;
  if (collapsedProjectIds instanceof Set) return collapsedProjectIds.has(projectId);
  if (Array.isArray(collapsedProjectIds)) return collapsedProjectIds.includes(projectId);
  return false;
}

/**
 * Normalize Project objects from backend `state.projects` and synthesize fallback
 * entries only for orphan agents whose project record is not yet present.
 */
function buildProjectEntries(state) {
  const locale = state.locale ?? DEFAULT_LOCALE;
  const projects = [];
  const byId = new Map();
  const byCwd = new Map();

  for (const item of state.projects || []) {
    if (!item) continue;
    const proj =
      typeof item === 'string'
        ? {
            project_id: `cwd:${item}`,
            name: shortProjectName(item, locale),
            cwd: item,
            agent_count: 0,
            running_count: 0,
            synthetic: true,
          }
        : {
            project_id: String(item.project_id || `cwd:${item.cwd || ''}`),
            name: String(item.name || shortProjectName(item.cwd, locale)),
            cwd: String(item.cwd || ''),
            agent_count: Number(item.agent_count) || 0,
            running_count: Number(item.running_count) || 0,
            synthetic: false,
          };
    if (!proj.project_id || byId.has(proj.project_id)) continue;
    byId.set(proj.project_id, proj);
    if (proj.cwd) byCwd.set(proj.cwd, proj);
    projects.push(proj);
  }

  for (const agent of state.agents || []) {
    const pid = agent.project_id ? String(agent.project_id) : '';
    const cwd = String(agent.cwd || '').trim();
    if (pid && byId.has(pid)) continue;
    if (cwd && byCwd.has(cwd)) continue;
    const synthId = pid || `cwd:${cwd || 'unknown'}`;
    if (byId.has(synthId)) continue;
    const synth = {
      project_id: synthId,
      name: shortProjectName(cwd, locale),
      cwd,
      agent_count: 0,
      running_count: 0,
      synthetic: true,
    };
    byId.set(synthId, synth);
    if (cwd) byCwd.set(cwd, synth);
    projects.push(synth);
  }

  return projects;
}

function getAgentsForProject(proj, allAgents) {
  return allAgents.filter((agent) => {
    if (agent.project_id && !proj.synthetic) {
      return String(agent.project_id) === proj.project_id;
    }
    if (agent.project_id && proj.project_id === String(agent.project_id)) {
      return true;
    }
    return Boolean(proj.cwd) && agent.cwd === proj.cwd;
  });
}

function extractDroppedPath(dataTransfer) {
  if (!dataTransfer) return '';
  const raw =
    dataTransfer.getData('text/uri-list') || dataTransfer.getData('text/plain') || '';
  const firstLine =
    raw
      .split(/\r?\n/)
      .map((line) => line.trim())
      .find((line) => line && !line.startsWith('#')) || '';
  if (firstLine.startsWith('file://')) {
    try {
      return decodeURIComponent(firstLine.replace(/^file:\/\//, ''));
    } catch (_err) {
      return firstLine.replace(/^file:\/\//, '');
    }
  }
  if (firstLine.startsWith('/')) {
    return firstLine;
  }
  return '';
}

function mountRailShell(container, locale = DEFAULT_LOCALE) {
  container.innerHTML = `
    <div class="rail-header">
      <div class="brand-row">
        <div class="brand-id">
          <span class="brand-mark">${ICONS.layers}</span>
          <span class="brand-title truncate">Antigravity Hub</span>
        </div>
        <div class="brand-status">
          <span class="hub-pill mono" data-el="hub-pill" title="${esc(t('rail.hubTitle', {}, locale))}">
            <span class="hub-dot" aria-hidden="true"></span>
            <span data-el="hub-status-text">${esc(t('rail.hubOnline', {}, locale))}</span>
          </span>
          <button
            class="btn btn-outline btn-xs rail-locale-btn"
            data-el="locale-toggle"
            data-action="toggle-locale"
            type="button"
            title="${esc(t('rail.localeToggleTitle', {}, locale))}"
            aria-label="${esc(t('rail.localeToggleAria', {}, locale))}"
          >${esc(t('rail.localeToggle', {}, locale))}</button>
        </div>
      </div>

      <div class="brand-actions">
        <select
          class="prompt-mode-select"
          data-el="system-prompt-mode"
          aria-label="${esc(t('rail.promptModeAria', {}, locale))}"
          title="${esc(t('rail.promptModeTitle', {}, locale))}"
          disabled
        >
          <option value="" disabled hidden>${esc(t('rail.promptModeEmpty', {}, locale))}</option>
          <option value="append">${esc(t('rail.promptModeAppend', {}, locale))}</option>
          <option value="replace">${esc(t('rail.promptModeReplace', {}, locale))}</option>
        </select>
        <div class="brand-actions-right">
          <a
            class="btn btn-ghost btn-xs rail-help-link"
            data-el="help-link"
            href="/help"
            target="_blank"
            rel="noopener"
            title="${esc(t('rail.helpTitle', {}, locale))}"
          >${esc(t('rail.help', {}, locale))}</a>
          <button
            class="btn btn-outline btn-xs"
            data-action="open-presets"
            type="button"
            title="${esc(t('rail.presetsTitle', {}, locale))}"
          >
            <span data-el="presets-btn-label">${esc(t('rail.presets', {}, locale))}</span>
          </button>
        </div>
      </div>

      <div class="search-box">
        ${ICONS.search}
        <input
          class="input-control input-sm"
          data-el="search-input"
          type="search"
          placeholder="${esc(t('rail.searchPlaceholder', {}, locale))}"
          aria-label="${esc(t('rail.searchAria', {}, locale))}"
        />
      </div>

      <div class="origin-filter-row" data-el="origin-filters" role="group" aria-label="${esc(t('rail.originFilterAria', {}, locale))}"></div>
    </div>

    <div class="rail-scroll">
      <div
        id="projectDropzone"
        class="project-dropzone"
        data-el="project-dropzone"
        role="button"
        tabindex="0"
        aria-label="${esc(t('rail.dropzoneAria', {}, locale))}"
      >
        <span class="dropzone-left truncate">
          ${ICONS.folderPlus}
          <span class="truncate" data-el="dropzone-label">${esc(t('rail.dropzoneText', {}, locale))}</span>
        </span>
        <span class="dropzone-tag" data-el="dropzone-tag">${esc(t('rail.dropzoneTag', {}, locale))}</span>
      </div>

      <div class="mx-tree" data-el="project-tree" role="tree" aria-label="${esc(t('rail.treeAria', {}, locale))}"></div>
    </div>

    <div class="rail-footer" data-el="rail-footer"></div>
  `;

  let renameHandled = false;

  container.addEventListener('click', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    const { callbacks } = ctx;

    const dropzone = event.target.closest('[data-el="project-dropzone"]');
    if (dropzone) {
      callbacks.onOpenFsBrowser?.();
      return;
    }

    const btn = event.target.closest('button');
    if (!btn) return;

    if (btn.dataset.action === 'toggle-locale') {
      callbacks.onToggleLocale?.();
      return;
    }
    if (btn.dataset.action === 'open-presets') {
      callbacks.onOpenPresets?.();
      return;
    }
    if (btn.dataset.action === 'open-quota') {
      callbacks.onOpenQuota?.();
      return;
    }
    if (btn.dataset.action === 'reconnect') {
      callbacks.onReconnect?.();
      return;
    }
    if (btn.dataset.action === 'reset-filters') {
      if (callbacks.onResetFilters) {
        callbacks.onResetFilters();
      } else {
        callbacks.onFilterOrigin?.('all');
        callbacks.onSearchChange?.('');
      }
      return;
    }
    if (btn.dataset.originFilter) {
      callbacks.onFilterOrigin?.(btn.dataset.originFilter);
      return;
    }
    if (btn.dataset.addAgentProject) {
      event.stopPropagation();
      callbacks.onOpenCreateInProject?.(
        btn.dataset.addAgentProject,
        btn.dataset.projectCwd || '',
        btn.dataset.projectName || '',
      );
      return;
    }
    if (btn.dataset.renameProject) {
      event.stopPropagation();
      renameHandled = false;
      callbacks.onStartRenameProject?.(btn.dataset.renameProject);
      return;
    }
    if (btn.dataset.deleteProject) {
      event.stopPropagation();
      callbacks.onDeleteProject?.(btn.dataset.deleteProject);
      return;
    }
    // MYAI rule: clicking a project row triggers ONLY expand/collapse!
    if (btn.dataset.toggleProject) {
      callbacks.onToggleProjectCollapse?.(btn.dataset.toggleProject);
      return;
    }
    if (btn.dataset.selectAgent) {
      callbacks.onSelectAgent?.(btn.dataset.selectAgent);
    }
  });

  container.addEventListener('keydown', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    const { callbacks } = ctx;

    if (event.target.dataset?.el === 'project-dropzone') {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        callbacks.onOpenFsBrowser?.();
      }
      return;
    }

    if (event.target.dataset?.el === 'inline-rename-input') {
      const pid = event.target.dataset.renameProjectId;
      if (event.key === 'Enter') {
        event.preventDefault();
        renameHandled = true;
        callbacks.onCommitRenameProject?.(pid, event.target.value);
      } else if (event.key === 'Escape') {
        event.preventDefault();
        renameHandled = true;
        callbacks.onCancelRenameProject?.();
      }
    }
  });

  container.addEventListener('focusout', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    if (event.target.dataset?.el === 'inline-rename-input') {
      if (renameHandled) {
        renameHandled = false;
        return;
      }
      const pid = event.target.dataset.renameProjectId;
      ctx.callbacks.onCommitRenameProject?.(pid, event.target.value);
    }
  });

  const promptModeSelect = container.querySelector('[data-el="system-prompt-mode"]');
  if (promptModeSelect) {
    promptModeSelect.addEventListener('change', (event) => {
      const ctx = mountedCtx.get(container);
      ctx?.callbacks.onSystemPromptModeChange?.(event.target.value);
    });
  }

  const searchInput = container.querySelector('[data-el="search-input"]');
  searchInput.addEventListener('input', (event) => {
    const ctx = mountedCtx.get(container);
    ctx?.callbacks.onSearchChange?.(event.target.value);
  });

  const dropzoneEl = container.querySelector('[data-el="project-dropzone"]');
  if (dropzoneEl) {
    dropzoneEl.addEventListener('dragover', (event) => {
      event.preventDefault();
      dropzoneEl.classList.add('is-dragover');
    });
    dropzoneEl.addEventListener('dragleave', () => {
      dropzoneEl.classList.remove('is-dragover');
    });
    dropzoneEl.addEventListener('drop', (event) => {
      event.preventDefault();
      event.stopPropagation();
      dropzoneEl.classList.remove('is-dragover');
      const ctx = mountedCtx.get(container);
      if (!ctx) return;
      const droppedPath = extractDroppedPath(event.dataTransfer);
      if (droppedPath) {
        ctx.callbacks.onDropProjectPath?.(droppedPath);
      } else {
        ctx.callbacks.onOpenFsBrowser?.();
      }
    });
  }
}

function renderLoadingTree() {
  return `
    <div class="stack-col-sm skel-tree-wrap">
      <div class="skel skel-tree-proj"></div>
      <div class="skel skel-tree-agent"></div>
      <div class="skel skel-tree-agent skel-tree-agent-short"></div>
      <div class="skel skel-tree-proj"></div>
      <div class="skel skel-tree-agent"></div>
    </div>
  `;
}

function renderProjectTreeHtml(state) {
  if (state.loading) {
    return renderLoadingTree();
  }

  const locale = state.locale ?? DEFAULT_LOCALE;
  const allAgents = state.agents || [];
  const projects = buildProjectEntries(state);

  if (state.error && projects.length === 0 && allAgents.length === 0) {
    return `
      <div class="rail-empty-note" role="alert">
        <span>${esc(t('rail.loadErrorTitle', {}, locale))}</span>
        <span class="field-hint">${esc(state.error.message || t('rail.loadErrorFallback', {}, locale))}</span>
        <button class="btn btn-outline btn-xs" data-action="reconnect" type="button">
          ${ICONS.refresh}<span>${esc(t('common.retry', {}, locale))}</span>
        </button>
      </div>
    `;
  }

  if (projects.length === 0 && allAgents.length === 0) {
    return `
      <div class="rail-empty-note">
        <span>${esc(t('rail.emptyProjects', {}, locale))}</span>
      </div>
    `;
  }

  const originFilter = state.filters?.origin || 'all';
  const query = String(state.filters?.search || '').trim().toLowerCase();
  const hasFilter = originFilter !== 'all' || Boolean(query);

  const selectedAgent = allAgents.find((a) => a.agent_id === state.selectedAgentId) || null;
  const activeProjId = selectedAgent?.project_id ? String(selectedAgent.project_id) : '';
  const activeCwd = selectedAgent?.cwd || '';

  const nodesHtml = projects
    .map((proj) => {
      const projAgents = getAgentsForProject(proj, allAgents);
      const filteredAgents = projAgents.filter((agent) => {
        if (originFilter !== 'all' && agent.created_by !== originFilter) return false;
        if (!query) return true;
        return (
          proj.name.toLowerCase().includes(query) ||
          proj.cwd.toLowerCase().includes(query) ||
          String(agent.name || '').toLowerCase().includes(query) ||
          String(agent.agent_id || '').toLowerCase().includes(query) ||
          String(agent.model || '').toLowerCase().includes(query)
        );
      });

      const projMatchesSearch =
        !query ||
        proj.name.toLowerCase().includes(query) ||
        proj.cwd.toLowerCase().includes(query);

      if (query && !projMatchesSearch && filteredAgents.length === 0) {
        return '';
      }
      if (originFilter !== 'all' && filteredAgents.length === 0) {
        return '';
      }

      const isExpanded = !isProjectCollapsed(state.collapsedProjectIds, proj.project_id);
      const isRenaming = state.renamingProjectId === proj.project_id;
      const isCurrentProject =
        (activeProjId && proj.project_id === activeProjId) ||
        (!activeProjId && activeCwd && proj.cwd === activeCwd);

      const runningCount = projAgents.filter((a) => a.status === 'running').length;
      const totalCount = projAgents.length;

      const trailHtml =
        runningCount > 0
          ? `<span class="proj-trail"><span class="proj-trail-run mono">${esc(t('rail.runningCount', { count: runningCount }, locale))}</span></span>`
          : `<span class="proj-trail mono">${totalCount}</span>`;

      const addAgentTitle = t('rail.addAgentTitle', {}, locale);
      const addAgentAria = t('rail.addAgentAria', {}, locale);
      const renameTitle = t('rail.renameProjectTitle', {}, locale);
      const renameAria = t('rail.renameProjectAria', {}, locale);
      const deleteEmptyLabel = t('rail.deleteEmptyProject', {}, locale);

      const opsHtml = proj.synthetic
        ? `
          <div class="proj-ops">
            <button
              type="button"
              class="proj-op-btn"
              data-add-agent-project="${esc(proj.project_id)}"
              data-project-cwd="${esc(proj.cwd)}"
              data-project-name="${esc(proj.name)}"
              title="${esc(addAgentTitle)}"
              aria-label="${esc(addAgentAria)}"
            >${ICONS.plus}</button>
          </div>
        `
        : `
          <div class="proj-ops">
            <button
              type="button"
              class="proj-op-btn"
              data-add-agent-project="${esc(proj.project_id)}"
              data-project-cwd="${esc(proj.cwd)}"
              data-project-name="${esc(proj.name)}"
              title="${esc(addAgentTitle)}"
              aria-label="${esc(addAgentAria)}"
            >${ICONS.plus}</button>
            <button
              type="button"
              class="proj-op-btn"
              data-rename-project="${esc(proj.project_id)}"
              title="${esc(renameTitle)}"
              aria-label="${esc(renameAria)}"
            >${ICONS.edit}</button>
            ${
              totalCount === 0
                ? `<button
                    type="button"
                    class="proj-op-btn is-danger"
                    data-delete-project="${esc(proj.project_id)}"
                    title="${esc(deleteEmptyLabel)}"
                    aria-label="${esc(deleteEmptyLabel)}"
                  >${ICONS.trash}</button>`
                : ''
            }
          </div>
        `;

      const childrenHtml = isExpanded
        ? `
          <div class="tree-children" role="group" data-project-children="${esc(proj.project_id)}">
            ${
              filteredAgents.length === 0
                ? `<div class="tree-children-empty">
                    <span>${esc(totalCount === 0 ? t('rail.noAgents', {}, locale) : t('rail.noMatchingAgents', {}, locale))}</span>
                    <button
                      type="button"
                      class="tree-empty-add"
                      data-add-agent-project="${esc(proj.project_id)}"
                      data-project-cwd="${esc(proj.cwd)}"
                      data-project-name="${esc(proj.name)}"
                    >${esc(t('rail.addShort', {}, locale))}</button>
                  </div>`
                : filteredAgents
                    .map((agent) => {
                      const isActive = state.selectedAgentId === agent.agent_id;
                      const isRunning = agent.status === 'running';
                      const isError = agent.status === 'error';
                      const initial = String(agent.name || '?').slice(0, 1);
                      const timeText = isRunning
                        ? formatCompactElapsed(agent.elapsed_ms)
                        : formatCompactRelativeTime(
                            agent.last_activity_at || agent.created_at,
                            locale,
                          );

                      return `
                        <button
                          type="button"
                          class="tree-agent-row ${isActive ? 'active' : ''} ${isRunning ? 'is-running' : ''}"
                          role="treeitem"
                          aria-level="2"
                          aria-selected="${isActive ? 'true' : 'false'}"
                          data-select-agent="${esc(agent.agent_id)}"
                          title="${esc(agent.name)} · ${esc(agent.model)}"
                        >
                          <span class="tree-agent-ava" aria-hidden="true">${esc(initial)}</span>
                          <span class="tree-agent-name">${esc(agent.name)}</span>
                          ${renderCompactOriginTag(agent.created_by, locale)}
                          <span class="tree-agent-time ${isRunning ? 'is-run' : ''} ${isError ? 'is-err' : ''}">${esc(timeText)}</span>
                        </button>
                      `;
                    })
                    .join('')
            }
          </div>
        `
        : '';

      return `
        <div class="tree-project-node" data-project-node="${esc(proj.project_id)}">
          <div
            class="tree-project-row ${isCurrentProject ? 'is-current-project' : ''} ${isRenaming ? 'is-renaming' : ''}"
            role="treeitem"
            aria-level="1"
            aria-expanded="${isExpanded ? 'true' : 'false'}"
            data-project-row="${esc(proj.project_id)}"
          >
            <button
              type="button"
              class="tree-twisty"
              data-toggle-project="${esc(proj.project_id)}"
              aria-label="${esc(isExpanded ? t('rail.collapseProject', {}, locale) : t('rail.expandProject', {}, locale))}"
            >${isExpanded ? ICONS.chevronDown : ICONS.chevronRight}</button>

            ${
              isRenaming
                ? `<div class="tree-rename-wrap">
                    <span class="tree-folder-ico" aria-hidden="true">${isExpanded ? ICONS.folderOpen : ICONS.folder}</span>
                    <input
                      class="tree-rename-input"
                      data-el="inline-rename-input"
                      data-rename-project-id="${esc(proj.project_id)}"
                      type="text"
                      value="${esc(proj.name)}"
                      aria-label="${esc(t('rail.editProjectNameAria', {}, locale))}"
                    />
                  </div>`
                : `<button
                    type="button"
                    class="tree-project-toggle"
                    data-toggle-project="${esc(proj.project_id)}"
                    title="${esc(proj.name)} — ${esc(proj.cwd)}"
                  >
                    <span class="tree-folder-ico" aria-hidden="true">${isExpanded ? ICONS.folderOpen : ICONS.folder}</span>
                    <span class="tree-project-name">${esc(proj.name)}</span>
                  </button>`
            }

            ${trailHtml}
            ${opsHtml}
          </div>
          ${childrenHtml}
        </div>
      `;
    })
    .filter(Boolean)
    .join('');

  if (!nodesHtml) {
    return `
      <div class="rail-empty-note">
        <span>${esc(t('rail.noMatches', {}, locale))}</span>
        ${
          hasFilter
            ? `<button class="btn btn-ghost btn-xs" data-action="reset-filters" type="button">${esc(t('rail.resetFilters', {}, locale))}</button>`
            : ''
        }
      </div>
    `;
  }

  return nodesHtml;
}

function resolveRailMcpSignals(state) {
  const mcpsRuntime = state.mcpsRuntime || null;
  const data = mcpsRuntime?.data || null;
  const items = Array.isArray(data?.items) ? data.items : [];
  const total = Number(data?.total ?? items.length) || 0;

  const singleByAgent = state.mcpPending?.singleByAgent || null;
  const singlePending = Boolean(
    singleByAgent &&
      Object.values(singleByAgent).some((entry) => {
        if (!entry) return false;
        if (entry.wholeAgent) return true;
        if (entry.names instanceof Set) return entry.names.size > 0;
        if (Array.isArray(entry.names)) return entry.names.length > 0;
        if (entry.names && typeof entry.names === 'object') {
          return Object.values(entry.names).some(Boolean);
        }
        return false;
      }),
  );

  const reconnecting =
    hasAnyBatchMcpPending(state.mcpPending) ||
    singlePending ||
    items.some(
      (g) =>
        Array.isArray(g?.agents) &&
        g.agents.some((a) => a && a.connection_state === 'reconnecting'),
    );

  const hasGroupError = items.some(
    (g) =>
      Number(g?.error_count) > 0 ||
      (Array.isArray(g?.last_batch_result?.failed) && g.last_batch_result.failed.length > 0),
  );
  const hasError =
    Boolean(mcpsRuntime?.error) || Boolean(mcpsRuntime?.actionError) || hasGroupError;

  return { total, reconnecting, hasError };
}

function resolveRailRuntimeDisplay(state, mcpSignals, locale = DEFAULT_LOCALE) {
  const runtimeState = state.runtime || null;
  const rt = runtimeState?.data || null;
  const diskVersion = rt?.disk_version || state.meta?.agy_version || '';
  const verTag = formatVersionTag(diskVersion);
  const verLabel = verTag
    ? `agy ${verTag}`
    : runtimeState?.loading
      ? t('rail.cliVerChecking', {}, locale)
      : 'agy CLI';
  const verTitle = verTag
    ? t('rail.cliVerTitle', { ver: verTag }, locale)
    : t('rail.cliVerTitleDefault', {}, locale);

  const updateStatus = runtimeState?.updating ? 'updating' : rt?.update_status || 'idle';
  const outdatedCount = Number(rt?.outdated_count) || 0;
  const hasAgyError =
    updateStatus === 'error' || Boolean(rt?.update_error) || Boolean(runtimeState?.error);

  // 7-level priority (Master Plan §4.2):
  // 1. agy updating -> 2. agy update_error -> 3. agy outdated>0 ->
  // 4. MCP reconnecting -> 5. MCP error/failed -> 6. agy up_to_date/updated -> 7. agy idle
  if (updateStatus === 'updating') {
    return {
      verLabel,
      verTitle,
      badgeCls: 'is-updating',
      badgeIcon: '<span class="pulse-dot" aria-hidden="true"></span>',
      badgeText: t('rail.cliUpdating', {}, locale),
      triggerCls: '',
    };
  }
  if (hasAgyError) {
    return {
      verLabel,
      verTitle,
      badgeCls: 'is-error',
      badgeIcon: ICONS.alert,
      badgeText: t('rail.cliUpdateFailed', {}, locale),
      triggerCls: 'has-error',
    };
  }
  if (outdatedCount > 0) {
    return {
      verLabel,
      verTitle,
      badgeCls: 'is-stale',
      badgeIcon: ICONS.alert,
      badgeText: t('rail.cliOutdated', { count: outdatedCount }, locale),
      triggerCls: 'has-alert',
    };
  }
  if (mcpSignals?.reconnecting) {
    return {
      verLabel,
      verTitle,
      badgeCls: 'is-updating',
      badgeIcon: '<span class="pulse-dot" aria-hidden="true"></span>',
      badgeText: t('rail.cliMcpSyncing', {}, locale),
      triggerCls: '',
    };
  }
  if (mcpSignals?.hasError) {
    return {
      verLabel,
      verTitle,
      badgeCls: 'is-error',
      badgeIcon: ICONS.alert,
      badgeText: t('rail.cliMcpError', {}, locale),
      triggerCls: 'has-error',
    };
  }
  if (updateStatus === 'up_to_date' || updateStatus === 'updated') {
    return {
      verLabel,
      verTitle,
      badgeCls: 'is-latest',
      badgeIcon: ICONS.check,
      badgeText: t('rail.cliUpToDate', {}, locale),
      triggerCls: '',
    };
  }
  if (runtimeState?.loading && !rt) {
    return {
      verLabel,
      verTitle,
      badgeCls: '',
      badgeIcon: '',
      badgeText: t('rail.cliChecking', {}, locale),
      triggerCls: '',
    };
  }
  if (updateStatus === 'idle') {
    return {
      verLabel,
      verTitle,
      badgeCls: '',
      badgeIcon: ICONS.check,
      badgeText: t('rail.cliReady', {}, locale),
      triggerCls: '',
    };
  }
  return {
    verLabel,
    verTitle,
    badgeCls: '',
    badgeIcon: '',
    badgeText: String(updateStatus),
    triggerCls: '',
  };
}

function renderRailFooterHtml(state) {
  const locale = state.locale ?? DEFAULT_LOCALE;
  const modelsCount =
    state.modelsCatalog?.data?.models?.length ?? state.meta?.models?.length ?? 0;
  const usageData = state.usage?.data || null;
  const buckets = Array.isArray(usageData?.buckets) ? usageData.buckets.slice(0, 2) : [];
  const mcpSignals = resolveRailMcpSignals(state);
  const runtimeDisplay = resolveRailRuntimeDisplay(state, mcpSignals, locale);
  const mcpPrefix = mcpSignals.total > 0 ? `${mcpSignals.total} MCP · ` : '';
  const countLabel =
    modelsCount > 0
      ? t('rail.footerCountModels', { mcpPrefix, count: modelsCount }, locale)
      : mcpSignals.total > 0
        ? t('rail.footerCountMcpOnly', { count: mcpSignals.total }, locale)
        : t('rail.footerView', {}, locale);

  let miniBarsHtml = '';
  if (buckets.length > 0) {
    miniBarsHtml = `
      <div class="quota-mini-bars">
        ${buckets
          .map((bucket) => {
            const w5 = bucket.window_5h;
            const pct = w5 ? Math.max(0, Math.min(100, Number(w5.remaining_pct) || 0)) : 0;
            const depleted = Boolean(w5 && (w5.depleted || pct === 0));
            const fillCls = depleted ? 'is-danger' : pct < 25 ? 'is-warn' : '';
            const label = bucket.short_label || bucket.group;
            return `
              <div class="quota-mini-item">
                <div class="quota-mini-label">
                  <span class="truncate">${esc(label)}</span>
                  <span class="mono ${depleted ? 'is-depleted' : ''}">${w5 ? `${pct}%` : '—'}</span>
                </div>
                <div class="quota-track">
                  <div class="quota-fill ${fillCls}" style="width:${w5 ? (depleted ? 4 : pct) : 0}%"></div>
                </div>
              </div>
            `;
          })
          .join('')}
      </div>
    `;
  } else if (state.usage?.loading) {
    miniBarsHtml = `<div class="quota-mini-hint">${esc(t('rail.usageLoading', {}, locale))}</div>`;
  } else if (state.usage?.error) {
    miniBarsHtml = `<div class="quota-mini-hint is-err truncate">${esc(state.usage.error.message || t('rail.usageErrorFallback', {}, locale))}</div>`;
  } else {
    miniBarsHtml = `<div class="quota-mini-hint">${esc(t('rail.usageHint', {}, locale))}</div>`;
  }

  return `
    <button
      id="btnOpenQuota"
      class="quota-trigger ${runtimeDisplay.triggerCls}"
      data-action="open-quota"
      type="button"
      aria-label="${esc(t('rail.openQuotaAria', {}, locale))}"
    >
      <div class="quota-trigger-top">
        <span class="quota-trigger-title truncate">
          ${ICONS.barChart}
          <span class="truncate">${esc(t('rail.runtimeQuotaTitle', {}, locale))}</span>
        </span>
        <span class="quota-trigger-count mono">${esc(countLabel)}</span>
      </div>
      <div class="rail-cli-row" data-el="rail-cli-row">
        <span class="rail-cli-ver mono truncate" data-el="rail-cli-ver" title="${esc(runtimeDisplay.verTitle)}">
          ${ICONS.terminal}
          <span class="truncate">${esc(runtimeDisplay.verLabel)}</span>
        </span>
        <span class="rail-cli-badge ${runtimeDisplay.badgeCls}" data-el="rail-cli-badge">
          ${runtimeDisplay.badgeIcon}
          <span>${esc(runtimeDisplay.badgeText)}</span>
        </span>
      </div>
      ${miniBarsHtml}
    </button>

    ${
      state.hubStatus === 'error'
        ? `
      <div class="rail-reconnect-row">
        <span class="field-hint truncate">${esc(t('rail.streamDisconnected', {}, locale))}</span>
        <button class="btn btn-outline btn-xs" data-action="reconnect" type="button">
          ${ICONS.refresh}<span>${esc(t('rail.reconnect', {}, locale))}</span>
        </button>
      </div>
    `
        : ''
    }
  `;
}

function patchRailShellLabels(container, locale = DEFAULT_LOCALE) {
  const hubPill = container.querySelector('[data-el="hub-pill"]');
  if (hubPill) {
    const hubTitle = t('rail.hubTitle', {}, locale);
    if (hubPill.title !== hubTitle) hubPill.title = hubTitle;
  }

  const localeBtn = container.querySelector('[data-el="locale-toggle"]');
  if (localeBtn) {
    const text = t('rail.localeToggle', {}, locale);
    const title = t('rail.localeToggleTitle', {}, locale);
    const aria = t('rail.localeToggleAria', {}, locale);
    if (localeBtn.textContent !== text) localeBtn.textContent = text;
    if (localeBtn.title !== title) localeBtn.title = title;
    if (localeBtn.getAttribute('aria-label') !== aria) localeBtn.setAttribute('aria-label', aria);
  }

  const promptModeSelect = container.querySelector('[data-el="system-prompt-mode"]');
  if (promptModeSelect) {
    const aria = t('rail.promptModeAria', {}, locale);
    const title = t('rail.promptModeTitle', {}, locale);
    if (promptModeSelect.getAttribute('aria-label') !== aria) {
      promptModeSelect.setAttribute('aria-label', aria);
    }
    if (promptModeSelect.title !== title) promptModeSelect.title = title;
    const optEmpty = promptModeSelect.querySelector('option[value=""]');
    const optAppend = promptModeSelect.querySelector('option[value="append"]');
    const optReplace = promptModeSelect.querySelector('option[value="replace"]');
    if (optEmpty) {
      const lbl = t('rail.promptModeEmpty', {}, locale);
      if (optEmpty.textContent !== lbl) optEmpty.textContent = lbl;
    }
    if (optAppend) {
      const lbl = t('rail.promptModeAppend', {}, locale);
      if (optAppend.textContent !== lbl) optAppend.textContent = lbl;
    }
    if (optReplace) {
      const lbl = t('rail.promptModeReplace', {}, locale);
      if (optReplace.textContent !== lbl) optReplace.textContent = lbl;
    }
  }

  const helpLink = container.querySelector('[data-el="help-link"]');
  if (helpLink) {
    const text = t('rail.help', {}, locale);
    const title = t('rail.helpTitle', {}, locale);
    if (helpLink.textContent !== text) helpLink.textContent = text;
    if (helpLink.title !== title) helpLink.title = title;
  }

  const presetsBtn = container.querySelector('[data-action="open-presets"]');
  if (presetsBtn) {
    const title = t('rail.presetsTitle', {}, locale);
    if (presetsBtn.title !== title) presetsBtn.title = title;
    const presetsLabel = presetsBtn.querySelector('[data-el="presets-btn-label"]') || presetsBtn.querySelector('span');
    if (presetsLabel) {
      const text = t('rail.presets', {}, locale);
      if (presetsLabel.textContent !== text) presetsLabel.textContent = text;
    }
  }

  const searchInput = container.querySelector('[data-el="search-input"]');
  if (searchInput) {
    const placeholder = t('rail.searchPlaceholder', {}, locale);
    const aria = t('rail.searchAria', {}, locale);
    if (searchInput.placeholder !== placeholder) searchInput.placeholder = placeholder;
    if (searchInput.getAttribute('aria-label') !== aria) searchInput.setAttribute('aria-label', aria);
  }

  const originWrap = container.querySelector('[data-el="origin-filters"]');
  if (originWrap) {
    const aria = t('rail.originFilterAria', {}, locale);
    if (originWrap.getAttribute('aria-label') !== aria) originWrap.setAttribute('aria-label', aria);
  }

  const dropzone = container.querySelector('[data-el="project-dropzone"]');
  if (dropzone) {
    const aria = t('rail.dropzoneAria', {}, locale);
    if (dropzone.getAttribute('aria-label') !== aria) dropzone.setAttribute('aria-label', aria);
    const dropLabel = dropzone.querySelector('[data-el="dropzone-label"]');
    if (dropLabel) {
      const text = t('rail.dropzoneText', {}, locale);
      if (dropLabel.textContent !== text) dropLabel.textContent = text;
    }
    const dropTag = dropzone.querySelector('[data-el="dropzone-tag"]');
    if (dropTag) {
      const text = t('rail.dropzoneTag', {}, locale);
      if (dropTag.textContent !== text) dropTag.textContent = text;
    }
  }

  const treeEl = container.querySelector('[data-el="project-tree"]');
  if (treeEl) {
    const aria = t('rail.treeAria', {}, locale);
    if (treeEl.getAttribute('aria-label') !== aria) treeEl.setAttribute('aria-label', aria);
  }
}

export function renderRail(container, state, callbacks = {}) {
  if (!container) return;
  const locale = state.locale ?? DEFAULT_LOCALE;

  if (!mountedCtx.has(container)) {
    mountRailShell(container, locale);
  }
  const prevFooterHtml = mountedCtx.get(container)?.footerHtml ?? null;
  const nextCtx = { state, callbacks, footerHtml: prevFooterHtml };
  mountedCtx.set(container, nextCtx);

  container.classList.toggle('mobile-open', Boolean(state.mobileOpen));

  // Patch all static shell labels in-place (preserves search-input focus & IME)
  patchRailShellLabels(container, locale);

  // Hub status pill
  const hubInfo = getHubPillDisplay(state.hubStatus, state.meta, locale);
  const hubPill = container.querySelector('[data-el="hub-pill"]');
  const hubText = container.querySelector('[data-el="hub-status-text"]');
  if (hubPill) hubPill.className = hubInfo.cls;
  if (hubText) hubText.textContent = hubInfo.text;

  // Global system prompt mode select (append / replace)
  const promptModeSelect = container.querySelector('[data-el="system-prompt-mode"]');
  if (promptModeSelect) {
    const mode =
      state.systemPromptMode === 'append' || state.systemPromptMode === 'replace'
        ? state.systemPromptMode
        : '';
    promptModeSelect.value = mode;
    promptModeSelect.disabled = !state.settingsEditable;
    promptModeSelect.classList.toggle('is-replace', mode === 'replace');
  }

  // Keep search input synced without disturbing focus
  const searchInput = container.querySelector('[data-el="search-input"]');
  const desiredSearch = String(state.filters?.search || '');
  if (searchInput && document.activeElement !== searchInput && searchInput.value !== desiredSearch) {
    searchInput.value = desiredSearch;
  }

  // Origin filter pills
  const originWrap = container.querySelector('[data-el="origin-filters"]');
  if (originWrap) {
    const activeOrigin = state.filters?.origin || 'all';
    const originOptions = buildOriginFilterOptions(locale);
    originWrap.innerHTML = originOptions
      .map(
        (opt) => `
        <button
          class="filter-pill ${activeOrigin === opt.id ? 'active' : ''}"
          data-origin-filter="${esc(opt.id)}"
          aria-pressed="${activeOrigin === opt.id ? 'true' : 'false'}"
          type="button"
        >${esc(opt.label)}</button>
      `,
      )
      .join('');
  }

  // Collapsible MYAI Project -> Agent tree
  const treeEl = container.querySelector('[data-el="project-tree"]');
  if (treeEl) {
    treeEl.innerHTML = renderProjectTreeHtml(state);
    if (state.renamingProjectId) {
      const renameInput = treeEl.querySelector('[data-el="inline-rename-input"]');
      if (renameInput && document.activeElement !== renameInput) {
        renameInput.focus();
        renameInput.select();
      }
    }
  }

  // Footer: live Quota & Models summary trigger
  // Skip rewriting unchanged footer HTML so unrelated rail re-renders (e.g. settings/SSE) never detach #btnOpenQuota.
  const footerEl = container.querySelector('[data-el="rail-footer"]');
  if (footerEl) {
    const nextFooterHtml = renderRailFooterHtml(state);
    if (prevFooterHtml !== nextFooterHtml) {
      footerEl.innerHTML = nextFooterHtml;
      nextCtx.footerHtml = nextFooterHtml;
    }
  }
}
