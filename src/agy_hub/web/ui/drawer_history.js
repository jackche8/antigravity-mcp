/**
 * Pure UI sub-drawer: Searchable Hub session history for the active Agent.
 * Renders only Hub-owned SessionSummary records; emits user intents via callbacks.
 */

import { ICONS, formatRelativeTime } from './icons.js';
import { esc } from './markdown.js';

function getHistoryModel(state) {
  const history = state.history || {};
  const drawer = state.drawer || {};
  return {
    loading: Boolean(history.loading),
    error: history.error || drawer.error || null,
    query: String(history.query ?? drawer.query ?? ''),
    sessions: Array.isArray(history.sessions) ? history.sessions : [],
    confirmDeleteSessionId:
      drawer.confirmDeleteSessionId || history.confirmDeleteSessionId || null,
  };
}

export function renderHistoryDrawerBody(state) {
  const agent = state.agent;
  if (!agent) {
    return `
      <div class="center-state center-state-compact">
        <div class="state-icon-box">${ICONS.history}</div>
        <h3 class="state-title">未选中常驻 Agent</h3>
        <p class="state-desc">请先从左侧项目树选择一个 Agent 后查看其历史对话。</p>
      </div>
    `;
  }

  const h = getHistoryModel(state);
  const queryLower = h.query.trim().toLowerCase();
  const filtered = h.sessions.filter((s) => {
    if (!queryLower) return true;
    return (
      String(s.title || '').toLowerCase().includes(queryLower) ||
      String(s.preview || '').toLowerCase().includes(queryLower) ||
      String(s.session_id || '').toLowerCase().includes(queryLower)
    );
  });

  const toolbarHtml = `
    <div class="drawer-toolbar">
      <div class="search-box search-box-flex">
        ${ICONS.search}
        <input
          class="input-control input-sm"
          data-el="history-search"
          data-field-key="history-search"
          type="search"
          value="${esc(h.query)}"
          placeholder="搜索会话标题或摘要…"
          aria-label="搜索历史会话"
        />
      </div>
      <button
        class="btn btn-outline btn-sm"
        data-action="history-new-session"
        data-agent-id="${esc(agent.agent_id)}"
        type="button"
        ${agent.status === 'running' || agent.status === 'closed' ? 'disabled' : ''}
      >
        ${ICONS.plus}<span>新对话</span>
      </button>
    </div>
  `;

  if (h.loading && h.sessions.length === 0) {
    return `
      ${toolbarHtml}
      <div class="stack-col-sm">
        <div class="skel skel-catalog-row"></div>
        <div class="skel skel-catalog-row"></div>
        <div class="skel skel-catalog-row"></div>
      </div>
    `;
  }

  const errorHtml = h.error
    ? `
      <div class="inline-error-box inline-error-compact" role="alert">
        <div class="inline-error-text">
          <span class="error-icon-wrap">${ICONS.alert}</span>
          <div>${h.error.code ? `<span class="mono error-code-label">${esc(h.error.code)}</span> ` : ''}<span>${esc(h.error.message || '加载历史会话失败')}</span></div>
        </div>
        <button class="btn btn-outline btn-xs" data-action="history-refresh" type="button">
          ${ICONS.refresh}<span>重试</span>
        </button>
      </div>
    `
    : '';

  if (filtered.length === 0) {
    const emptyMsg =
      h.sessions.length === 0
        ? '当前 Agent 尚未保存历史对话，点击上方「+ 新对话」或在主工作台发送首条消息即可创建。'
        : '未找到匹配的历史会话，请尝试其他关键字。';
    return `
      ${toolbarHtml}
      ${errorHtml}
      <div class="center-state center-state-compact">
        <div class="state-icon-box">${ICONS.history}</div>
        <h3 class="state-title">${h.sessions.length === 0 ? '暂无历史对话' : '无匹配结果'}</h3>
        <p class="state-desc">${esc(emptyMsg)}</p>
      </div>
    `;
  }

  const rowsHtml = filtered
    .map((session) => {
      const isActive =
        Boolean(session.is_active) || session.session_id === agent.active_session_id;
      const isAskingDel = h.confirmDeleteSessionId === session.session_id;
      const title = session.title || '未命名会话';
      const preview = session.preview || '空白会话，等待首条指令';
      const turnCount = Number.isFinite(Number(session.turn_count)) ? Number(session.turn_count) : 0;
      const compactCount = Number.isFinite(Number(session.compact_count))
        ? Math.max(0, Math.trunc(Number(session.compact_count)))
        : 0;
      const timeLabel = formatRelativeTime(session.last_activity_at || session.created_at);

      return `
        <div class="session-card ${isActive ? 'is-active' : ''}">
          <div class="session-card-row">
            <button
              class="session-card-main"
              type="button"
              data-switch-session="${esc(session.session_id)}"
              data-agent-id="${esc(agent.agent_id)}"
              ${isActive ? 'aria-current="true"' : ''}
            >
              <div class="session-card-top">
                <span class="session-card-title truncate" title="${esc(title)}">${esc(title)}</span>
                ${isActive ? '<span class="source-tag catalog-project_agy">当前</span>' : ''}
              </div>
              <div class="session-card-preview truncate" title="${esc(preview)}">${esc(preview)}</div>
              <div class="session-card-meta mono">
                <span>${turnCount} 轮</span>
                ${compactCount > 0 ? `<span class="session-compact-tag">· 已压缩 ${compactCount} 次</span>` : ''}
                ${timeLabel ? `<span>· ${esc(timeLabel)}</span>` : ''}
              </div>
            </button>
            ${
              !isActive
                ? `
              <button
                class="icon-btn icon-btn-danger"
                type="button"
                data-ask-delete-session="${esc(session.session_id)}"
                title="删除该历史会话"
                aria-label="删除历史会话 ${esc(title)}"
              >
                ${ICONS.trash}
              </button>
            `
                : ''
            }
          </div>
          ${
            isAskingDel && !isActive
              ? `
            <div class="confirm-strip" role="alert">
              <span>确认删除历史会话「${esc(title)}」？</span>
              <div class="row-actions-tight">
                <button class="btn btn-outline btn-xs" data-action="cancel-delete-session" type="button">取消</button>
                <button
                  class="btn btn-danger-outline btn-xs"
                  data-confirm-delete-session="${esc(session.session_id)}"
                  data-agent-id="${esc(agent.agent_id)}"
                  type="button"
                >确认删除</button>
              </div>
            </div>
          `
              : ''
          }
        </div>
      `;
    })
    .join('');

  return `
    ${toolbarHtml}
    ${errorHtml}
    <div class="list-box">${rowsHtml}</div>
  `;
}

