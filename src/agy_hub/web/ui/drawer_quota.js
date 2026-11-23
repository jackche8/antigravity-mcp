/**
 * Pure UI sub-drawer: Live Account Quota (agy -p /usage) & Models Catalog (agy models).
 * Authoritative default_model is read-only (Decision #4); provides "切当前 Agent" action
 * disabled whenever no Agent is selected or active Agent is running/closed.
 * Zero simulated error toggles, zero network calls.
 */

import { ICONS, formatShortTime } from './icons.js';
import { esc } from './markdown.js';

function renderWindowBar(title, win) {
  if (!win) {
    return `
      <div class="quota-row">
        <div class="quota-row-head">
          <span>${esc(title)}</span>
          <span class="mono field-hint">暂无数据</span>
        </div>
        <div class="quota-bar-lg"><div class="quota-fill quota-fill-empty"></div></div>
      </div>
    `;
  }
  const pct = Math.max(0, Math.min(100, Number(win.remaining_pct) || 0));
  const depleted = Boolean(win.depleted) || pct === 0;
  const fillCls = depleted ? 'is-danger' : pct < 25 ? 'is-warn' : '';
  const resetsLabel = win.resets_at ? `（重置：${esc(win.resets_at)}）` : '';

  return `
    <div class="quota-row">
      <div class="quota-row-head">
        <span>${esc(title)}${resetsLabel}</span>
        <span class="mono quota-pct ${depleted ? 'is-depleted' : ''}">${pct}%</span>
      </div>
      <div class="quota-bar-lg">
        <div class="quota-fill ${fillCls}" style="width:${depleted ? 3 : pct}%"></div>
      </div>
    </div>
  `;
}

function renderUsageSection(usageState) {
  const loading = Boolean(usageState?.loading);
  const error = usageState?.error || null;
  const data = usageState?.data || null;
  const buckets = Array.isArray(data?.buckets) ? data.buckets : [];

  const fetchedLabel = data?.fetched_at
    ? `刷新于 ${formatShortTime(data.fetched_at)}${data.cached ? ' · 缓存' : ''}`
    : loading
      ? '正在查询 agy -p /usage…'
      : '尚未查询';

  const headHtml = `
    <div class="drawer-section-head">
      <div class="drawer-section-title-col">
        <h3 class="drawer-section-title">账号实时额度 (agy -p /usage)</h3>
        <span class="field-hint mono">${esc(fetchedLabel)}</span>
      </div>
      <button
        class="btn btn-outline btn-xs"
        data-action="refresh-quota"
        type="button"
        ${loading ? 'disabled' : ''}
      >
        ${ICONS.refresh}<span>${loading ? '刷新中…' : '刷新'}</span>
      </button>
    </div>
  `;

  if (loading && !data) {
    return `
      <section class="drawer-section">
        ${headHtml}
        <div class="stack-col-sm">
          <div class="skel skel-block-md"></div>
          <div class="skel skel-block-md"></div>
        </div>
      </section>
    `;
  }

  const errorHtml = error
    ? `
      <div class="inline-error-box inline-error-compact" role="alert">
        <div class="inline-error-text">
          <span class="error-icon-wrap">${ICONS.alert}</span>
          <div>
            ${error.code ? `<span class="mono error-code-label">${esc(error.code)}</span> ` : ''}
            <span>${esc(error.message || '查询 agy 额度失败')}</span>
          </div>
        </div>
        <button class="btn btn-outline btn-xs" data-action="refresh-quota" type="button">
          ${ICONS.refresh}<span>重试</span>
        </button>
      </div>
    `
    : '';

  let bucketsHtml = '';
  if (buckets.length > 0) {
    bucketsHtml = `
      <div class="stack-col-sm">
        ${buckets
          .map((bucket) => {
            const w5 = bucket.window_5h || null;
            const depleted = Boolean(w5 && (w5.depleted || Number(w5.remaining_pct) === 0));
            return `
              <div class="quota-card">
                <div class="quota-card-head">
                  <strong class="quota-group-name truncate" title="${esc(bucket.group)}">${esc(bucket.group)}</strong>
                  ${
                    depleted
                      ? `<span class="status-badge error">${ICONS.alert}<span>5h 已耗尽</span></span>`
                      : `<span class="status-badge idle">${ICONS.check}<span>可用</span></span>`
                  }
                </div>
                ${renderWindowBar('5 小时窗口', w5)}
                ${renderWindowBar('周窗口', bucket.window_weekly || null)}
              </div>
            `;
          })
          .join('')}
      </div>
    `;
  } else if (!error) {
    bucketsHtml = `
      <div class="empty-inline-box">
        <span>未解析到额度桶，请点击右上角「刷新」重新查询。</span>
      </div>
    `;
  }

  return `
    <section class="drawer-section">
      ${headHtml}
      ${errorHtml}
      ${bucketsHtml}
    </section>
  `;
}

