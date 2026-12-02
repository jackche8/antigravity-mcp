/**
 * Pure UI module: Single-Agent Mounted MCP Control (Inspector drawer),
 * OP-Mode Call Snippet (`agent`/`session`/`mcp`/`hub`), and
 * Batch Reconnect by MCP Name (Runtime & Quota drawer).
 *
 * Strictly consumes authoritative backend payloads (`AgentMcpListResponse` and
 * `McpRuntimeResponse`) without recomputing backend decisions or applying
 * optimistic mutations. Zero network calls, zero localStorage, zero ../biz imports.
 */

import { DEFAULT_LOCALE, t } from './i18n.js';
import { ICONS, formatShortTime, renderMcpSourceBadge } from './icons.js';
import { esc } from './markdown.js';

function toNameSet(raw) {
  if (!raw) return new Set();
  if (raw instanceof Set) return raw;
  if (Array.isArray(raw)) return new Set(raw.map((x) => String(x)));
  if (typeof raw === 'object') {
    return new Set(Object.keys(raw).filter((k) => Boolean(raw[k])));
  }
  return new Set();
}

export function resolveAgentMcpsEntry(state, agentId) {
  if (!state || !agentId) return null;
  const byAgent = state.agentMcpsByAgent;
  if (byAgent && Object.prototype.hasOwnProperty.call(byAgent, agentId)) {
    return byAgent[agentId] || null;
  }
  const direct = state.agentMcps || null;
  if (direct && (!direct.data || direct.data.agent_id === agentId)) {
    return direct;
  }
  return null;
}

export function resolveSingleMcpPending(mcpPending, agentId) {
  const entry = agentId ? mcpPending?.singleByAgent?.[agentId] : null;
  const names = toNameSet(entry?.names);
  const wholeAgent = Boolean(entry?.wholeAgent);
  return {
    wholeAgent,
    names,
    any: wholeAgent || names.size > 0,
  };
}

export function isBatchMcpPending(mcpPending, mcpName, mode) {
  if (!mcpPending?.batchByKey || !mcpName) return false;
  return Boolean(mcpPending.batchByKey[`${mcpName}::${mode}`]);
}

export function hasAnyBatchMcpPending(mcpPending) {
  const map = mcpPending?.batchByKey;
  if (!map || typeof map !== 'object') return false;
  return Object.values(map).some(Boolean);
}

function renderMountSourceTag(item, locale = DEFAULT_LOCALE) {
  if (item.source_kind === 'catalog') {
    return renderMcpSourceBadge(item.catalog_source, locale);
  }
  if (item.source_kind === 'custom') {
    return `<span class="source-tag source-custom">${esc(t('mcpSource.custom', {}, locale))}</span>`;
  }
  if (item.source_kind === 'inherited') {
    return `<span class="source-tag source-inherited">${esc(t('mcpSource.inherited', {}, locale))}</span>`;
  }
  const raw = item.source_kind == null ? '' : String(item.source_kind).trim();
  return raw ? `<span class="source-tag">${esc(raw)}</span>` : '';
}

function renderMcpConnectionBadge(mcp, isPending, locale = DEFAULT_LOCALE) {
  if (isPending || mcp.connection_state === 'reconnecting') {
    return `<span class="status-badge running mcp-state-badge" data-el="mcp-state-badge"><span class="pulse-dot" aria-hidden="true"></span><span>${esc(t('mcp.stateSyncing', {}, locale))}</span></span>`;
  }
  if (mcp.connection_state === 'error') {
    return `<span class="status-badge error mcp-state-badge" data-el="mcp-state-badge">${ICONS.alert}<span>${esc(t('mcp.stateFailed', {}, locale))}</span></span>`;
  }
  if (mcp.connection_state === 'stopped' || !mcp.enabled) {
    return `<span class="status-badge closed mcp-state-badge" data-el="mcp-state-badge">${ICONS.power}<span>${esc(t('mcp.stateStopped', {}, locale))}</span></span>`;
  }
  if (mcp.connection_state === 'enabled') {
    return `<span class="status-badge idle mcp-state-badge" data-el="mcp-state-badge">${ICONS.check}<span>${esc(t('mcp.stateEnabled', {}, locale))}</span></span>`;
  }
  return `<span class="status-badge mcp-state-badge" data-el="mcp-state-badge"><span>${esc(String(mcp.connection_state ?? '—'))}</span></span>`;
}

function renderSecretKeyTags(envKeys, headerKeys) {
  const tags = [];
  for (const key of envKeys || []) {
    tags.push(`<span class="secret-key-tag mono">${ICONS.lock}<span>ENV:${esc(key)}</span></span>`);
  }
  for (const key of headerKeys || []) {
    tags.push(`<span class="secret-key-tag mono">${ICONS.lock}<span>HDR:${esc(key)}</span></span>`);
  }
  if (tags.length === 0) return '';
  return `<div class="mcp-keys-row">${tags.join('')}</div>`;
}

function normalizeErrorObj(err, fallbackMsg) {
  if (!err) return null;
  if (typeof err === 'string') {
    return { code: '', message: err || fallbackMsg };
  }
  return {
    code: err.code ? String(err.code) : '',
    message: err.message ? String(err.message) : fallbackMsg,
  };
}