export function renderHistoryDrawerFooter(state) {
  const h = getHistoryModel(state);
  return `
    <span class="field-hint">仅展示本 Hub 独立保存的会话 · 共 ${h.sessions.length} 段</span>
    <button class="btn btn-outline btn-sm" data-action="close-drawer" type="button">关闭</button>
  `;
}

export function handleHistoryDrawerClick(btn, state, callbacks) {
  const agent = state.agent;
  if (btn.dataset.action === 'history-new-session') {
    const aid = btn.dataset.agentId || agent?.agent_id;
    if (aid) callbacks.onNewSession?.(aid);
    return true;
  }
  if (btn.dataset.action === 'history-refresh') {
    if (agent?.agent_id) callbacks.onRefreshHistory?.(agent.agent_id);
    return true;
  }
  if (btn.dataset.switchSession) {
    const aid = btn.dataset.agentId || agent?.agent_id;
    if (aid) callbacks.onSwitchSession?.(aid, btn.dataset.switchSession);
    return true;
  }
  if (btn.dataset.askDeleteSession) {
    callbacks.onRequestDeleteSession?.(btn.dataset.askDeleteSession);
    return true;
  }
  if (btn.dataset.action === 'cancel-delete-session') {
    callbacks.onCancelDeleteSession?.();
    return true;
  }
  if (btn.dataset.confirmDeleteSession) {
    const aid = btn.dataset.agentId || agent?.agent_id;
    if (aid) callbacks.onConfirmDeleteSession?.(aid, btn.dataset.confirmDeleteSession);
    return true;
  }
  return false;
}

export function handleHistoryDrawerInput(el, _state, callbacks) {
  if (el.dataset.el === 'history-search') {
    callbacks.onHistorySearchChange?.(el.value);
    return true;
  }
  return false;
}