function renderModelsSection(state) {
  const modelsState = state.modelsCatalog || {};
  const data = modelsState.data || null;
  const models = Array.isArray(data?.models)
    ? data.models
    : Array.isArray(state.meta?.models)
      ? state.meta.models
      : [];
  const defaultModel = data?.default_model || state.meta?.default_model || '';
  const modelsError =
    modelsState.error?.message || data?.models_error || state.meta?.models_error || '';
  const loading = Boolean(modelsState.loading) && models.length === 0;
  const query = String(state.drawer?.modelQuery || '');
  const queryLower = query.trim().toLowerCase();

  const filtered = models.filter((m) => {
    if (!queryLower) return true;
    return (
      String(m.id || '').toLowerCase().includes(queryLower) ||
      String(m.label || '').toLowerCase().includes(queryLower)
    );
  });

  const agent = state.agent || null;
  const agentBusy = !agent || agent.status === 'running' || agent.status === 'closed';
  const busyHint = !agent
    ? '当前未选中 Agent'
    : agent.status === 'running'
      ? 'Agent 运行中不可切换模型'
      : agent.status === 'closed'
        ? 'Agent 已关闭，需先重新激活'
        : '';

  return `
    <section class="drawer-section">
      <div class="drawer-section-head">
        <div class="drawer-section-title-col">
          <h3 class="drawer-section-title">可用模型目录 (agy models)</h3>
          <span class="field-hint mono">${filtered.length} / ${models.length}</span>
        </div>
        <button
          class="btn btn-outline btn-xs"
          data-action="refresh-models"
          type="button"
          ${modelsState.loading ? 'disabled' : ''}
        >
          ${ICONS.refresh}<span>刷新模型</span>
        </button>
      </div>

      <div class="search-box">
        ${ICONS.search}
        <input
          class="input-control input-sm"
          data-el="quota-model-search"
          data-field-key="quota-model-search"
          type="search"
          value="${esc(query)}"
          placeholder="按模型 ID 或显示名筛选…"
          aria-label="筛选可用模型"
        />
      </div>

      ${
        modelsError
          ? `
        <div class="inline-warn-box" role="alert">
          <span>${esc(modelsError)}</span>
        </div>
      `
          : ''
      }

      ${
        loading
          ? `<div class="stack-col-sm"><div class="skel skel-catalog-row"></div><div class="skel skel-catalog-row"></div></div>`
          : filtered.length === 0
            ? `<div class="empty-inline-box"><span>${models.length === 0 ? '尚未获取到可用模型列表' : '无匹配的模型'}</span></div>`
            : `
        <div class="list-box">
          ${filtered
            .map((m) => {
              const isDefault = Boolean(m.is_default) || (defaultModel && m.id === defaultModel);
              const isCurrent = Boolean(agent && agent.model === m.id);
              const switchDisabled = agentBusy || isCurrent;
              const disabledTitle = isCurrent
                ? '当前 Agent 正在使用该模型'
                : busyHint || `将当前 Agent 切换至 ${m.id}`;

              return `
                <div class="list-row ${isCurrent ? 'is-active' : ''}">
                  <div class="list-row-main">
                    <div class="list-row-title-line">
                      <span class="list-row-title mono truncate" title="${esc(m.id)}">${esc(m.id)}</span>
                      ${isDefault ? `<span class="source-tag catalog-project_agy">默认</span>` : ''}
                      ${isCurrent ? `<span class="source-tag">当前</span>` : ''}
                    </div>
                    ${m.label && m.label !== m.id ? `<span class="list-row-sub truncate" title="${esc(m.label)}">${esc(m.label)}</span>` : ''}
                  </div>
                  <button
                    class="btn btn-outline btn-xs"
                    type="button"
                    data-switch-agent-model="${esc(m.id)}"
                    title="${esc(disabledTitle)}"
                    ${switchDisabled ? 'disabled' : ''}
                  >
                    ${isCurrent ? '已使用' : '切当前 Agent'}
                  </button>
                </div>
              `;
            })
            .join('')}
        </div>
      `
      }
    </section>
  `;
}

export function renderQuotaDrawerBody(state) {
  return `
    ${renderUsageSection(state.usage)}
    ${renderModelsSection(state)}
  `;
}

export function renderQuotaDrawerFooter(state) {
  const defaultModel =
    state.modelsCatalog?.data?.default_model || state.meta?.default_model || '—';
  return `
    <span class="field-hint mono truncate" title="全局默认模型：${esc(defaultModel)}">默认模型：${esc(defaultModel)}</span>
    <button class="btn btn-outline btn-sm" data-action="close-drawer" type="button">关闭</button>
  `;
}

export function handleQuotaDrawerClick(btn, state, callbacks) {
  if (btn.dataset.action === 'refresh-quota') {
    callbacks.onRefreshQuota?.({ force: true });
    return true;
  }
  if (btn.dataset.action === 'refresh-models') {
    callbacks.onRefreshModels?.({ force: true });
    return true;
  }
  if (btn.dataset.switchAgentModel) {
    const agent = state.agent;
    if (!agent || agent.status === 'running' || agent.status === 'closed') return true;
    callbacks.onSwitchAgentModel?.(agent.agent_id, btn.dataset.switchAgentModel);
    return true;
  }
  return false;
}

export function handleQuotaDrawerInput(el, _state, callbacks) {
  if (el.dataset.el === 'quota-model-search') {
    callbacks.onQuotaModelSearchChange?.(el.value);
    return true;
  }
  return false;
}
