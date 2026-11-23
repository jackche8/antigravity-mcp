/**
 * Pure UI component: Left project/agent rail.
 * Data in via `state`, user intents out via `callbacks`. No network or stream code.
 */

import {
  ICONS,
  ORIGIN_META,
  formatDurationMs,
  formatRelativeTime,
  renderOriginBadge,
  renderStatusBadge,
  shortProjectName,
} from './icons.js';
import { esc } from './markdown.js';

const ORIGIN_FILTER_OPTIONS = Object.freeze([
  { id: 'all', label: '全部' },
  ...Object.entries(ORIGIN_META).map(([id, meta]) => ({ id, label: meta.label })),
]);

const mountedCtx = new WeakMap();

function getHubPillDisplay(hubStatus) {
  if (hubStatus === 'error') {
    return { dotClass: 'hub-dot error', text: '连接断开' };
  }
  if (hubStatus === 'connecting' || hubStatus === 'reconnecting') {
    return { dotClass: 'hub-dot connecting', text: '连接中' };
  }
  return { dotClass: 'hub-dot', text: '已连接' };
}

function collectProjects(state) {
  const ordered = [];
  const seen = new Set();
  const add = (dir) => {
    const cleaned = String(dir || '').trim();
    if (!cleaned || seen.has(cleaned)) return;
    seen.add(cleaned);
    ordered.push(cleaned);
  };
  for (const dir of state.projects || []) add(dir);
  for (const dir of state.meta?.known_projects || []) add(dir);
  for (const agent of state.agents || []) add(agent.cwd);
  return ordered;
}

function filterAgents(agents, filters) {
  const cwdFilter = filters?.cwd || 'ALL';
  const originFilter = filters?.origin || 'all';
  const query = String(filters?.search || '').trim().toLowerCase();

  return agents.filter((agent) => {
    if (cwdFilter !== 'ALL' && agent.cwd !== cwdFilter) return false;
    if (originFilter !== 'all' && agent.created_by !== originFilter) return false;
    if (!query) return true;
    return (
      String(agent.name || '').toLowerCase().includes(query) ||
      String(agent.agent_id || '').toLowerCase().includes(query) ||
      String(agent.cwd || '').toLowerCase().includes(query) ||
      String(agent.model || '').toLowerCase().includes(query) ||
      String(agent.active_step || '').toLowerCase().includes(query)
    );
  });
}

function mountRailShell(container) {
  container.innerHTML = `
    <div class="rail-header">
      <div class="brand-row">
        <div class="brand-id">
          <span class="brand-mark">${ICONS.layers}</span>
          <span class="brand-title truncate">Antigravity Hub</span>
        </div>
        <span class="hub-pill" data-el="hub-pill" title="本地实时状态连接">
          <span class="hub-dot" data-el="hub-dot"></span>
          <span data-el="hub-status-text">已连接</span>
        </span>
      </div>
      <div class="rail-actions">
        <button class="btn btn-outline btn-sm btn-flex" data-action="new-agent" type="button">
          ${ICONS.plus}<span>新建 Agent</span>
        </button>
        <button class="btn btn-ghost btn-sm" data-action="open-presets" type="button" title="角色预设管理">
          ${ICONS.book}<span>预设</span>
        </button>
      </div>
    </div>

    <div class="rail-filters">
      <div class="search-box">
        ${ICONS.search}
        <input
          class="input-control"
          data-el="search-input"
          type="search"
          placeholder="搜索 Agent 名称、ID 或路径"
          aria-label="搜索 Agent"
        />
      </div>
      <select class="select-control" data-el="project-select" aria-label="按项目目录筛选"></select>
      <div class="origin-filter-row" data-el="origin-filters" role="group" aria-label="按来源筛选"></div>
    </div>

    <div class="rail-list" data-el="agent-list" role="listbox" aria-label="常驻 Agent 列表"></div>

    <div class="rail-footer" data-el="rail-footer"></div>
  `;

  container.addEventListener('click', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    const { callbacks } = ctx;
    const btn = event.target.closest('button');
    if (!btn) return;

    if (btn.dataset.action === 'new-agent') {
      callbacks.onOpenCreate?.();
      return;
    }
    if (btn.dataset.action === 'open-presets') {
      callbacks.onOpenPresets?.();
      return;
    }
    if (btn.dataset.action === 'reconnect') {
      callbacks.onReconnect?.();
      return;
    }
    if (btn.dataset.action === 'reset-filters') {
      callbacks.onFilterProject?.('ALL');
      callbacks.onFilterOrigin?.('all');
      callbacks.onSearchChange?.('');
      return;
    }
    if (btn.dataset.originFilter) {
      callbacks.onFilterOrigin?.(btn.dataset.originFilter);
      return;
    }
    if (btn.dataset.selectAgent) {
      callbacks.onSelectAgent?.(btn.dataset.selectAgent);
    }
  });

  const searchInput = container.querySelector('[data-el="search-input"]');
  searchInput.addEventListener('input', (event) => {
    const ctx = mountedCtx.get(container);
    ctx?.callbacks.onSearchChange?.(event.target.value);
  });

  const projectSelect = container.querySelector('[data-el="project-select"]');
  projectSelect.addEventListener('change', (event) => {
    const ctx = mountedCtx.get(container);
    ctx?.callbacks.onFilterProject?.(event.target.value);
  });
}

