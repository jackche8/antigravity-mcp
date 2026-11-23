/**
 * Pure UI component: Right live workspace (header, telemetry, turn stream, composer).
 * Data in via `state`, user intents out via `callbacks`. No network or stream code.
 */

import {
  ICONS,
  TOOL_STATUS_META,
  formatDurationMs,
  formatNumber,
  formatShortTime,
  renderOriginBadge,
  renderStatusBadge,
} from './icons.js';
import { esc, renderMarkdown } from './markdown.js';

export const DEFAULT_THINKING_EXPANDED = true;

const mountedCtx = new WeakMap();

export function computeTokenMeter(usage) {
  const input = Math.max(0, Number(usage?.input) || 0);
  const output = Math.max(0, Number(usage?.output) || 0);
  const thinking = Math.max(0, Number(usage?.thinking) || 0);
  const limit = Math.max(0, Number(usage?.limit) || 0);
  const total = input + output + thinking;
  const hasLimit = limit > 0;
  const pct = hasLimit ? Math.min(100, Math.round((total / limit) * 100)) : 0;
  return {
    input,
    output,
    thinking,
    total,
    limit,
    hasLimit,
    pct,
    warn: hasLimit && pct > 80,
  };
}

function isTraceExpanded(state, key, defaultExpanded) {
  if (state.expandedTraceIds instanceof Set && state.expandedTraceIds.has(key)) {
    return true;
  }
  if (state.collapsedTraceIds instanceof Set && state.collapsedTraceIds.has(key)) {
    return false;
  }
  return Boolean(defaultExpanded);
}

function bindWorkspaceEvents(container) {
  container.addEventListener('click', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    const { state, callbacks } = ctx;
    const btn = event.target.closest('button');
    if (!btn) return;

    if (btn.dataset.action === 'toggle-rail') {
      callbacks.onToggleMobileRail?.();
      return;
    }
    if (btn.dataset.action === 'open-create') {
      callbacks.onOpenCreate?.();
      return;
    }
    if (btn.dataset.action === 'reconnect') {
      callbacks.onReconnect?.();
      return;
    }
    if (btn.dataset.action === 'dismiss-composer-error') {
      callbacks.onDismissComposerError?.();
      return;
    }
    if (btn.dataset.openInspector) {
      callbacks.onOpenInspector?.(btn.dataset.openInspector);
      return;
    }
    if (btn.dataset.cancelAgent) {
      callbacks.onCancelAgent?.(btn.dataset.cancelAgent);
      return;
    }
    if (btn.dataset.reopenAgent) {
      callbacks.onReopenAgent?.(btn.dataset.reopenAgent);
      return;
    }
    if (btn.dataset.copyText !== undefined) {
      callbacks.onCopyText?.(btn.dataset.copyText, btn.dataset.copyLabel || '命令');
      return;
    }
    if (btn.dataset.toggleThinking) {
      const sepIdx = btn.dataset.toggleThinking.indexOf('::');
      if (sepIdx > 0) {
        const turnId = btn.dataset.toggleThinking.slice(0, sepIdx);
        const thId = btn.dataset.toggleThinking.slice(sepIdx + 2);
        callbacks.onToggleThinking?.(turnId, thId);
      }
      return;
    }
    if (btn.dataset.toggleTool) {
      const sepIdx = btn.dataset.toggleTool.indexOf('::');
      if (sepIdx > 0) {
        const turnId = btn.dataset.toggleTool.slice(0, sepIdx);
        const tcId = btn.dataset.toggleTool.slice(sepIdx + 2);
        callbacks.onToggleToolCall?.(turnId, tcId);
      }
      return;
    }
    if (btn.dataset.retryTurn) {
      const sepIdx = btn.dataset.retryTurn.indexOf('::');
      if (sepIdx > 0) {
        const agentId = btn.dataset.retryTurn.slice(0, sepIdx);
        const turnId = btn.dataset.retryTurn.slice(sepIdx + 2);
        callbacks.onRetryTurn?.(agentId, turnId);
      }
      return;
    }
    if (btn.dataset.action === 'send-message') {
      const agent = state.selectedAgent;
      const textarea = container.querySelector('[data-el="composer-input"]');
      if (!agent || !textarea) return;
      const interrupt = state.composer?.interrupt !== false;
      const wait = Boolean(state.composer?.wait);
      callbacks.onSendMessage?.(agent.agent_id, {
        prompt: textarea.value,
        interrupt,
        wait,
      });
    }
  });

  container.addEventListener('input', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    if (event.target.dataset.el === 'composer-input') {
      ctx.callbacks.onDraftChange?.(event.target.value);
    }
  });

  container.addEventListener('change', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    if (event.target.dataset.el === 'chk-interrupt') {
      ctx.callbacks.onToggleInterrupt?.(event.target.checked);
      return;
    }
    if (event.target.dataset.el === 'chk-wait') {
      ctx.callbacks.onToggleWait?.(event.target.checked);
    }
  });

  container.addEventListener('keydown', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    if (
      event.target.dataset.el === 'composer-input' &&
      (event.ctrlKey || event.metaKey) &&
      event.key === 'Enter'
    ) {
      event.preventDefault();
      const agent = ctx.state.selectedAgent;
      if (!agent || agent.status === 'closed' || ctx.state.composer?.sending) return;
      ctx.callbacks.onSendMessage?.(agent.agent_id, {
        prompt: event.target.value,
        interrupt: ctx.state.composer?.interrupt !== false,
        wait: Boolean(ctx.state.composer?.wait),
      });
    }
  });
}