export function buildOpSnippetText(agent, tab = 'send', mcps = [], locale = DEFAULT_LOCALE) {
  const agentId = agent?.agent_id || '';
  if (tab === 'reconnect') {
    const firstEnabled = (mcps || []).find((m) => m && m.enabled !== false && m.name);
    const firstAny = (mcps || []).find((m) => m && m.name);
    const targetName = firstEnabled?.name || firstAny?.name || 'ppwiki';
    return JSON.stringify(
      {
        tool: 'mcp',
        arguments: {
          op: 'reconnect',
          params: {
            agent_id: agentId,
            name: targetName,
            interrupt: false,
          },
        },
      },
      null,
      2,
    );
  }
  return JSON.stringify(
    {
      tool: 'agent',
      arguments: {
        op: 'send',
        params: {
          agent_id: agentId,
          prompt: t('mcp.opSamplePrompt', {}, locale),
          wait: false,
        },
      },
    },
    null,
    2,
  );
}

/**
 * Single-Agent MCP Control section inside Inspector (`drawer.js`).
 */
export function renderInspectorMcpSection(agent, state) {
  const locale = state.locale ?? DEFAULT_LOCALE;
  const entry = resolveAgentMcpsEntry(state, agent.agent_id);
  const loading = Boolean(entry?.loading);
  const data = entry?.data || null;
  const fetchError = normalizeErrorObj(entry?.error, t('mcp.loadAgentMcpsFailed', {}, locale));
  const actionError = normalizeErrorObj(entry?.actionError, t('mcp.actionFailed', {}, locale));
  const actionNotice = String(entry?.actionNotice || '').trim();
  const pending = resolveSingleMcpPending(state.mcpPending, agent.agent_id);

  const agentStatus = data?.agent_status || agent.status;
  const isRunning = agentStatus === 'running';
  const isClosed = agentStatus === 'closed';
  const inheritMcp = data ? Boolean(data.inherit_mcp) : Boolean(agent.inherit_mcp);
  const acpPid = data?.acp_pid ?? null;
  const mcps = Array.isArray(data?.mcps) ? data.mcps : [];
  const wholeLastError = normalizeErrorObj(data?.last_error, t('mcp.warmupError', {}, locale));

  const total = mcps.length;
  const enabledCount = mcps.filter((m) => m.enabled !== false).length;
  const stoppedCount = total - enabledCount;
  const hasAnyError =
    Boolean(wholeLastError) ||
    mcps.some((m) => m.connection_state === 'error' || Boolean(m.last_error));
  const anyReconnecting =
    pending.any || mcps.some((m) => m.connection_state === 'reconnecting');

  const sectionTitle = t('mcp.sectionTitle', {}, locale);

  if (loading && !data) {
    return `
      <section class="drawer-section" data-section="inspector-mcps" aria-label="${esc(sectionTitle)}">
        <div class="drawer-section-head">
          <div class="drawer-section-title-col">
            <h3 class="drawer-section-title">${esc(sectionTitle)}</h3>
            <span class="field-hint mono">${esc(t('mcp.loadingState', {}, locale))}</span>
          </div>
        </div>
        <div class="stack-col-sm">
          <div class="skel skel-mcp-row"></div>
          <div class="skel skel-mcp-row"></div>
        </div>
      </section>
    `;
  }

  if (fetchError && !data) {
    return `
      <section class="drawer-section" data-section="inspector-mcps" aria-label="${esc(sectionTitle)}">
        <div class="drawer-section-head">
          <div class="drawer-section-title-col">
            <h3 class="drawer-section-title">${esc(sectionTitle)}</h3>
            <span class="field-hint">${esc(t('mcp.loadFailed', {}, locale))}</span>
          </div>
        </div>
        <div class="inline-error-box inline-error-compact" data-el="agent-mcps-fetch-error" role="alert">
          <div class="inline-error-text">
            <span class="error-icon-wrap">${ICONS.alert}</span>
            <div>
              ${fetchError.code ? `<span class="mono error-code-label">${esc(fetchError.code)}</span> ` : ''}
              <span>${esc(fetchError.message)}</span>
            </div>
          </div>
          <button class="btn btn-outline btn-xs" data-action="refresh-agent-mcps" type="button">
            ${ICONS.refresh}<span>${esc(t('common.retry', {}, locale))}</span>
          </button>
        </div>
      </section>
    `;
  }

  // Whole-Agent reconnect header CTA: enabled when !isClosed && !anyBusy && (enabledCount > 0 || hasAnyError)
  let headerActionHtml = '';
  if (total > 0 || hasAnyError) {
    const canReconnectAll = !isClosed && !anyReconnecting && (enabledCount > 0 || hasAnyError);
    if (isRunning) {
      headerActionHtml = `
        <button
          class="btn btn-warning-outline btn-xs ${pending.wholeAgent ? 'spin' : ''}"
          data-mcp-reconnect-all="true"
          data-interrupt="true"
          type="button"
          title="${esc(t('mcp.interruptReconnectAllTitle', {}, locale))}"
          ${canReconnectAll ? '' : 'disabled'}
        >
          ${ICONS.fastForward}
          <span>${esc(pending.wholeAgent ? t('mcp.interruptReconnectingAll', {}, locale) : t('mcp.interruptReconnectAll', {}, locale))}</span>
        </button>
      `;
    } else {
      headerActionHtml = `
        <button
          class="btn btn-outline btn-xs ${pending.wholeAgent ? 'spin' : ''}"
          data-mcp-reconnect-all="true"
          data-interrupt="false"
          type="button"
          title="${esc(t('mcp.reconnectAllTitle', {}, locale))}"
          ${canReconnectAll ? '' : 'disabled'}
        >
          ${ICONS.refresh}
          <span>${esc(pending.wholeAgent ? t('mcp.reconnectingAll', {}, locale) : t('mcp.reconnectAll', {}, locale))}</span>
        </button>
      `;
    }
  }

  // Persistent lifecycle guard banner (running / closed)
  let guardBarHtml = '';
  if (isRunning) {
    guardBarHtml = `
      <div class="mcp-guard-bar" data-el="agent-mcp-running-guard" role="status">
        <span class="mcp-guard-text">
          ${ICONS.alert}
          <span>${esc(t('mcp.runningGuard', {}, locale))}</span>
        </span>
      </div>
    `;
  } else if (isClosed) {
    guardBarHtml = `
      <div class="mcp-guard-bar is-closed" data-el="agent-mcp-closed-guard" role="status">
        <span class="mcp-guard-text">
          ${ICONS.power}
          <span>${esc(t('mcp.closedGuard', {}, locale))}</span>
        </span>
        <button class="btn btn-outline btn-xs" data-reopen-agent="${esc(agent.agent_id)}" type="button">${esc(t('drawer.reopen', {}, locale))}</button>
      </div>
    `;
  }

  // Whole-Agent last_error (authoritative AgentMcpListResponse.last_error)
  const wholeErrorHtml = wholeLastError
    ? `
      <div class="inline-error-box inline-error-compact" data-el="agent-mcp-last-error" role="alert">
        <div class="inline-error-text">
          <span class="error-icon-wrap">${ICONS.alert}</span>
          <div>
            ${wholeLastError.code ? `<span class="mono error-code-label">${esc(wholeLastError.code)}</span> ` : ''}
            <span>${esc(wholeLastError.message)}</span>
          </div>
        </div>
        <button
          class="btn btn-outline btn-xs"
          data-mcp-reconnect-all="true"
          data-interrupt="${isRunning ? 'true' : 'false'}"
          type="button"
          title="${esc(t('mcp.wholeErrorRetryTitle', {}, locale))}"
          ${isClosed || anyReconnecting ? 'disabled' : ''}
        >
          ${ICONS.refresh}<span>${esc(isRunning ? t('mcp.interruptRetry', {}, locale) : t('mcp.wholeRetry', {}, locale))}</span>
        </button>
      </div>
    `
    : '';

  let listHtml = '';
  if (total === 0) {
    listHtml = `
      <div class="empty-inline-box is-stack" data-el="agent-mcps-empty">
        <span>${esc(t('mcp.emptyMounted', { inherit: inheritMcp ? 'true' : 'false' }, locale))}</span>
        <button
          class="btn btn-outline btn-xs"
          data-edit-agent="${esc(agent.agent_id)}"
          type="button"
          ${isClosed ? 'disabled' : ''}
        >${ICONS.plus}<span>${esc(t('mcp.editToAddMcp', {}, locale))}</span></button>
      </div>
    `;
  } else {
    listHtml = `
      <div class="list-box" data-el="agent-mcps-list">
        ${mcps
          .map((mcp) => {
            const isEnabled = mcp.enabled !== false;
            const isBlocked = Boolean(mcp.blocked_reason);
            const canToggle = mcp.can_toggle !== false && !isBlocked;
            const isRowPending =
              pending.wholeAgent ||
              pending.names.has(mcp.name) ||
              mcp.connection_state === 'reconnecting';
            const toggleDisabled = isClosed || isRunning || anyReconnecting || !canToggle;
            const reconnDisabled = isClosed || anyReconnecting || !isEnabled || isBlocked;
            const canInterruptRow = isRunning && isEnabled && !isBlocked;

            const toggleLabel = isRowPending
              ? t('mcp.processing', {}, locale)
              : isEnabled
                ? t('common.stop', {}, locale)
                : t('common.start', {}, locale);
            const reconnLabel = isRowPending
              ? t('mcp.stateSyncing', {}, locale)
              : canInterruptRow
                ? t('mcp.interruptReconnect', {}, locale)
                : t('mcp.reconnect', {}, locale);

            const toggleTitle = isBlocked
              ? t('mcp.toggleBlockedTitle', { reason: mcp.blocked_reason }, locale)
              : isRunning
                ? t('mcp.toggleRunningTitle', {}, locale)
                : isClosed
                  ? t('mcp.toggleClosedTitle', {}, locale)
                  : isEnabled
                    ? t('mcp.toggleStopTitle', { name: mcp.name }, locale)
                    : t('mcp.toggleStartTitle', { name: mcp.name }, locale);

            const reconnTitle = isBlocked
              ? t('mcp.toggleBlockedTitle', { reason: mcp.blocked_reason }, locale)
              : !isEnabled
                ? t('mcp.reconnDisabledTitle', {}, locale)
                : canInterruptRow
                  ? t('mcp.reconnInterruptTitle', { name: mcp.name }, locale)
                  : t('mcp.reconnIdleTitle', { name: mcp.name }, locale);

            const cmdSummary = String(mcp.command_summary || '').trim();
            const connectedLabel = mcp.connected_at ? formatShortTime(mcp.connected_at) : '';
            const metaParts = [cmdSummary];
            if (isEnabled) {
              if (acpPid != null) metaParts.push(`ACP PID ${acpPid}`);
              if (connectedLabel) {
                metaParts.push(t('mcp.connectedAt', { time: connectedLabel }, locale));
              }
            } else {
              metaParts.push(t('mcp.configPreserved', {}, locale));
            }
            const metaLine = metaParts.filter(Boolean).join(' · ');

            const rowError = mcp.last_error
              ? normalizeErrorObj(mcp.last_error, t('mcp.rowErrorFallback', {}, locale))
              : mcp.connection_state === 'error'
                ? { code: '', message: t('mcp.rowErrorRetryFallback', {}, locale) }
                : null;
            const hasRowError = Boolean(rowError && rowError.message);
            // Deadlock guard: any stopped row with an error MUST retry via whole-Agent reconnect (name=null)
            const retryWholeAgent = !isEnabled;

            return `
              <div
                class="mcp-ctrl-row ${!isEnabled ? 'is-stopped' : ''} ${hasRowError || mcp.connection_state === 'error' ? 'is-error-row' : ''}"
                data-agent-mcp-row="${esc(mcp.name)}"
              >
                <div class="mcp-ctrl-top">
                  <div class="mcp-ctrl-id">
                    <span class="mcp-ctrl-name mono truncate" title="${esc(mcp.name)}">${esc(mcp.name)}</span>
                    ${renderMountSourceTag(mcp, locale)}
                    <span class="source-tag">${esc(mcp.transport || 'stdio')}</span>
                    ${isBlocked ? `<span class="source-tag catalog-blocked">${esc(t('mcp.blockedAntiRecursion', {}, locale))}</span>` : ''}
                  </div>
                  ${renderMcpConnectionBadge(mcp, isRowPending, locale)}
                </div>

                <div class="mcp-ctrl-foot">
                  <div class="mcp-ctrl-meta">
                    <span class="mcp-ctrl-cmd mono truncate" title="${esc(metaLine)}">${esc(metaLine || '—')}</span>
                  </div>
                  <div class="mcp-ctrl-actions">
                    <button
                      class="btn btn-outline btn-xs btn-mcp-toggle"
                      data-mcp-toggle="${esc(mcp.name)}"
                      data-mcp-next-enabled="${isEnabled ? 'false' : 'true'}"
                      type="button"
                      title="${esc(toggleTitle)}"
                      ${toggleDisabled ? 'disabled' : ''}
                    >${esc(toggleLabel)}</button>
                    <button
                      class="btn ${canInterruptRow ? 'btn-warning-outline' : 'btn-outline'} btn-xs btn-mcp-reconn ${isRowPending ? 'spin' : ''}"
                      data-mcp-reconnect="${esc(mcp.name)}"
                      data-interrupt="${canInterruptRow ? 'true' : 'false'}"
                      type="button"
                      title="${esc(reconnTitle)}"
                      ${reconnDisabled ? 'disabled' : ''}
                    >${canInterruptRow ? ICONS.fastForward : ICONS.refresh}<span>${esc(reconnLabel)}</span></button>
                  </div>
                </div>

                ${renderSecretKeyTags(mcp.env_keys, mcp.header_keys)}

                ${
                  hasRowError
                    ? `
                      <div class="inline-error-box inline-error-compact" data-el="agent-mcp-row-error" role="alert">
                        <div class="inline-error-text">
                          <span class="error-icon-wrap">${ICONS.alert}</span>
                          <div>
                            ${rowError.code ? `<span class="mono error-code-label">${esc(rowError.code)}</span> ` : ''}
                            <span>${esc(rowError.message)}</span>
                          </div>
                        </div>
                        <button
                          class="btn btn-outline btn-xs"
                          ${retryWholeAgent ? 'data-mcp-reconnect-all="true"' : `data-mcp-reconnect="${esc(mcp.name)}"`}
                          data-interrupt="${isRunning ? 'true' : 'false'}"
                          type="button"
                          title="${esc(retryWholeAgent ? t('mcp.retryWholeTooltip', {}, locale) : t('mcp.retryMcpTooltip', { name: mcp.name }, locale))}"
                          ${anyReconnecting || isClosed || isBlocked ? 'disabled' : ''}
                        >
                          ${ICONS.refresh}<span>${esc(retryWholeAgent ? t('mcp.wholeRetry', {}, locale) : t('common.retry', {}, locale))}</span>
                        </button>
                      </div>
                    `
                    : ''
                }
              </div>
            `;
          })
          .join('')}
      </div>
    `;
  }

  // Transient operation progress / notice / error placed BELOW .list-box => ZERO row jitter!
  let transientHtml = '';
  if (anyReconnecting) {
    transientHtml = `
      <div class="mcp-guard-bar is-running-progress" data-el="agent-mcp-progress" role="status">
        <span class="mcp-guard-text">
          <span class="pulse-dot mcp-progress-dot" aria-hidden="true"></span>
          <span>${esc(actionNotice || t('mcp.progressDefault', {}, locale))}</span>
        </span>
        <div class="runtime-progress-track"><div class="runtime-progress-bar"></div></div>
      </div>
    `;
  } else if (actionError) {
    transientHtml = `
      <div class="inline-error-box inline-error-compact" data-el="agent-mcp-action-error" role="alert">
        <div class="inline-error-text">
          <span class="error-icon-wrap">${ICONS.alert}</span>
          <div>
            ${actionError.code ? `<span class="mono error-code-label">${esc(actionError.code)}</span> ` : ''}
            <span>${esc(actionError.message)}</span>
          </div>
        </div>
        <button class="btn btn-ghost btn-xs" data-action="dismiss-agent-mcp-error" type="button" aria-label="${esc(t('mcp.dismissErrorAria', {}, locale))}">
          ${ICONS.close}
        </button>
      </div>
    `;
  } else if (actionNotice) {
    transientHtml = `
      <div class="proc-notice-line" data-el="agent-mcp-notice" role="status">
        <span>${esc(actionNotice)}</span>
        <button class="btn btn-ghost btn-xs" data-action="dismiss-agent-mcp-notice" type="button">${esc(t('common.gotIt', {}, locale))}</button>
      </div>
    `;
  }

  return `
    <section class="drawer-section" data-section="inspector-mcps" aria-label="${esc(sectionTitle)}">
      <div class="drawer-section-head">
        <div class="drawer-section-title-col">
          <h3 class="drawer-section-title">${esc(sectionTitle)}</h3>
          <span class="field-hint mono">${esc(t('mcp.summaryCounts', { total, enabled: enabledCount, stopped: stoppedCount, inherit: inheritMcp ? 'true' : 'false' }, locale))}</span>
        </div>
        ${headerActionHtml}
      </div>
      ${guardBarHtml}
      ${wholeErrorHtml}
      ${listHtml}
      ${transientHtml}
    </section>
  `;
}