function renderLoadingList() {
  return Array.from({ length: 4 })
    .map(
      () => `
      <div class="skel-rail-item">
        <div class="skel-row-between">
          <div class="skel skel-title-sm"></div>
          <div class="skel skel-pill"></div>
        </div>
        <div class="skel skel-line-wide"></div>
        <div class="skel skel-line-xs"></div>
      </div>
    `,
    )
    .join('');
}

function renderAgentListHtml(state) {
  if (state.loading) {
    return renderLoadingList();
  }

  const allAgents = state.agents || [];
  if (state.error && allAgents.length === 0) {
    return `
      <div class="rail-empty-note" role="alert">
        <span>无法加载 Agent 列表</span>
        <span class="field-hint">${esc(state.error.message || '请检查本地守护进程状态')}</span>
        <button class="btn btn-outline btn-xs" data-action="reconnect" type="button">
          ${ICONS.refresh}<span>重试</span>
        </button>
      </div>
    `;
  }

  const filtered = filterAgents(allAgents, state.filters);
  if (filtered.length === 0) {
    const hasFilter =
      (state.filters?.cwd && state.filters.cwd !== 'ALL') ||
      (state.filters?.origin && state.filters.origin !== 'all') ||
      Boolean(String(state.filters?.search || '').trim());

    if (allAgents.length === 0) {
      return `
        <div class="rail-empty-note">
          <span>当前没有任何常驻 Agent</span>
        </div>
      `;
    }
    return `
      <div class="rail-empty-note">
        <span>无匹配的常驻 Agent</span>
        ${
          hasFilter
            ? '<button class="btn btn-ghost btn-xs" data-action="reset-filters" type="button">清空筛选条件</button>'
            : ''
        }
      </div>
    `;
  }

  const groups = new Map();
  for (const agent of filtered) {
    const key = agent.cwd || '';
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(agent);
  }

  let html = '';
  for (const [cwd, items] of groups.entries()) {
    html += `
      <div class="project-group-label" title="${esc(cwd)}">
        <span class="meta-item truncate">${ICONS.folder}<span class="truncate">${esc(shortProjectName(cwd))}</span></span>
        <span class="mono">${items.length}</span>
      </div>
    `;
    for (const agent of items) {
      const isActive = state.selectedAgentId === agent.agent_id;
      const timeText =
        agent.status === 'running'
          ? formatDurationMs(agent.elapsed_ms)
          : formatRelativeTime(agent.last_activity_at);
      const stepText = agent.active_step || '已就绪';

      html += `
        <button
          class="agent-item ${isActive ? 'active' : ''}"
          role="option"
          aria-selected="${isActive ? 'true' : 'false'}"
          data-select-agent="${esc(agent.agent_id)}"
          type="button"
        >
          <div class="agent-item-top">
            <span class="agent-item-name truncate" title="${esc(agent.name)}">${esc(agent.name)}</span>
            ${renderStatusBadge(agent.status)}
          </div>
          <div class="agent-item-meta">
            <span class="agent-item-meta-left">
              ${renderOriginBadge(agent.created_by)}
              <span class="mono truncate" title="${esc(agent.model)}">${esc(agent.model)}</span>
            </span>
            <span class="agent-item-time mono">${esc(timeText)}</span>
          </div>
          <div class="agent-item-step truncate" title="${esc(stepText)}">${esc(stepText)}</div>
        </button>
      `;
    }
  }
  return html;
}