function renderLoadingWorkspace() {
  return `
    <div class="workspace-header">
      <div class="header-left skel-header-left">
        <div class="skel skel-title-lg"></div>
        <div class="skel skel-line-lg"></div>
      </div>
      <div class="row-actions">
        <div class="skel skel-btn"></div>
      </div>
    </div>
    <div class="telemetry-strip">
      <div class="skel skel-line-md"></div>
      <div class="skel skel-cmd"></div>
    </div>
    <div class="stream-scroll">
      <div class="stream-inner">
        <div class="stack-col-md">
          <div class="skel skel-line-sm"></div>
          <div class="skel skel-block-sm"></div>
          <div class="skel skel-bar-sm"></div>
          <div class="skel skel-block-lg"></div>
        </div>
        <div class="stack-col-md">
          <div class="skel skel-line-sm"></div>
          <div class="skel skel-block-sm"></div>
          <div class="skel skel-block-md"></div>
        </div>
      </div>
    </div>
    <div class="composer-wrap">
      <div class="composer-inner">
        <div class="skel skel-composer"></div>
      </div>
    </div>
  `;
}

function renderEmptyWorkspace() {
  return `
    <header class="workspace-header">
      <div class="header-left">
        <div class="header-title-row">
          <button class="btn btn-ghost btn-sm mobile-menu-btn" data-action="toggle-rail" type="button" aria-label="展开列表">${ICONS.menu}</button>
          <h1 class="agent-heading">常驻 Agent 工作台</h1>
        </div>
      </div>
    </header>
    <div class="center-state">
      <div class="state-icon-box">${ICONS.terminal}</div>
      <h2 class="state-title">还没有正在运行的常驻 Agent</h2>
      <p class="state-desc">上层 MCP 客户端调用 create 后会自动出现在左侧；你也可以直接在此创建一个带自定义提示词、工具白名单和独立目录的常驻 Agent。</p>
      <button class="btn btn-primary" data-action="open-create" type="button">
        ${ICONS.plus}<span>新建第一个常驻 Agent</span>
      </button>
    </div>
  `;
}