/**
 * OP-Mode Call Snippet section inside Inspector (`drawer.js`).
 */
export function renderInspectorOpSnippetSection(agent, state, localUi = null) {
  const locale = state.locale ?? DEFAULT_LOCALE;
  const entry = resolveAgentMcpsEntry(state, agent.agent_id);
  const mcps = Array.isArray(entry?.data?.mcps) ? entry.data.mcps : [];
  const activeTab =
    state.drawer?.opSnippetTab || localUi?.opSnippetTab || 'send';
  const snippet = buildOpSnippetText(agent, activeTab, mcps, locale);
  const isCopied = Boolean(localUi?.copiedOpSnippet);

  return `
    <div class="kv-row" data-section="inspector-op-snippet">
      <div class="snippet-head">
        <span class="kv-key">${esc(t('mcp.opSnippetTitle', {}, locale))}</span>
        <div class="snippet-tabs" role="tablist" aria-label="${esc(t('mcp.opTabsAria', {}, locale))}">
          <button
            class="snippet-tab mono ${activeTab === 'send' ? 'active' : ''}"
            data-op-snippet-tab="send"
            role="tab"
            aria-selected="${activeTab === 'send' ? 'true' : 'false'}"
            type="button"
          >agent · send</button>
          <button
            class="snippet-tab mono ${activeTab === 'reconnect' ? 'active' : ''}"
            data-op-snippet-tab="reconnect"
            role="tab"
            aria-selected="${activeTab === 'reconnect' ? 'true' : 'false'}"
            type="button"
          >mcp · reconnect</button>
        </div>
      </div>
      <div class="trace-body kv-block"><pre data-el="inspector-op-snippet-pre">${esc(snippet)}</pre></div>
      <div class="snippet-foot">
        <button
          class="btn btn-outline btn-xs"
          data-copy-text="${esc(snippet)}"
          data-copy-label="${esc(t('common.copyOpSnippet', {}, locale))}"
          data-action="copy-op-snippet"
          type="button"
        >
          ${isCopied ? ICONS.check : ICONS.copy}
          <span>${esc(isCopied ? t('mcp.copiedOpSnippet', {}, locale) : t('mcp.copyOpSnippet', {}, locale))}</span>
        </button>
        <span class="field-hint">${esc(t('mcp.opSnippetHint', {}, locale))}</span>
      </div>
    </div>
  `;
}

