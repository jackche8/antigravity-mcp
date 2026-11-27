/**
 * Pure UI module: Single-Agent Mounted MCP Control (Inspector drawer),
 * OP-Mode Call Snippet (`agent`/`session`/`mcp`/`hub`), and
 * Batch Reconnect by MCP Name (Runtime & Quota drawer).
 *
 * Strictly consumes authoritative backend payloads (`AgentMcpListResponse` and
 * `McpRuntimeResponse`) without recomputing backend decisions or applying
 * optimistic mutations. Zero network calls, zero localStorage, zero ../biz imports.
 */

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

function renderMountSourceTag(item) {
  if (item.source_kind === 'catalog') {
    return renderMcpSourceBadge(item.catalog_source);
  }
  if (item.source_kind === 'custom') {
    return '<span class="source-tag source-custom">自定义</span>';
  }
  if (item.source_kind === 'inherited') {
    return '<span class="source-tag source-inherited">继承</span>';
  }
  const raw = item.source_kind == null ? '' : String(item.source_kind).trim();
  return raw ? `<span class="source-tag">${esc(raw)}</span>` : '';
}

function renderMcpConnectionBadge(mcp, isPending) {
  if (isPending || mcp.connection_state === 'reconnecting') {
    return '<span class="status-badge running mcp-state-badge" data-el="mcp-state-badge"><span class="pulse-dot" aria-hidden="true"></span><span>重连中…</span></span>';
  }
  if (mcp.connection_state === 'error') {
    return `<span class="status-badge error mcp-state-badge" data-el="mcp-state-badge">${ICONS.alert}<span>连接失败</span></span>`;
  }
  if (mcp.connection_state === 'stopped' || !mcp.enabled) {
    return `<span class="status-badge closed mcp-state-badge" data-el="mcp-state-badge">${ICONS.power}<span>已停用</span></span>`;
  }
  if (mcp.connection_state === 'enabled') {
    return `<span class="status-badge idle mcp-state-badge" data-el="mcp-state-badge">${ICONS.check}<span>已启用</span></span>`;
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

export function buildOpSnippetText(agent, tab = 'send', mcps = []) {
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
          prompt: '继续当前任务并回报进展',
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
  const entry = resolveAgentMcpsEntry(state, agent.agent_id);
  const loading = Boolean(entry?.loading);
  const data = entry?.data || null;
  const fetchError = normalizeErrorObj(entry?.error, '加载 Agent 挂载 MCP 列表失败');
  const actionError = normalizeErrorObj(entry?.actionError, 'MCP 操作失败');
  const actionNotice = String(entry?.actionNotice || '').trim();
  const pending = resolveSingleMcpPending(state.mcpPending, agent.agent_id);

  const agentStatus = data?.agent_status || agent.status;
  const isRunning = agentStatus === 'running';
  const isClosed = agentStatus === 'closed';
  const inheritMcp = data ? Boolean(data.inherit_mcp) : Boolean(agent.inherit_mcp);
  const acpPid = data?.acp_pid ?? null;
  const mcps = Array.isArray(data?.mcps) ? data.mcps : [];
  const wholeLastError = normalizeErrorObj(data?.last_error, 'MCP 预热或连接异常');

  const total = mcps.length;
  const enabledCount = mcps.filter((m) => m.enabled !== false).length;
  const stoppedCount = total - enabledCount;
  const hasAnyError =
    Boolean(wholeLastError) ||
    mcps.some((m) => m.connection_state === 'error' || Boolean(m.last_error));
  const anyReconnecting =
    pending.any || mcps.some((m) => m.connection_state === 'reconnecting');

  if (loading && !data) {
    return `
      <section class="drawer-section" data-section="inspector-mcps" aria-label="已挂载 MCP 服务与连接控制">
        <div class="drawer-section-head">
          <div class="drawer-section-title-col">
            <h3 class="drawer-section-title">已挂载 MCP 服务与连接控制</h3>
            <span class="field-hint mono">正在读取挂载状态…</span>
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
      <section class="drawer-section" data-section="inspector-mcps" aria-label="已挂载 MCP 服务与连接控制">
        <div class="drawer-section-head">
          <div class="drawer-section-title-col">
            <h3 class="drawer-section-title">已挂载 MCP 服务与连接控制</h3>
            <span class="field-hint">加载失败</span>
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
            ${ICONS.refresh}<span>重试</span>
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
          title="打断当前执行回合，重读磁盘 MCP 配置并预热拉起新 agy acp 续跑"
          ${canReconnectAll ? '' : 'disabled'}
        >
          ${ICONS.fastForward}
          <span>${pending.wholeAgent ? '打断重连中…' : '打断并重连续跑'}</span>
        </button>
      `;
    } else {
      headerActionHtml = `
        <button
          class="btn btn-outline btn-xs ${pending.wholeAgent ? 'spin' : ''}"
          data-mcp-reconnect-all="true"
          data-interrupt="false"
          type="button"
          title="重读磁盘最新 MCP 定义，回收旧 agy acp 并立刻预热拉起新进程（保留对话历史）"
          ${canReconnectAll ? '' : 'disabled'}
        >
          ${ICONS.refresh}
          <span>${pending.wholeAgent ? '全部重连中…' : '一键重连全部'}</span>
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
          <span>Agent 运行中：普通启停与重连默认拒 (409 AGENT_BUSY) 防误杀。点击「打断并重连续跑」或单行「打断重连」将显式打断当前回合并沿原会话续跑。</span>
        </span>
      </div>
    `;
  } else if (isClosed) {
    guardBarHtml = `
      <div class="mcp-guard-bar is-closed" data-el="agent-mcp-closed-guard" role="status">
        <span class="mcp-guard-text">
          ${ICONS.power}
          <span>Agent 已关闭：需先点击底部「重新激活」后方可启停或重连 MCP。</span>
        </span>
        <button class="btn btn-outline btn-xs" data-reopen-agent="${esc(agent.agent_id)}" type="button">重新激活</button>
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
          title="执行整机重连以重建预热 agy acp 并清除异常"
          ${isClosed || anyReconnecting ? 'disabled' : ''}
        >
          ${ICONS.refresh}<span>${isRunning ? '打断重试' : '整机重试'}</span>
        </button>
      </div>
    `
    : '';

  let listHtml = '';
  if (total === 0) {
    listHtml = `
      <div class="empty-inline-box is-stack" data-el="agent-mcps-empty">
        <span>当前 Agent 未挂载目录或自定义 MCP（inherit_mcp: ${inheritMcp ? 'true' : 'false'}）。</span>
        <button
          class="btn btn-outline btn-xs"
          data-edit-agent="${esc(agent.agent_id)}"
          type="button"
          ${isClosed ? 'disabled' : ''}
        >${ICONS.plus}<span>编辑配置添加 MCP</span></button>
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

            const toggleLabel = isRowPending ? '处理中…' : isEnabled ? '停止' : '启动';
            const reconnLabel = isRowPending
              ? '重连中…'
              : canInterruptRow
                ? '打断重连'
                : '重连';

            const toggleTitle = isBlocked
              ? `已禁用：${mcp.blocked_reason}`
              : isRunning
                ? 'Agent 运行中，启停默认拒绝 (409 AGENT_BUSY)，请先停止当前回合'
                : isClosed
                  ? '请先重新激活 Agent'
                  : isEnabled
                    ? `停用 ${mcp.name}（保留配置不删记录，立即重连 ACP 生效）`
                    : `启动 ${mcp.name}（重读磁盘配置并预热新 ACP）`;

            const reconnTitle = isBlocked
              ? `已禁用：${mcp.blocked_reason}`
              : !isEnabled
                ? '已停用：点击「启动」后将自动加载并连接'
                : canInterruptRow
                  ? `显式打断当前回合、重读 ${mcp.name} 最新配置并续跑`
                  : `重读 ${mcp.name} 最新配置并立刻预热新 ACP（保留对话历史）`;

            const cmdSummary = String(mcp.command_summary || '').trim();
            const connectedLabel = mcp.connected_at ? formatShortTime(mcp.connected_at) : '';
            const metaParts = [cmdSummary];
            if (isEnabled) {
              if (acpPid != null) metaParts.push(`ACP PID ${acpPid}`);
              if (connectedLabel) metaParts.push(`连接于 ${connectedLabel}`);
            } else {
              metaParts.push('配置已保留，未加载至当前 ACP');
            }
            const metaLine = metaParts.filter(Boolean).join(' · ');

            const rowError = mcp.last_error
              ? normalizeErrorObj(mcp.last_error, '该 MCP 连接或配置解析失败')
              : mcp.connection_state === 'error'
                ? { code: '', message: '该 MCP 连接或配置解析失败，请重试' }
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
                    ${renderMountSourceTag(mcp)}
                    <span class="source-tag">${esc(mcp.transport || 'stdio')}</span>
                    ${isBlocked ? '<span class="source-tag catalog-blocked">防套娃已禁用</span>' : ''}
                  </div>
                  ${renderMcpConnectionBadge(mcp, isRowPending)}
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
                          title="${esc(retryWholeAgent ? '该 MCP 已停用，重试将触发整机重连以重建预热 ACP 并清除异常' : `重试重连 ${mcp.name}`)}"
                          ${anyReconnecting || isClosed || isBlocked ? 'disabled' : ''}
                        >
                          ${ICONS.refresh}<span>${retryWholeAgent ? '整机重试' : '重试'}</span>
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
          <span>${esc(actionNotice || '正在重读磁盘配置并预热新 agy acp 进程（保留对话历史）…')}</span>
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
        <button class="btn btn-ghost btn-xs" data-action="dismiss-agent-mcp-error" type="button" aria-label="关闭 MCP 错误提示">
          ${ICONS.close}
        </button>
      </div>
    `;
  } else if (actionNotice) {
    transientHtml = `
      <div class="proc-notice-line" data-el="agent-mcp-notice" role="status">
        <span>${esc(actionNotice)}</span>
        <button class="btn btn-ghost btn-xs" data-action="dismiss-agent-mcp-notice" type="button">知道了</button>
      </div>
    `;
  }

  return `
    <section class="drawer-section" data-section="inspector-mcps" aria-label="已挂载 MCP 服务与连接控制">
      <div class="drawer-section-head">
        <div class="drawer-section-title-col">
          <h3 class="drawer-section-title">已挂载 MCP 服务与连接控制</h3>
          <span class="field-hint mono">共 ${total} 项 · ${enabledCount} 启用 / ${stoppedCount} 停用 · inherit_mcp: ${inheritMcp ? 'true' : 'false'}</span>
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
  const entry = resolveAgentMcpsEntry(state, agent.agent_id);
  const mcps = Array.isArray(entry?.data?.mcps) ? entry.data.mcps : [];
  const activeTab =
    state.drawer?.opSnippetTab || localUi?.opSnippetTab || 'send';
  const snippet = buildOpSnippetText(agent, activeTab, mcps);
  const isCopied = Boolean(localUi?.copiedOpSnippet);

  return `
    <div class="kv-row" data-section="inspector-op-snippet">
      <div class="snippet-head">
        <span class="kv-key">MCP 调用片段（OP 指令模式 · 4 工具）</span>
        <div class="snippet-tabs" role="tablist" aria-label="OP 片段示例切换">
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
          data-copy-label="OP 调用片段"
          data-action="copy-op-snippet"
          type="button"
        >
          ${isCopied ? ICONS.check : ICONS.copy}
          <span>${isCopied ? '已复制 OP 调用片段' : '复制 OP 调用片段'}</span>
        </button>
        <span class="field-hint">支持 agent / session / mcp / hub 四个领域 OP 工具（均含 op="help"）</span>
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
    callbacks.onCopyText?.(btn.dataset.copyText, btn.dataset.copyLabel || 'OP 调用片段');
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
export function renderBatchMcpSection(mcpsRuntimeState, mcpPending) {
  const loading = Boolean(mcpsRuntimeState?.loading);
  const data = mcpsRuntimeState?.data || null;
  const fetchError = normalizeErrorObj(mcpsRuntimeState?.error, '查询按 MCP 名称汇总状态失败');
  const actionError = normalizeErrorObj(mcpsRuntimeState?.actionError, '批量重连 MCP 失败');
  const actionNotice = String(mcpsRuntimeState?.actionNotice || '').trim();
  const groups = Array.isArray(data?.items) ? data.items : [];
  const totalGroups = Number(data?.total ?? groups.length) || 0;
  const anyBusy = hasAnyBatchMcpPending(mcpPending);

  const headHtml = `
    <div class="drawer-section-head">
      <div class="drawer-section-title-col">
        <h3 class="drawer-section-title">按 MCP 名称批量重连</h3>
        <span class="field-hint">更新公共 MCP 代码后按名称一键刷新所有受影响常驻 Agent（共 ${totalGroups} 个 MCP）</span>
      </div>
      <button
        class="btn btn-ghost btn-xs ${loading ? 'spin' : ''}"
        data-action="refresh-mcps-runtime"
        type="button"
        ${loading || anyBusy ? 'disabled' : ''}
      >
        ${ICONS.refresh}<span>${loading ? '刷新中…' : '刷新'}</span>
      </button>
    </div>
  `;

  if (loading && !data) {
    return `
      <section class="drawer-section" data-section="runtime-mcps-batch" aria-label="按 MCP 名称批量重连">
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
      <section class="drawer-section" data-section="runtime-mcps-batch" aria-label="按 MCP 名称批量重连">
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
            ${ICONS.refresh}<span>重试</span>
          </button>
        </div>
      </section>
    `;
  }

  let bodyHtml = '';
  if (groups.length === 0) {
    bodyHtml = `
      <div class="empty-inline-box" data-el="mcps-runtime-empty">
        <span>当前所有常驻 Agent 均未挂载外部 MCP Server；在任意 Agent 的配置中勾选目录或自定义 MCP 后，可在此按名称批量重连。</span>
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

            let summaryBadge = `<span class="status-badge">${totalAgents} 挂载</span>`;
            if (isGroupBusy) {
              summaryBadge =
                '<span class="status-badge running"><span class="pulse-dot" aria-hidden="true"></span><span>批量重连中…</span></span>';
            } else if (errorCount > 0 || failedList.length > 0) {
              summaryBadge = `<span class="status-badge error">${ICONS.alert}<span>${Math.max(errorCount, failedList.length)} 失败</span></span>`;
            } else if (runningCount > 0) {
              summaryBadge = `<span class="status-badge warning">${ICONS.alert}<span>${idleCount} 空闲 / ${runningCount} 运行中</span></span>`;
            } else if (idleCount > 0) {
              summaryBadge = `<span class="status-badge idle">${ICONS.check}<span>${idleCount} 空闲${stoppedCount > 0 ? ` · ${stoppedCount} 停用` : ''}</span></span>`;
            } else if (stoppedCount > 0) {
              summaryBadge = `<span class="status-badge closed">${ICONS.power}<span>${stoppedCount} 已停用</span></span>`;
            } else if (closedCount > 0) {
              summaryBadge = `<span class="status-badge closed">${ICONS.power}<span>${closedCount} 已关闭</span></span>`;
            }

            let batchSkipNoticeHtml = '';
            if (!isGroupBusy && skippedRunningIds.length > 0) {
              const closedTail =
                skippedClosedIds.length > 0
                  ? `（另跳过 ${skippedClosedIds.length} 个已关闭）`
                  : '';
              batchSkipNoticeHtml = `
                <div class="proc-notice-line is-warn" data-el="batch-skip-notice" role="status">
                  <span>已重连 ${reconnectedTotal} 个 Agent；${skippedRunningIds.length} 个运行中 Agent 已按保护策略跳过 (409 AGENT_BUSY)${closedTail}，如需刷新请点「打断续跑 (${runningCount})」。</span>
                </div>
              `;
            } else if (!isGroupBusy && skippedClosedIds.length > 0 && reconnectedTotal > 0) {
              batchSkipNoticeHtml = `
                <div class="proc-notice-line" data-el="batch-skip-closed-notice" role="status">
                  <span>已重连 ${reconnectedTotal} 个 Agent；${skippedClosedIds.length} 个已关闭 Agent 已跳过。</span>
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
                        <span><strong>${esc(f.agent_name || f.agent_id)}</strong>：${esc(f.message || '重连失败')}</span>
                      </div>
                    </div>
                    <button
                      class="btn btn-outline btn-xs"
                      ${retryAsInterrupt ? `data-batch-mcp-interrupt="${esc(g.name)}"` : `data-batch-mcp-idle="${esc(g.name)}"`}
                      type="button"
                      ${anyBusy ? 'disabled' : ''}
                    >
                      ${ICONS.refresh}<span>${retryAsInterrupt ? '重试打断续跑' : '重试'}</span>
                    </button>
                  </div>
                `;
              })
              .join('');

            const hintText =
              runningCount > 0
                ? '默认跳过运行中 (409 AGENT_BUSY)'
                : idleCount === 0 && stoppedCount > 0
                  ? '所有挂载该 MCP 的活跃 Agent 均已停用此项'
                  : idleCount === 0 && closedCount > 0
                    ? '挂载该 MCP 的 Agent 均已关闭'
                    : '重读磁盘配置并立刻预热新 ACP，保留历史';

            return `
              <div class="mcp-ctrl-row" data-batch-mcp-row="${esc(g.name)}">
                <div class="mcp-ctrl-top">
                  <div class="mcp-ctrl-id">
                    <span class="mcp-ctrl-name mono truncate" title="${esc(g.name)}">${esc(g.name)}</span>
                    ${renderMountSourceTag(g)}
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
                      let statusWord = '空闲';
                      if (a.connection_state === 'error') {
                        chipCls = 'is-error';
                        statusWord = '失败';
                      } else if (a.connection_state === 'reconnecting') {
                        chipCls = 'is-running';
                        statusWord = '重连中';
                      } else if (a.status === 'closed') {
                        chipCls = 'is-closed';
                        statusWord = '已关闭';
                      } else if (isStopped) {
                        chipCls = 'is-closed';
                        statusWord = '已停用';
                      } else if (a.status === 'running') {
                        chipCls = 'is-running';
                        statusWord = '运行中';
                      }
                      const displayName = a.agent_name || a.agent_id;
                      const chipTitle = `${a.project_name ? `${a.project_name} / ` : ''}${displayName} (${statusWord})`;
                      return `<span class="batch-agent-chip ${chipCls}" title="${esc(chipTitle)}"><span class="chip-dot" aria-hidden="true"></span><span class="truncate">${esc(displayName)}</span><span class="field-hint">· ${statusWord}</span></span>`;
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
                      title="重连所有挂载 ${esc(g.name)} 的空闲启用 Agent（跳过运行中与已关闭）"
                      ${anyBusy || idleCount === 0 ? 'disabled' : ''}
                    >${ICONS.refresh}<span>${busyIdle ? '重连中…' : `重连空闲 (${idleCount})`}</span></button>
                    ${
                      runningCount > 0
                        ? `
                          <button
                            class="btn btn-warning-outline btn-xs ${busyRun ? 'spin' : ''}"
                            data-batch-mcp-interrupt="${esc(g.name)}"
                            type="button"
                            title="显式打断挂载 ${esc(g.name)} 的运行中 Agent，重读配置拉起新 ACP 并沿原会话续跑"
                            ${anyBusy ? 'disabled' : ''}
                          >${ICONS.fastForward}<span>${busyRun ? '打断续跑中…' : `打断续跑 (${runningCount})`}</span></button>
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
        <button class="btn btn-ghost btn-xs" data-action="dismiss-mcps-runtime-error" type="button" aria-label="关闭批量重连错误提示">
          ${ICONS.close}
        </button>
      </div>
    `;
  } else if (actionNotice) {
    transientHtml = `
      <div class="proc-notice-line" data-el="mcps-runtime-notice" role="status">
        <span>${esc(actionNotice)}</span>
        <button class="btn btn-ghost btn-xs" data-action="dismiss-mcps-runtime-notice" type="button">知道了</button>
      </div>
    `;
  }

  return `
    <section class="drawer-section" data-section="runtime-mcps-batch" aria-label="按 MCP 名称批量重连">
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