function renderErrorWorkspace(state) {
  const endpoint = state.meta?.hub_endpoint || 'http://127.0.0.1:4319';
  const msg = state.error?.message || '无法连接到本地 antigravity-mcp 守护进程。';
  const code = state.error?.code ? `[${state.error.code}] ` : '';

  return `
    <header class="workspace-header">
      <div class="header-left">
        <div class="header-title-row">
          <button class="btn btn-ghost btn-sm mobile-menu-btn" data-action="toggle-rail" type="button" aria-label="展开列表">${ICONS.menu}</button>
          <h1 class="agent-heading">本地 Hub 事件流连接异常</h1>
        </div>
        <div class="header-subrow">
          <span class="meta-item mono">endpoint: ${esc(endpoint)}/api/events</span>
        </div>
      </div>
    </header>
    <div class="center-state">
      <div class="state-icon-box error">${ICONS.alert}</div>
      <h2 class="state-title">无法连接到 antigravity-mcp 本地守护进程</h2>
      <p class="state-desc">${esc(code + msg)}（不会中断已在后台运行的 agy 子进程。）</p>
      <div class="center-actions">
        <button class="btn btn-primary" data-action="reconnect" type="button">
          ${ICONS.refresh}<span>重新连接 Hub</span>
        </button>
        <button class="btn btn-outline" data-copy-text="agy-agent hub status" data-copy-label="诊断命令" type="button">
          ${ICONS.copy}<span>复制诊断命令</span>
        </button>
      </div>
    </div>
  `;
}