/**
 * Click delegation for Inspector MCP control & OP snippet tabs.
 */
export function handleInspectorMcpClick(btn, state, callbacks, localUi = null) {
  const agent = state.agent;
  const agentId = agent?.agent_id || state.drawer?.agentId || '';

  if (btn.dataset.opSnippetTab) {
    const nextTab = btn.dataset.opSnippetTab === 'reconnect' ? 'reconnect' : 'send';
    if (localUi) {
      localUi.opSnippetTab = nextTab;
      localUi.copiedOpSnippet = false;
    }
    if (callbacks.onSelectOpSnippetTab) {
      callbacks.onSelectOpSnippetTab(nextTab);
    }
    return { handled: true, rerenderLocal: !callbacks.onSelectOpSnippetTab };
  }

  if (btn.dataset.action === 'copy-op-snippet' && btn.dataset.copyText !== undefined) {
    callbacks.onCopyText?.(
      btn.dataset.copyText,
      btn.dataset.copyLabel || t('common.copyOpSnippet', {}, state.locale ?? DEFAULT_LOCALE),
    );
    if (localUi) localUi.copiedOpSnippet = true;
    return { handled: true, rerenderLocal: true, clearCopiedLater: true };
  }

  if (btn.dataset.action === 'refresh-agent-mcps') {
    if (agentId) callbacks.onRefreshAgentMcps?.(agentId);
    return { handled: true };
  }

  if (btn.dataset.mcpToggle) {
    if (!agentId || btn.disabled) return { handled: true };
    const name = btn.dataset.mcpToggle;
    const nextEnabled = btn.dataset.mcpNextEnabled === 'true';
    if (nextEnabled) {
      callbacks.onStartAgentMcp?.(agentId, name, { interrupt: false });
    } else {
      callbacks.onStopAgentMcp?.(agentId, name, { interrupt: false });
    }
    return { handled: true };
  }

  if (btn.dataset.mcpReconnect) {
    if (!agentId || btn.disabled) return { handled: true };
    const name = btn.dataset.mcpReconnect;
    const interrupt = btn.dataset.interrupt === 'true';
    callbacks.onReconnectAgentMcp?.(agentId, name, { interrupt });
    return { handled: true };
  }

  if (btn.dataset.mcpReconnectAll === 'true') {
    if (!agentId || btn.disabled) return { handled: true };
    const interrupt = btn.dataset.interrupt === 'true';
    callbacks.onReconnectAgentMcp?.(agentId, null, { interrupt });
    return { handled: true };
  }

  if (btn.dataset.action === 'dismiss-agent-mcp-notice') {
    if (agentId) callbacks.onDismissAgentMcpNotice?.(agentId);
    return { handled: true };
  }

  if (btn.dataset.action === 'dismiss-agent-mcp-error') {
    if (agentId) callbacks.onDismissAgentMcpError?.(agentId);
    return { handled: true };
  }

  return { handled: false };
}