export function renderRail(container, state, callbacks = {}) {
  if (!container) return;

  if (!mountedCtx.has(container)) {
    mountRailShell(container);
  }
  mountedCtx.set(container, { state, callbacks });

  container.classList.toggle('mobile-open', Boolean(state.mobileOpen));

  // Hub status pill
  const hubInfo = getHubPillDisplay(state.hubStatus);
  const hubDot = container.querySelector('[data-el="hub-dot"]');
  const hubText = container.querySelector('[data-el="hub-status-text"]');
  if (hubDot) hubDot.className = hubInfo.dotClass;
  if (hubText) hubText.textContent = hubInfo.text;

  // Keep search input value synced without disturbing typing focus
  const searchInput = container.querySelector('[data-el="search-input"]');
  const desiredSearch = String(state.filters?.search || '');
  if (searchInput && document.activeElement !== searchInput && searchInput.value !== desiredSearch) {
    searchInput.value = desiredSearch;
  }

  // Project directory dropdown
  const projectSelect = container.querySelector('[data-el="project-select"]');
  if (projectSelect) {
    const allAgents = state.agents || [];
    const projects = collectProjects(state);
    const activeCwd = state.filters?.cwd || 'ALL';
    const optionsHtml =
      `<option value="ALL" ${activeCwd === 'ALL' ? 'selected' : ''}>全部项目目录 (${allAgents.length})</option>` +
      projects
        .map((dir) => {
          const count = allAgents.filter((a) => a.cwd === dir).length;
          return `<option value="${esc(dir)}" ${activeCwd === dir ? 'selected' : ''}>${esc(shortProjectName(dir))} (${count}) — ${esc(dir)}</option>`;
        })
        .join('');
    if (projectSelect.dataset.lastHtml !== optionsHtml) {
      projectSelect.innerHTML = optionsHtml;
      projectSelect.dataset.lastHtml = optionsHtml;
    }
    if (projectSelect.value !== activeCwd) {
      projectSelect.value = activeCwd;
    }
  }

  // Origin filter pills
  const originWrap = container.querySelector('[data-el="origin-filters"]');
  if (originWrap) {
    const activeOrigin = state.filters?.origin || 'all';
    originWrap.innerHTML = ORIGIN_FILTER_OPTIONS.map(
      (opt) => `
        <button
          class="origin-pill ${activeOrigin === opt.id ? 'active' : ''}"
          data-origin-filter="${esc(opt.id)}"
          aria-pressed="${activeOrigin === opt.id ? 'true' : 'false'}"
          type="button"
        >${esc(opt.label)}</button>
      `,
    ).join('');
  }

  // Agent list
  const listEl = container.querySelector('[data-el="agent-list"]');
  if (listEl) {
    listEl.innerHTML = renderAgentListHtml(state);
  }

  // Footer (live Hub endpoint & agy version only — zero prototype state bar)
  const footerEl = container.querySelector('[data-el="rail-footer"]');
  if (footerEl) {
    const endpoint = state.meta?.hub_endpoint || '本地守护进程';
    const agyVersion = state.meta?.agy_version;
    footerEl.innerHTML = `
      <div class="rail-footer-meta">
        <span class="mono truncate" title="${esc(endpoint)}">${esc(endpoint)}</span>
        ${agyVersion ? `<span class="mono truncate" title="${esc(agyVersion)}">${esc(agyVersion)}</span>` : ''}
      </div>
      ${
        state.hubStatus === 'error'
          ? `<button class="btn btn-outline btn-xs" data-action="reconnect" type="button">${ICONS.refresh}<span>重连</span></button>`
          : ''
      }
    `;
  }
}