function renderTurnHtml(agent, turn, state) {
  const isTurnRunning = turn.status === 'running';
  const isTurnCancelled = turn.status === 'cancelled';

  const thinkingList = Array.isArray(turn.thinking) ? turn.thinking : [];
  const toolCalls = Array.isArray(turn.tool_calls) ? turn.tool_calls : [];

  const thinkingHtml = thinkingList
    .map((th) => {
      const traceKey = `th:${turn.turn_id}:${th.id}`;
      const expanded = isTraceExpanded(state, traceKey, DEFAULT_THINKING_EXPANDED);
      return `
        <div class="trace-item ${th.streaming ? 'running' : ''}">
          <button
            class="trace-toggle"
            data-toggle-thinking="${esc(turn.turn_id)}::${esc(th.id)}"
            type="button"
            aria-expanded="${expanded ? 'true' : 'false'}"
          >
            <span class="trace-toggle-left truncate">
              ${expanded ? ICONS.chevronDown : ICONS.chevronRight}
              ${th.streaming ? '<span class="pulse-dot" aria-hidden="true"></span>' : ICONS.thought}
              <span class="truncate">思考过程 · ${esc(th.summary || '推理中')}</span>
            </span>
            <span class="mono trace-duration">${esc(formatDurationMs(th.duration_ms))}</span>
          </button>
          ${expanded ? `<div class="trace-body trace-thinking-prose">${renderMarkdown(th.content || '')}</div>` : ''}
        </div>
      `;
    })
    .join('');

  const toolsHtml = toolCalls
    .map((tc) => {
      const traceKey = `tc:${turn.turn_id}:${tc.id}`;
      const defaultOpen = tc.status === 'running' || tc.status === 'error';
      const expanded = isTraceExpanded(state, traceKey, defaultOpen);
      const statusLabel = TOOL_STATUS_META[tc.status] || String(tc.status || '');
      const railCls = tc.status === 'running' ? 'running' : tc.status === 'error' ? 'error' : '';
      return `
        <div class="trace-item ${railCls}">
          <button
            class="trace-toggle"
            data-toggle-tool="${esc(turn.turn_id)}::${esc(tc.id)}"
            type="button"
            aria-expanded="${expanded ? 'true' : 'false'}"
          >
            <span class="trace-toggle-left truncate">
              ${expanded ? ICONS.chevronDown : ICONS.chevronRight}
              ${tc.status === 'running' ? '<span class="pulse-dot" aria-hidden="true"></span>' : ICONS.terminal}
              <span class="mono trace-tool-name">${esc(tc.tool_name)}</span>
              <span class="truncate">· ${esc(statusLabel)}</span>
            </span>
            <span class="mono trace-duration">${esc(formatDurationMs(tc.duration_ms))}</span>
          </button>
          ${
            expanded
              ? `
            <div class="trace-body">
              <div class="trace-section-label">调用参数 (Arguments)</div>
              <pre>${esc(tc.args || '（无参数）')}</pre>
              <div class="trace-section-label">执行输出 (Output)</div>
              <pre>${esc(tc.output || (tc.status === 'running' ? '等待输出…' : '（无输出）'))}</pre>
            </div>
          `
              : ''
          }
        </div>
      `;
    })
    .join('');

  const durationText = isTurnRunning
    ? `${formatDurationMs(agent.elapsed_ms || turn.duration_ms)} (进行中)`
    : formatDurationMs(turn.duration_ms);
  const waitCmd = turn.wait_command || `agy-agent wait ${agent.agent_id} --turn ${turn.turn_id}`;
  const hasProse = Boolean(turn.assistant_markdown);
  const showWaitingNote =
    isTurnRunning && !hasProse && thinkingList.length === 0 && toolCalls.length === 0;

  return `
    <article class="turn-block" data-turn-id="${esc(turn.turn_id)}">
      <div class="turn-user">
        <div class="turn-meta-line">
          <div class="turn-meta-left">
            ${renderOriginBadge(turn.source)}
            <span class="mono">${esc(turn.turn_id)}</span>
            <span title="${esc(turn.created_at)}">${esc(formatShortTime(turn.created_at))}</span>
            <span class="mono">· ${esc(durationText)}</span>
          </div>
          <button
            class="btn btn-ghost btn-xs"
            data-copy-text="${esc(waitCmd)}"
            data-copy-label="等待命令"
            type="button"
            title="复制该轮次等待命令"
          >
            ${ICONS.copy}<span class="mono">wait</span>
          </button>
        </div>
        <div class="user-prompt-text">${esc(turn.user_prompt)}</div>
      </div>

      ${thinkingHtml || toolsHtml ? `<div class="trace-stack">${thinkingHtml}${toolsHtml}</div>` : ''}

      ${
        hasProse
          ? `
        <div class="assistant-prose">
          ${renderMarkdown(turn.assistant_markdown)}
          ${isTurnRunning ? '<span class="streaming-cursor" aria-label="输出中"></span>' : ''}
        </div>
      `
          : ''
      }

      ${
        showWaitingNote
          ? `<div class="waiting-note"><span class="pulse-dot" aria-hidden="true"></span><span>正在等待模型输出…</span></div>`
          : ''
      }

      ${
        isTurnCancelled
          ? `<div class="interrupted-note">${ICONS.slash}<span>该轮次已取消/打断，保留已产出轨迹。</span></div>`
          : ''
      }

      ${
        turn.error_detail
          ? `
        <div class="inline-error-box" role="alert">
          <div class="inline-error-text">
            <span class="error-icon-wrap">${ICONS.alert}</span>
            <div>
              <div class="mono error-code-label">${esc(turn.error_detail.code || 'ERROR')}</div>
              <div>${esc(turn.error_detail.message || '执行发生异常')}</div>
            </div>
          </div>
          ${
            turn.error_detail.retryable !== false
              ? `
            <button
              class="btn btn-outline btn-sm"
              data-retry-turn="${esc(agent.agent_id)}::${esc(turn.turn_id)}"
              type="button"
            >
              ${ICONS.refresh}<span>重试本轮</span>
            </button>
          `
              : ''
          }
        </div>
      `
          : ''
      }
    </article>
  `;
}