/**
 * Batch Reconnect by MCP Name section inside Runtime & Quota drawer (`drawer_quota.js`).
 */
export function renderBatchMcpSection(mcpsRuntimeState, mcpPending, locale = DEFAULT_LOCALE) {
  const loading = Boolean(mcpsRuntimeState?.loading);
  const data = mcpsRuntimeState?.data || null;
  const fetchError = normalizeErrorObj(
    mcpsRuntimeState?.error,
    t('mcp.batchLoadFailed', {}, locale),
  );
  const actionError = normalizeErrorObj(
    mcpsRuntimeState?.actionError,
    t('mcp.batchActionFailed', {}, locale),
  );
  const actionNotice = String(mcpsRuntimeState?.actionNotice || '').trim();
  const groups = Array.isArray(data?.items) ? data.items : [];
  const totalGroups = Number(data?.total ?? groups.length) || 0;
  const anyBusy = hasAnyBatchMcpPending(mcpPending);
  const batchTitle = t('mcp.batchTitle', {}, locale);

  const headHtml = `
    <div class="drawer-section-head">
      <div class="drawer-section-title-col">
        <h3 class="drawer-section-title">${esc(batchTitle)}</h3>
        <span class="field-hint">${esc(t('mcp.batchSubtitle', { count: totalGroups }, locale))}</span>
      </div>
      <button
        class="btn btn-ghost btn-xs ${loading ? 'spin' : ''}"
        data-action="refresh-mcps-runtime"
        type="button"
        ${loading || anyBusy ? 'disabled' : ''}
      >
        ${ICONS.refresh}<span>${esc(loading ? t('common.refreshing', {}, locale) : t('common.refresh', {}, locale))}</span>
      </button>
    </div>
  `;

  if (loading && !data) {
    return `
      <section class="drawer-section" data-section="runtime-mcps-batch" aria-label="${esc(batchTitle)}">
        ${headHtml}
        <div class="stack-col-sm">
          <div class="skel skel-mcp-row"></div>
          <div class="skel skel-mcp-row"></div>
        </div>
      </section>
    `;
  }

  if (fetchError && !data) {
    return `
      <section class="drawer-section" data-section="runtime-mcps-batch" aria-label="${esc(batchTitle)}">
        ${headHtml}
        <div class="inline-error-box inline-error-compact" data-el="mcps-runtime-fetch-error" role="alert">
          <div class="inline-error-text">
            <span class="error-icon-wrap">${ICONS.alert}</span>
            <div>
              ${fetchError.code ? `<span class="mono error-code-label">${esc(fetchError.code)}</span> ` : ''}
              <span>${esc(fetchError.message)}</span>
            </div>
          </div>
          <button class="btn btn-outline btn-xs" data-action="refresh-mcps-runtime" type="button">
            ${ICONS.refresh}<span>${esc(t('common.retry', {}, locale))}</span>
          </button>
        </div>
      </section>
    `;
  }

  let bodyHtml = '';
  if (groups.length === 0) {
    bodyHtml = `
      <div class="empty-inline-box" data-el="mcps-runtime-empty">
        <span>${esc(t('mcp.batchEmpty', {}, locale))}</span>
      </div>
    `;
  } else {
    bodyHtml = `
      <div class="list-box" data-el="mcps-runtime-list">
        ${groups
          .map((g) => {
            const agents = Array.isArray(g.agents) ? g.agents : [];
            const idleCount = Number(g.idle_count ?? 0);
            const runningCount = Number(g.running_count ?? 0);
            const closedCount = Number(g.closed_count ?? 0);
            const stoppedCount = Number(g.stopped_count ?? 0);
            const errorCount = Number(g.error_count ?? 0);
            const totalAgents = Number(g.total_agents ?? agents.length);

            const busyIdle = isBatchMcpPending(mcpPending, g.name, 'idle');
            const busyRun = isBatchMcpPending(mcpPending, g.name, 'interrupt');
            const anyAgentReconnecting = agents.some(
              (a) => a.connection_state === 'reconnecting',
            );
            const isGroupBusy = busyIdle || busyRun || anyAgentReconnecting;

            const lastBatch = g.last_batch_result || null;
            const reconnectedIds = Array.isArray(lastBatch?.reconnected_ids)
              ? lastBatch.reconnected_ids
              : [];
            const resumedIds = Array.isArray(lastBatch?.resumed_ids)
              ? lastBatch.resumed_ids
              : [];
            const reconnectedTotal = reconnectedIds.length + resumedIds.length;
            const skippedRunningIds = Array.isArray(lastBatch?.skipped_running_ids)
              ? lastBatch.skipped_running_ids
              : [];
            const skippedClosedIds = Array.isArray(lastBatch?.skipped_closed_ids)
              ? lastBatch.skipped_closed_ids
              : [];
            const failedList = Array.isArray(lastBatch?.failed) ? lastBatch.failed : [];

            let summaryBadge = `<span class="status-badge">${esc(t('mcp.batchMountedCount', { count: totalAgents }, locale))}</span>`;
            if (isGroupBusy) {
              summaryBadge = `<span class="status-badge running"><span class="pulse-dot" aria-hidden="true"></span><span>${esc(t('mcp.batchSyncing', {}, locale))}</span></span>`;
            } else if (errorCount > 0 || failedList.length > 0) {
              summaryBadge = `<span class="status-badge error">${ICONS.alert}<span>${esc(t('mcp.batchFailedCount', { count: Math.max(errorCount, failedList.length) }, locale))}</span></span>`;
            } else if (runningCount > 0) {
              summaryBadge = `<span class="status-badge warning">${ICONS.alert}<span>${esc(t('mcp.batchIdleRunning', { idle: idleCount, running: runningCount }, locale))}</span></span>`;
            } else if (idleCount > 0) {
              const idleText =
                stoppedCount > 0
                  ? t('mcp.batchIdleWithStopped', { idle: idleCount, stopped: stoppedCount }, locale)
                  : t('mcp.batchIdleOnly', { idle: idleCount }, locale);
              summaryBadge = `<span class="status-badge idle">${ICONS.check}<span>${esc(idleText)}</span></span>`;
            } else if (stoppedCount > 0) {
              summaryBadge = `<span class="status-badge closed">${ICONS.power}<span>${esc(t('mcp.batchStoppedCount', { count: stoppedCount }, locale))}</span></span>`;
            } else if (closedCount > 0) {
              summaryBadge = `<span class="status-badge closed">${ICONS.power}<span>${esc(t('mcp.batchClosedCount', { count: closedCount }, locale))}</span></span>`;
            }

            let batchSkipNoticeHtml = '';
            if (!isGroupBusy && skippedRunningIds.length > 0) {
              const closedTail =
                skippedClosedIds.length > 0
                  ? t('mcp.batchSkipClosedTail', { count: skippedClosedIds.length }, locale)
                  : '';
              const noticeMsg = t(
                'mcp.batchSkipRunningNotice',
                {
                  reconnected: reconnectedTotal,
                  skippedRunning: skippedRunningIds.length,
                  closedTail,
                  running: runningCount,
                },
                locale,
              );
              batchSkipNoticeHtml = `
                <div class="proc-notice-line is-warn" data-el="batch-skip-notice" role="status">
                  <span>${esc(noticeMsg)}</span>
                </div>
              `;
            } else if (!isGroupBusy && skippedClosedIds.length > 0 && reconnectedTotal > 0) {
              const noticeMsg = t(
                'mcp.batchSkipClosedNotice',
                { reconnected: reconnectedTotal, skippedClosed: skippedClosedIds.length },
                locale,
              );
              batchSkipNoticeHtml = `
                <div class="proc-notice-line" data-el="batch-skip-closed-notice" role="status">
                  <span>${esc(noticeMsg)}</span>
                </div>
              `;
            }

            const agentById = new Map(agents.map((a) => [a.agent_id, a]));
            const failHtml = failedList
              .map((f) => {
                const failedAgent = agentById.get(f.agent_id);
                const retryAsInterrupt = failedAgent?.status === 'running';
                return `
                  <div class="inline-error-box inline-error-compact" data-el="batch-mcp-fail" role="alert">
                    <div class="inline-error-text">
                      <span class="error-icon-wrap">${ICONS.alert}</span>
                      <div>
                        ${f.code ? `<span class="mono error-code-label">${esc(f.code)}</span> ` : ''}
                        <span><strong>${esc(f.agent_name || f.agent_id)}</strong>: ${esc(f.message || t('mcp.batchFailFallback', {}, locale))}</span>
                      </div>
                    </div>
                    <button
                      class="btn btn-outline btn-xs"
                      ${retryAsInterrupt ? `data-batch-mcp-interrupt="${esc(g.name)}"` : `data-batch-mcp-idle="${esc(g.name)}"`}
                      type="button"
                      ${anyBusy ? 'disabled' : ''}
                    >
                      ${ICONS.refresh}<span>${esc(retryAsInterrupt ? t('mcp.retryInterruptResume', {}, locale) : t('common.retry', {}, locale))}</span>
                    </button>
                  </div>
                `;
              })
              .join('');

            const hintText =
              runningCount > 0
                ? t('mcp.batchHintRunning', {}, locale)
                : idleCount === 0 && stoppedCount > 0
                  ? t('mcp.batchHintAllStopped', {}, locale)
                  : idleCount === 0 && closedCount > 0
                    ? t('mcp.batchHintAllClosed', {}, locale)
                    : t('mcp.batchHintIdle', {}, locale);

            return `
              <div class="mcp-ctrl-row" data-batch-mcp-row="${esc(g.name)}">
                <div class="mcp-ctrl-top">
                  <div class="mcp-ctrl-id">
                    <span class="mcp-ctrl-name mono truncate" title="${esc(g.name)}">${esc(g.name)}</span>
                    ${renderMountSourceTag(g, locale)}
                    <span class="source-tag">${esc(g.transport || 'stdio')}</span>
                  </div>
                  ${summaryBadge}
                </div>

                ${
                  g.command_summary
                    ? `<span class="mcp-ctrl-cmd mono truncate" title="${esc(g.command_summary)}">${esc(g.command_summary)}</span>`
                    : ''
                }

                <div class="batch-agent-chips">
                  ${agents
                    .map((a) => {
                      const isStopped = a.enabled === false || a.connection_state === 'stopped';
                      let chipCls = '';
                      let statusWord = t('mcp.chipIdle', {}, locale);
                      if (a.connection_state === 'error') {
                        chipCls = 'is-error';
                        statusWord = t('mcp.chipFailed', {}, locale);
                      } else if (a.connection_state === 'reconnecting') {
                        chipCls = 'is-running';
                        statusWord = t('mcp.chipSyncing', {}, locale);
                      } else if (a.status === 'closed') {
                        chipCls = 'is-closed';
                        statusWord = t('mcp.chipClosed', {}, locale);
                      } else if (isStopped) {
                        chipCls = 'is-closed';
                        statusWord = t('mcp.chipStopped', {}, locale);
                      } else if (a.status === 'running') {
                        chipCls = 'is-running';
                        statusWord = t('mcp.chipRunning', {}, locale);
                      }
                      const displayName = a.agent_name || a.agent_id;
                      const chipTitle = `${a.project_name ? `${a.project_name} / ` : ''}${displayName} (${statusWord})`;
                      return `<span class="batch-agent-chip ${chipCls}" title="${esc(chipTitle)}"><span class="chip-dot" aria-hidden="true"></span><span class="truncate">${esc(displayName)}</span><span class="field-hint">· ${esc(statusWord)}</span></span>`;
                    })
                    .join('')}
                </div>

                <div class="mcp-ctrl-foot">
                  <span class="field-hint truncate">${esc(hintText)}</span>
                  <div class="mcp-ctrl-actions">
                    <button
                      class="btn btn-outline btn-xs ${busyIdle ? 'spin' : ''}"
                      data-batch-mcp-idle="${esc(g.name)}"
                      type="button"
                      title="${esc(t('mcp.batchIdleTitle', { name: g.name }, locale))}"
                      ${anyBusy || idleCount === 0 ? 'disabled' : ''}
                    >${ICONS.refresh}<span>${esc(busyIdle ? t('mcp.stateSyncing', {}, locale) : t('mcp.batchIdleBtn', { count: idleCount }, locale))}</span></button>
                    ${
                      runningCount > 0
                        ? `
                          <button
                            class="btn btn-warning-outline btn-xs ${busyRun ? 'spin' : ''}"
                            data-batch-mcp-interrupt="${esc(g.name)}"
                            type="button"
                            title="${esc(t('mcp.batchInterruptTitle', { name: g.name }, locale))}"
                            ${anyBusy ? 'disabled' : ''}
                          >${ICONS.fastForward}<span>${esc(busyRun ? t('mcp.batchInterruptBusy', {}, locale) : t('mcp.batchInterruptBtn', { count: runningCount }, locale))}</span></button>
                        `
                        : ''
                    }
                  </div>
                </div>

                ${batchSkipNoticeHtml}
                ${failHtml}
              </div>
            `;
          })
          .join('')}
      </div>
    `;
  }

  // Transient notice & action error placed BELOW .list-box => ZERO row jitter!
  let transientHtml = '';
  if (actionError) {
    transientHtml = `
      <div class="inline-error-box inline-error-compact" data-el="mcps-runtime-action-error" role="alert">
        <div class="inline-error-text">
          <span class="error-icon-wrap">${ICONS.alert}</span>
          <div>
            ${actionError.code ? `<span class="mono error-code-label">${esc(actionError.code)}</span> ` : ''}
            <span>${esc(actionError.message)}</span>
          </div>
        </div>
        <button class="btn btn-ghost btn-xs" data-action="dismiss-mcps-runtime-error" type="button" aria-label="${esc(t('mcp.batchDismissErrorAria', {}, locale))}">
          ${ICONS.close}
        </button>
      </div>
    `;
  } else if (actionNotice) {
    transientHtml = `
      <div class="proc-notice-line" data-el="mcps-runtime-notice" role="status">
        <span>${esc(actionNotice)}</span>
        <button class="btn btn-ghost btn-xs" data-action="dismiss-mcps-runtime-notice" type="button">${esc(t('common.gotIt', {}, locale))}</button>
      </div>
    `;
  }

  return `
    <section class="drawer-section" data-section="runtime-mcps-batch" aria-label="${esc(batchTitle)}">
      ${headHtml}
      ${bodyHtml}
      ${transientHtml}
    </section>
  `;
}

/**
 * Click delegation for Batch-by-MCP-Name section inside Runtime & Quota drawer.
 */
export function handleBatchMcpClick(btn, _state, callbacks) {
  if (btn.dataset.action === 'refresh-mcps-runtime') {
    callbacks.onRefreshMcpsRuntime?.({ force: true });
    return true;
  }
  if (btn.dataset.batchMcpIdle) {
    if (btn.disabled) return true;
    callbacks.onBatchReconnectMcp?.(btn.dataset.batchMcpIdle, {
      interrupt: false,
      onlyRunning: false,
    });
    return true;
  }
  if (btn.dataset.batchMcpInterrupt) {
    if (btn.disabled) return true;
    callbacks.onBatchReconnectMcp?.(btn.dataset.batchMcpInterrupt, {
      interrupt: true,
      onlyRunning: true,
    });
    return true;
  }
  if (btn.dataset.action === 'dismiss-mcps-runtime-notice') {
    callbacks.onDismissMcpsRuntimeNotice?.();
    return true;
  }
  if (btn.dataset.action === 'dismiss-mcps-runtime-error') {
    callbacks.onDismissMcpsRuntimeError?.();
    return true;
  }
  return false;
}