function renderAgentHeaderHtml(agent) {
  const isRunning = agent.status === 'running';
  const tools = Array.isArray(agent.tools) ? agent.tools : [];

  return `
    <div class="header-left">
      <div class="header-title-row">
        <button class="btn btn-ghost btn-sm mobile-menu-btn" data-action="toggle-rail" type="button" aria-label="展开列表">${ICONS.menu}</button>
        <h1 class="agent-heading truncate" title="${esc(agent.name)}">${esc(agent.name)}</h1>
        ${renderStatusBadge(agent.status)}
        ${renderOriginBadge(agent.created_by)}
      </div>
      <div class="header-subrow">
        <span class="meta-item truncate" title="${esc(agent.cwd)}">${ICONS.folder}<span class="mono truncate">${esc(agent.cwd)}</span></span>
        <span class="meta-item">${ICONS.cpu}<span class="mono">${esc(agent.model)}</span></span>
        <span class="meta-item">${ICONS.wrench}<span>${tools.length === 0 ? '0 工具 (纯对话)' : `${tools.length} 个内置工具`}</span></span>
        <span class="meta-item mono">${esc(agent.agent_id)}</span>
      </div>
    </div>

    <div class="header-actions">
      ${
        isRunning
          ? `<button class="btn btn-danger-outline btn-sm" data-cancel-agent="${esc(agent.agent_id)}" type="button">${ICONS.stop}<span>立即打断</span></button>`
          : ''
      }
      <button class="btn btn-outline btn-sm" data-open-inspector="${esc(agent.agent_id)}" type="button">
        ${ICONS.sliders}<span>配置与详情</span>
      </button>
    </div>
  `;
}

function renderTelemetryHtml(agent, state) {
  const meter = computeTokenMeter(agent.token_usage);
  const turns = Array.isArray(agent.turns) ? agent.turns : [];
  const latestTurn = turns.length > 0 ? turns[turns.length - 1] : null;
  const waitCmd =
    latestTurn?.wait_command ||
    state.latestWaitCommand ||
    (agent.active_turn_id
      ? `agy-agent wait ${agent.agent_id} --turn ${agent.active_turn_id}`
      : `agy-agent wait ${agent.agent_id}`);

  const breakdownTitle = `输入 ${formatNumber(meter.input)} / 输出 ${formatNumber(meter.output)} / 思考 ${formatNumber(meter.thinking)}`;
  const meterText = meter.hasLimit
    ? `${formatNumber(meter.total)} / ${formatNumber(meter.limit)} (${meter.pct}%)`
    : `${formatNumber(meter.total)} tokens`;

  return `
    <div class="token-meter-wrap" title="${esc(breakdownTitle)}">
      <span>Token</span>
      <div class="meter-track"><div class="meter-fill ${meter.warn ? 'warn' : ''}" style="width:${meter.pct}%"></div></div>
      <span class="mono">${esc(meterText)}</span>
    </div>

    <div class="wait-cmd-box">
      <span class="mono wait-cmd-code truncate" title="${esc(waitCmd)}">${esc(waitCmd)}</span>
      <button
        class="btn btn-ghost btn-xs"
        data-copy-text="${esc(waitCmd)}"
        data-copy-label="等待命令"
        type="button"
        title="复制 Shell 等待命令"
      >
        ${ICONS.copy}<span>复制</span>
      </button>
    </div>
  `;
}

function renderStreamContentHtml(agent, state) {
  const turns = Array.isArray(agent.turns) ? agent.turns : [];
  if (state.detailLoading && turns.length === 0) {
    return `
      <div class="stream-inner">
        <div class="stack-col-md">
          <div class="skel skel-line-sm"></div>
          <div class="skel skel-block-sm"></div>
          <div class="skel skel-block-md"></div>
        </div>
      </div>
    `;
  }

  if (turns.length === 0) {
    return `
      <div class="stream-inner">
        <div class="center-state center-state-compact">
          <div class="state-icon-box">${ICONS.terminal}</div>
          <h2 class="state-title">会话已就绪，尚未派发消息</h2>
          <p class="state-desc">在下方输入指令直接与该 Agent 对话，或打开右侧「配置与详情」复制 MCP 调用片段。</p>
        </div>
      </div>
    `;
  }

  return `<div class="stream-inner">${turns.map((t) => renderTurnHtml(agent, t, state)).join('')}</div>`;
}

function renderClosedBannerHtml(agent) {
  if (agent.status !== 'closed') return '';
  return `
    <div class="closed-banner" role="status">
      <span class="closed-banner-text">
        ${ICONS.power}
        <span>该 Agent 已关闭（直接发送消息会返回 409 AGENT_CLOSED）。重新激活后可继续多轮对话。</span>
      </span>
      <button class="btn btn-outline btn-sm" data-reopen-agent="${esc(agent.agent_id)}" type="button">
        ${ICONS.refresh}<span>重新激活 Agent</span>
      </button>
    </div>
  `;
}

function renderComposerErrorHtml(composerError) {
  if (!composerError) return '';
  const code = composerError.code ? `<span class="mono error-code-label">${esc(composerError.code)}</span> ` : '';
  const message = esc(composerError.message || '发送失败');
  return `
    <div class="inline-error-box inline-error-compact" role="alert">
      <div class="inline-error-text">
        <span class="error-icon-wrap">${ICONS.alert}</span>
        <div>${code}<span>${message}</span></div>
      </div>
      <button class="btn btn-ghost btn-xs" data-action="dismiss-composer-error" type="button" aria-label="关闭错误提示">
        ${ICONS.close}
      </button>
    </div>
  `;
}

function mountAgentWorkspaceShell(container) {
  container.dataset.viewMode = 'agent';
  container.innerHTML = `
    <header class="workspace-header" data-region="header"></header>
    <div class="telemetry-strip" data-region="telemetry"></div>
    <section class="stream-scroll" data-region="stream" aria-label="实时对话流"></section>
    <div data-region="closed-banner"></div>
    <footer class="composer-wrap">
      <div class="composer-inner">
        <div data-region="composer-error"></div>
        <div class="composer-box" data-el="composer-box">
          <textarea
            class="composer-textarea"
            data-el="composer-input"
            rows="2"
            aria-label="向当前常驻 Agent 发送指令"
          ></textarea>
          <div class="composer-toolbar">
            <div class="composer-toggles">
              <label class="toggle-check" title="若当前 Agent 正在执行旧轮次，先取消再立即派发新消息">
                <input type="checkbox" data-el="chk-interrupt" />
                <span>打断并发送 (Interrupt &amp; Send)</span>
              </label>
              <label class="toggle-check" title="默认异步派发并立即返回 turn_id 与等待命令；勾选后同步等待结果">
                <input type="checkbox" data-el="chk-wait" />
                <span>同步等待 (wait=true)</span>
              </label>
            </div>
            <div class="composer-actions" data-region="composer-actions"></div>
          </div>
        </div>
      </div>
    </footer>
  `;
}

export function renderWorkspace(container, state, callbacks = {}) {
  if (!container) return;

  if (!mountedCtx.has(container)) {
    bindWorkspaceEvents(container);
  }
  mountedCtx.set(container, { state, callbacks });

  const agents = state.agents || [];
  const agent = state.selectedAgent || null;

  // State 1: Initial loading
  if (state.loading && !agent) {
    container.dataset.viewMode = 'loading';
    container.innerHTML = renderLoadingWorkspace();
    return;
  }

  // State 2: Hub disconnected / top-level error with no loaded agent
  if ((state.error || state.hubStatus === 'error') && !agent && agents.length === 0) {
    container.dataset.viewMode = 'error';
    container.innerHTML = renderErrorWorkspace(state);
    return;
  }

  // State 3: Empty (zero agents)
  if (!agent && agents.length === 0) {
    container.dataset.viewMode = 'empty';
    container.innerHTML = renderEmptyWorkspace();
    return;
  }

  // Fallback: agents exist but none selected
  if (!agent) {
    container.dataset.viewMode = 'unselected';
    container.innerHTML = `
      <header class="workspace-header">
        <div class="header-left">
          <div class="header-title-row">
            <button class="btn btn-ghost btn-sm mobile-menu-btn" data-action="toggle-rail" type="button" aria-label="展开列表">${ICONS.menu}</button>
            <h1 class="agent-heading">常驻 Agent 工作台</h1>
          </div>
        </div>
      </header>
      <div class="center-state">
        <div class="state-icon-box">${ICONS.terminal}</div>
        <h2 class="state-title">未选中常驻 Agent</h2>
        <p class="state-desc">请从左侧列表选择一个 Agent 查看实时流与介入对话。</p>
      </div>
    `;
    return;
  }

  // State 4: Active Agent workspace (mount stable shell to keep composer focus intact on SSE updates)
  if (container.dataset.viewMode !== 'agent') {
    mountAgentWorkspaceShell(container);
  }

  const prevAgentId = container.dataset.activeAgentId || '';
  const switchedAgent = prevAgentId !== agent.agent_id;
  container.dataset.activeAgentId = agent.agent_id;

  const headerEl = container.querySelector('[data-region="header"]');
  if (headerEl) headerEl.innerHTML = renderAgentHeaderHtml(agent);

  const telemetryEl = container.querySelector('[data-region="telemetry"]');
  if (telemetryEl) telemetryEl.innerHTML = renderTelemetryHtml(agent, state);

  const streamEl = container.querySelector('[data-region="stream"]');
  if (streamEl) {
    const distanceFromBottom = streamEl.scrollHeight - streamEl.scrollTop - streamEl.clientHeight;
    const wasNearBottom = distanceFromBottom < 80;
    streamEl.innerHTML = renderStreamContentHtml(agent, state);
    if (switchedAgent || wasNearBottom) {
      streamEl.scrollTop = streamEl.scrollHeight;
    }
  }

  const closedBannerEl = container.querySelector('[data-region="closed-banner"]');
  if (closedBannerEl) closedBannerEl.innerHTML = renderClosedBannerHtml(agent);

  const composerErrEl = container.querySelector('[data-region="composer-error"]');
  if (composerErrEl) composerErrEl.innerHTML = renderComposerErrorHtml(state.composer?.error);

  const isRunning = agent.status === 'running';
  const isClosed = agent.status === 'closed';
  const sending = Boolean(state.composer?.sending);
  const interrupt = state.composer?.interrupt !== false;
  const wait = Boolean(state.composer?.wait);
  const draft = String(state.composer?.draft || '');

  const composerBox = container.querySelector('[data-el="composer-box"]');
  if (composerBox) composerBox.classList.toggle('disabled', isClosed);

  const textarea = container.querySelector('[data-el="composer-input"]');
  if (textarea) {
    textarea.disabled = isClosed || sending;
    textarea.placeholder = isClosed
      ? '当前 Agent 已关闭，请先点击上方「重新激活 Agent」…'
      : isRunning
        ? '输入新指令（已开启“打断并发送”，将先取消当前运行轮次再立即执行）…'
        : '向当前常驻 Agent 发送指令…（Ctrl/Cmd + Enter 发送）';
    if (draft === '' || document.activeElement !== textarea || switchedAgent) {
      if (textarea.value !== draft) textarea.value = draft;
    }
  }

  const chkInterrupt = container.querySelector('[data-el="chk-interrupt"]');
  if (chkInterrupt) {
    chkInterrupt.checked = interrupt;
    chkInterrupt.disabled = isClosed || sending;
  }

  const chkWait = container.querySelector('[data-el="chk-wait"]');
  if (chkWait) {
    chkWait.checked = wait;
    chkWait.disabled = isClosed || sending;
  }

  const actionsEl = container.querySelector('[data-region="composer-actions"]');
  if (actionsEl) {
    const sendLabel = sending
      ? '派发中…'
      : isRunning && interrupt
        ? '打断并发送'
        : '发送指令';
    actionsEl.innerHTML = `
      ${
        isRunning
          ? `<button class="btn btn-danger-outline btn-sm" data-cancel-agent="${esc(agent.agent_id)}" type="button">${ICONS.stop}<span>立即打断</span></button>`
          : ''
      }
      <button
        class="btn btn-primary"
        data-action="send-message"
        type="button"
        ${isClosed || sending ? 'disabled' : ''}
      >
        ${ICONS.send}<span>${esc(sendLabel)}</span>
      </button>
    `;
  }
}
