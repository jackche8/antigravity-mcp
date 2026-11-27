/**
 * Pure UI component: Right live workspace (MYAI breadcrumb header, meta/telemetry bar,
 * incremental lightweight conversation stream, strict dual-state Send/Stop composer,
 * anchored quick model switcher / 6-command slash autocomplete / inline /help popovers,
 * and drag-drop/paste/picker file attachment upload).
 * Data in via `state`, user intents out via `callbacks`. Zero network, zero localStorage.
 */

import {
  filterSlashCommands,
  isSlashCommandSubmission,
  renderComposerPopover,
} from './composer_popovers.js';
import { resolveAgentMcpsEntry, resolveSingleMcpPending } from './drawer_mcps.js';
import {
  ICONS,
  formatCompactTokens,
  formatNumber,
  renderOriginBadge,
  renderStatusBadge,
  shortProjectName,
} from './icons.js';
import { esc } from './markdown.js';
import { patchStreamDom } from './stream_renderer.js';

const mountedCtx = new WeakMap();

const COMPOSER_ONLY_REASONS = new Set([
  'upload-state',
  'composer-sending',
  'composer-error',
  'clear-draft',
  'draft-change',
  'popover',
  'model-search',
  'slash-nav',
  'switching-model',
]);

const STREAM_ONLY_REASONS = new Set([
  'toggle-trace',
  'trace-fetch',
  'patch-trace',
  'prepend-older',
  'load-older-state',
  'toggle-compact',
]);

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

function syncRegionHtml(el, nextHtml) {
  if (!el) return;
  if (el.dataset.lastHtml === nextHtml) return;
  el.innerHTML = nextHtml;
  el.dataset.lastHtml = nextHtml;
}

function resolveProjectForAgent(agent, projects) {
  if (!agent) return null;
  for (const item of projects || []) {
    if (!item || typeof item === 'string') continue;
    if (agent.project_id && String(item.project_id) === String(agent.project_id)) {
      return item;
    }
    if (item.cwd && item.cwd === agent.cwd) {
      return item;
    }
  }
  return {
    project_id: agent.project_id || `cwd:${agent.cwd || ''}`,
    name: shortProjectName(agent.cwd),
    cwd: agent.cwd || '',
  };
}

function extractDataTransferHasFiles(dt) {
  if (!dt) return false;
  if (dt.files && dt.files.length > 0) return true;
  if (dt.types && Array.from(dt.types).includes('Files')) return true;
  return false;
}

function dispatchComposerSend(container, ctx) {
  const agent = ctx.state.selectedAgent;
  const textarea = container.querySelector('[data-el="composer-input"]');
  if (!agent || !textarea) return;
  const prompt = textarea.value;
  if (!prompt.trim()) return;

  if (isSlashCommandSubmission(prompt)) {
    ctx.callbacks.onExecuteSlashCommand?.(agent.agent_id, prompt.trim());
    return;
  }

  if (
    agent.status === 'running' ||
    agent.status === 'closed' ||
    ctx.state.composer?.sending ||
    ctx.state.composer?.uploading
  ) {
    return;
  }
  ctx.callbacks.onSendMessage?.(agent.agent_id, { prompt });
}

function bindWorkspaceEvents(container) {
  let imeComposing = false;
  let composerDragDepth = 0;

  container.addEventListener('compositionstart', (event) => {
    const targetEl = event.target?.dataset?.el;
    if (targetEl === 'composer-input' || targetEl === 'model-search-input') {
      imeComposing = true;
    }
  });

  container.addEventListener('compositionend', (event) => {
    const targetEl = event.target?.dataset?.el;
    if (targetEl === 'composer-input' || targetEl === 'model-search-input') {
      imeComposing = false;
    }
  });

  container.addEventListener('click', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    const { state, callbacks } = ctx;
    const agent = state.selectedAgent;
    const popoverOpen = Boolean(state.popover?.type);

    const btn = event.target.closest('button');
    const insidePopover = Boolean(event.target.closest('[data-region="composer-popover"]'));
    const isPopoverTrigger = Boolean(
      btn &&
        (btn.dataset.action === 'toggle-model-popover' ||
          btn.dataset.action === 'toggle-slash-menu'),
    );
    const insideSlashInput =
      state.popover?.type === 'slash' &&
      Boolean(event.target.closest('[data-el="composer-input"]'));

    if (popoverOpen && !insidePopover && !isPopoverTrigger && !insideSlashInput) {
      callbacks.onClosePopover?.();
    }

    if (!btn) return;

    if (btn.dataset.action === 'toggle-rail') {
      callbacks.onToggleMobileRail?.();
      return;
    }
    if (btn.dataset.action === 'open-create') {
      callbacks.onOpenCreate?.();
      return;
    }
    if (btn.dataset.action === 'open-fs-browser') {
      if (callbacks.onOpenFsBrowser) {
        callbacks.onOpenFsBrowser();
      } else {
        callbacks.onOpenCreate?.();
      }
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
    if (btn.dataset.action === 'load-older') {
      if (agent?.agent_id) callbacks.onLoadOlderTurns?.(agent.agent_id);
      return;
    }
    if (btn.dataset.retryTrace) {
      if (agent?.agent_id) callbacks.onRetryTraceDetail?.(agent.agent_id, btn.dataset.retryTrace);
      return;
    }
    if (btn.dataset.toggleCompact) {
      callbacks.onToggleCompactCard?.(btn.dataset.toggleCompact);
      return;
    }
    if (btn.dataset.action === 'toggle-model-popover') {
      callbacks.onToggleModelPopover?.();
      return;
    }
    if (btn.dataset.action === 'toggle-slash-menu') {
      callbacks.onToggleSlashMenu?.();
      return;
    }
    if (btn.dataset.action === 'close-popover') {
      callbacks.onClosePopover?.();
      return;
    }
    if (btn.dataset.action === 'clear-model-search') {
      callbacks.onModelSearchChange?.('');
      return;
    }
    if (btn.dataset.action === 'refresh-models-popover') {
      callbacks.onRefreshModels?.({ force: true });
      return;
    }
    if (btn.dataset.pickModel) {
      if (
        !agent ||
        agent.status === 'running' ||
        agent.status === 'closed' ||
        state.composer?.switchingModel
      ) {
        return;
      }
      callbacks.onSwitchAgentModel?.(agent.agent_id, btn.dataset.pickModel);
      return;
    }
    if (btn.dataset.runSlash) {
      if (btn.disabled) return;
      if (agent?.agent_id) callbacks.onExecuteSlashCommand?.(agent.agent_id, btn.dataset.runSlash);
      return;
    }
    if (btn.dataset.insertSlash) {
      if (agent?.agent_id) {
        callbacks.onInsertSlashCommand?.(agent.agent_id, btn.dataset.insertSlash);
      }
      return;
    }
    if (btn.dataset.revealProject) {
      callbacks.onRevealProject?.(btn.dataset.revealProject);
      return;
    }
    if (btn.dataset.openInspector) {
      callbacks.onOpenInspector?.(btn.dataset.openInspector);
      return;
    }
    if (btn.dataset.openInspectorMcps) {
      callbacks.onOpenInspector?.(btn.dataset.openInspectorMcps, { focusSection: 'mcps' });
      return;
    }
    if (btn.dataset.openHistory) {
      callbacks.onOpenHistory?.(btn.dataset.openHistory);
      return;
    }
    if (btn.dataset.newSession) {
      callbacks.onNewSession?.(btn.dataset.newSession);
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
    if (btn.dataset.action === 'attach-file') {
      if (btn.disabled) return;
      const fileInput = container.querySelector('[data-el="composer-file-input"]');
      if (fileInput) {
        fileInput.value = '';
        fileInput.click();
      }
      return;
    }
    if (btn.dataset.action === 'send-message') {
      dispatchComposerSend(container, ctx);
    }
  });

  container.addEventListener('input', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    if (event.target?.dataset?.el === 'composer-input') {
      ctx.callbacks.onDraftChange?.(event.target.value);
      return;
    }
    if (event.target?.dataset?.el === 'model-search-input') {
      ctx.callbacks.onModelSearchChange?.(event.target.value);
    }
  });

  container.addEventListener('change', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    const agent = ctx.state.selectedAgent;
    if (!agent) return;

    if (event.target?.dataset?.el === 'composer-file-input') {
      const files = Array.from(event.target.files || []);
      event.target.value = '';
      if (files.length === 0 || agent.status === 'running' || agent.status === 'closed') return;
      const textarea = container.querySelector('[data-el="composer-input"]');
      ctx.callbacks.onUploadFiles?.(agent.agent_id, files, {
        selectionStart:
          textarea && typeof textarea.selectionStart === 'number'
            ? textarea.selectionStart
            : (textarea?.value?.length ?? 0),
        selectionEnd:
          textarea && typeof textarea.selectionEnd === 'number'
            ? textarea.selectionEnd
            : (textarea?.value?.length ?? 0),
      });
    }
  });

  container.addEventListener('keydown', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    if (event.isComposing || imeComposing) return;

    const popoverType = ctx.state.popover?.type || null;
    if (event.key === 'Escape' && popoverType) {
      event.preventDefault();
      ctx.callbacks.onClosePopover?.();
      return;
    }

    const targetEl = event.target?.dataset?.el;
    if (targetEl !== 'composer-input') return;

    const agent = ctx.state.selectedAgent;

    if (popoverType === 'slash') {
      const list = filterSlashCommands(event.target.value);
      const rawIdx = Number(ctx.state.popover?.slashSelectedIdx) || 0;
      const idx = list.length > 0 ? Math.max(0, Math.min(rawIdx, list.length - 1)) : 0;

      if (event.key === 'ArrowDown' && list.length > 0) {
        event.preventDefault();
        ctx.callbacks.onSlashNav?.(1);
        return;
      }
      if (event.key === 'ArrowUp' && list.length > 0) {
        event.preventDefault();
        ctx.callbacks.onSlashNav?.(-1);
        return;
      }
      if (event.key === 'Tab' && list.length > 0) {
        event.preventDefault();
        const picked = list[idx];
        if (agent?.agent_id && picked) {
          ctx.callbacks.onInsertSlashCommand?.(agent.agent_id, picked.name);
        }
        return;
      }
      if (event.key === 'Enter' && !event.shiftKey) {
        event.preventDefault();
        if (!agent?.agent_id) return;
        const raw = event.target.value.trim();
        if (list.length > 0 && !raw.includes(' ')) {
          const picked = list[idx];
          const isLocked = agent.status === 'running' || agent.status === 'closed';
          if (picked && !(isLocked && picked.mutating)) {
            ctx.callbacks.onExecuteSlashCommand?.(agent.agent_id, picked.name);
          }
          return;
        }
        if (raw) {
          ctx.callbacks.onExecuteSlashCommand?.(agent.agent_id, raw);
        }
        return;
      }
    }

    // Enter sends, Shift+Enter inserts newline, strictly IME-safe
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault();
      dispatchComposerSend(container, ctx);
    }
  });

  container.addEventListener('paste', (event) => {
    const ctx = mountedCtx.get(container);
    if (!ctx) return;
    if (event.target?.dataset?.el !== 'composer-input') return;
    const agent = ctx.state.selectedAgent;
    if (!agent || agent.status === 'running' || agent.status === 'closed') return;

    const cd = event.clipboardData;
    if (!cd) return;
    const files = [];
    if (cd.files && cd.files.length > 0) {
      for (const f of cd.files) files.push(f);
    } else if (cd.items && cd.items.length > 0) {
      for (const item of cd.items) {
        if (item.kind === 'file') {
          const f = item.getAsFile();
          if (f) files.push(f);
        }
      }
    }
    if (files.length === 0) return;

    event.preventDefault();
    const textarea = event.target;
    ctx.callbacks.onUploadFiles?.(agent.agent_id, files, {
      selectionStart:
        typeof textarea.selectionStart === 'number' ? textarea.selectionStart : textarea.value.length,
      selectionEnd:
        typeof textarea.selectionEnd === 'number' ? textarea.selectionEnd : textarea.value.length,
    });
  });

  // Composer file drag-and-drop with depth counter (zero child flicker, isolated from left rail)
  container.addEventListener('dragenter', (event) => {
    const box = event.target.closest?.('[data-el="composer-box"]');
    if (!box) return;
    const ctx = mountedCtx.get(container);
    const agent = ctx?.state?.selectedAgent;
    if (!agent || agent.status === 'running' || agent.status === 'closed') return;
    if (!extractDataTransferHasFiles(event.dataTransfer)) return;
    event.preventDefault();
    event.stopPropagation();
    composerDragDepth += 1;
    box.classList.add('is-file-dragover');
  });

  container.addEventListener('dragover', (event) => {
    const box = event.target.closest?.('[data-el="composer-box"]');
    if (!box) return;
    const ctx = mountedCtx.get(container);
    const agent = ctx?.state?.selectedAgent;
    if (!agent || agent.status === 'running' || agent.status === 'closed') return;
    if (!extractDataTransferHasFiles(event.dataTransfer)) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
    box.classList.add('is-file-dragover');
  });

  container.addEventListener('dragleave', (event) => {
    const box = event.target.closest?.('[data-el="composer-box"]');
    if (!box || !box.classList.contains('is-file-dragover')) return;
    event.stopPropagation();
    composerDragDepth = Math.max(0, composerDragDepth - 1);
    if (composerDragDepth === 0) {
      box.classList.remove('is-file-dragover');
    }
  });

  container.addEventListener('drop', (event) => {
    const box = event.target.closest?.('[data-el="composer-box"]');
    if (!box) return;
    event.preventDefault();
    event.stopPropagation();
    composerDragDepth = 0;
    box.classList.remove('is-file-dragover');

    const ctx = mountedCtx.get(container);
    const agent = ctx?.state?.selectedAgent;
    if (!agent || agent.status === 'running' || agent.status === 'closed') return;
    const files = Array.from(event.dataTransfer?.files || []);
    if (files.length === 0) return;

    const textarea = container.querySelector('[data-el="composer-input"]');
    ctx.callbacks.onUploadFiles?.(agent.agent_id, files, {
      selectionStart:
        textarea && typeof textarea.selectionStart === 'number'
          ? textarea.selectionStart
          : (textarea?.value?.length ?? 0),
      selectionEnd:
        textarea && typeof textarea.selectionEnd === 'number'
          ? textarea.selectionEnd
          : (textarea?.value?.length ?? 0),
    });
  });
}

function renderLoadingWorkspace() {
  return `
    <div class="ws-topbar">
      <div class="skel skel-title-lg"></div>
      <div class="skel skel-line-lg"></div>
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
    <header class="ws-topbar">
      <div class="ws-topbar-row">
        <div class="ws-topbar-left">
          <button class="icon-btn mobile-menu-btn" data-action="toggle-rail" type="button" aria-label="展开项目树">${ICONS.menu}</button>
          <h1 class="agent-heading">常驻 Agent 工作台</h1>
        </div>
      </div>
    </header>
    <div class="center-state">
      <div class="state-icon-box">${ICONS.folder}</div>
      <h2 class="state-title">尚未选择项目或常驻 Agent</h2>
      <p class="state-desc">将本地项目目录拖入左侧，或点击下方按钮添加项目目录并启动常驻 Agent；上层 MCP 客户端创建的 Agent 也会实时同步显示。</p>
      <div class="center-actions">
        <button class="btn btn-primary" data-action="open-fs-browser" type="button">
          ${ICONS.plus}<span>浏览并添加项目</span>
        </button>
        <button class="btn btn-outline" data-action="open-create" type="button">
          <span>直接新建 Agent</span>
        </button>
      </div>
    </div>
  `;
}

function renderErrorWorkspace(state) {
  const endpoint = state.meta?.hub_endpoint || 'http://127.0.0.1:4319';
  const msg = state.error?.message || '无法连接到本地 antigravity-mcp 守护进程。';
  const code = state.error?.code ? `[${state.error.code}] ` : '';

  return `
    <header class="ws-topbar">
      <div class="ws-topbar-row">
        <div class="ws-topbar-left">
          <button class="icon-btn mobile-menu-btn" data-action="toggle-rail" type="button" aria-label="展开项目树">${ICONS.menu}</button>
          <h1 class="agent-heading">本地 Hub 事件流连接异常</h1>
        </div>
      </div>
      <div class="ws-meta-row">
        <span class="meta-chip mono truncate">endpoint: ${esc(endpoint)}/api/events</span>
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

function resolveTopbarMcpDisplay(agent, state) {
  const entry = resolveAgentMcpsEntry(state, agent.agent_id);
  const pending = resolveSingleMcpPending(state.mcpPending, agent.agent_id);
  const data = entry?.data || null;

  let total = 0;
  let enabledCount = 0;
  let errCount = 0;
  let hasError = Boolean(entry?.error) || Boolean(entry?.actionError);
  let isReconnecting = pending.any;

  if (data) {
    const mcps = Array.isArray(data.mcps) ? data.mcps : [];
    total = mcps.length;
    enabledCount = mcps.filter((m) => m.enabled !== false).length;
    errCount = mcps.filter((m) => m.connection_state === 'error' || Boolean(m.last_error)).length;
    if (data.last_error) hasError = true;
    if (mcps.some((m) => m.connection_state === 'reconnecting')) isReconnecting = true;
  } else {
    const catRefs = Array.isArray(agent.catalog_refs) ? agent.catalog_refs : [];
    const srvList = Array.isArray(agent.mcp_servers) ? agent.mcp_servers : [];
    total = catRefs.length + srvList.length;
    enabledCount =
      catRefs.filter((r) => r?.enabled !== false).length +
      srvList.filter((s) => s?.enabled !== false).length;
  }

  if (isReconnecting) {
    return {
      cls: 'is-reconnecting',
      icon: '<span class="pulse-dot" aria-hidden="true"></span>',
      label: 'MCP 重连中…',
    };
  }
  if (errCount > 0 || hasError) {
    return {
      cls: 'is-error',
      icon: ICONS.alert,
      label: errCount > 0 ? `MCP ${errCount} 异常` : 'MCP 异常',
    };
  }
  return {
    cls: '',
    icon: ICONS.plug,
    label: total === 0 ? '0 MCP' : `MCP ${enabledCount}/${total}`,
  };
}

function renderTopbarHtml(agent, state) {
  const proj = resolveProjectForAgent(agent, state.projects);
  const tools = Array.isArray(agent.tools) ? agent.tools : [];
  const mcpDisplay = resolveTopbarMcpDisplay(agent, state);
  const isLocked = agent.status === 'running' || agent.status === 'closed';
  const sessionTitle = agent.active_session_title || '当前对话';
  const meter = computeTokenMeter(agent.token_usage);
  const turns = Array.isArray(agent.turns) ? agent.turns : [];
  const latestTurn = turns.length > 0 ? turns[turns.length - 1] : null;
  const waitCmd =
    latestTurn?.wait_command ||
    state.latestWaitCommand ||
    (agent.active_turn_id
      ? `agy-agent wait ${agent.agent_id} --turn ${agent.active_turn_id}`
      : `agy-agent wait ${agent.agent_id}`);
  const isCopied = Boolean(state.copiedWaitCommand && state.copiedWaitCommand === waitCmd);

  const breakdownTitle = `输入 ${formatNumber(meter.input)} / 输出 ${formatNumber(meter.output)} / 思考 ${formatNumber(meter.thinking)}`;
  const meterText = meter.hasLimit
    ? `${formatCompactTokens(meter.total)} / ${formatCompactTokens(meter.limit)}`
    : `${formatCompactTokens(meter.total)} tok`;

  return `
    <div class="ws-topbar-row">
      <div class="ws-topbar-left">
        <button class="icon-btn mobile-menu-btn" data-action="toggle-rail" type="button" aria-label="展开项目树">${ICONS.menu}</button>

        <nav class="mx-crumbs" aria-label="当前位置">
          <button
            class="mx-crumb"
            type="button"
            data-reveal-project="${esc(proj.project_id)}"
            title="${esc(proj.name)} · ${esc(proj.cwd)}"
          >
            <span class="tree-folder-ico" aria-hidden="true">${ICONS.folder}</span>
            <span class="mx-crumb-label">${esc(proj.name)}</span>
          </button>
          <span class="mx-crumb-sep" aria-hidden="true">›</span>
          <button
            class="mx-crumb"
            type="button"
            data-open-inspector="${esc(agent.agent_id)}"
            title="查看 Agent 配置与 MCP"
          >
            <span class="mx-crumb-ava" aria-hidden="true">${esc(String(agent.name || '?').slice(0, 1))}</span>
            <span class="mx-crumb-label">${esc(agent.name)}</span>
          </button>
          <span class="mx-crumb-sep" aria-hidden="true">›</span>
          <button
            id="btnOpenHistory"
            class="mx-crumb is-session"
            type="button"
            data-open-history="${esc(agent.agent_id)}"
            title="搜索并切换当前 Agent 的历史对话"
          >
            <span class="mx-crumb-label">${esc(sessionTitle)}</span>
            ${ICONS.chevronDown}
          </button>
        </nav>

        <button
          id="btnNewSession"
          class="btn btn-outline btn-xs"
          type="button"
          data-new-session="${esc(agent.agent_id)}"
          title="为当前 Agent 开启新对话"
          ${isLocked ? 'disabled' : ''}
        >
          ${ICONS.plus}<span>新对话</span>
        </button>
      </div>

      <div class="ws-topbar-right">
        ${renderStatusBadge(agent.status)}
        ${renderOriginBadge(agent.created_by)}
        <button
          id="btnOpenInspector"
          class="btn btn-outline btn-xs"
          data-open-inspector="${esc(agent.agent_id)}"
          type="button"
          title="查看 Agent 配置、提示词与 MCP"
        >
          ${ICONS.sliders}<span>配置</span>
        </button>
      </div>
    </div>

    <div class="ws-meta-row">
      <div class="ws-meta-facts">
        <span class="meta-chip mono truncate" data-el="topbar-model" title="模型：${esc(agent.model)}">${esc(agent.model)}</span>
        <span class="meta-sep" aria-hidden="true">·</span>
        <span class="meta-chip mono truncate" title="工作目录：${esc(agent.cwd)}">${esc(agent.cwd)}</span>
        <span class="meta-sep" aria-hidden="true">·</span>
        <span class="meta-chip truncate">${tools.length === 0 ? '纯对话 (0 工具)' : `${tools.length} 内置工具`}</span>
        <span class="meta-sep" aria-hidden="true">·</span>
        <button
          id="btnOpenInspectorMcps"
          class="meta-mcp-link mono ${mcpDisplay.cls}"
          data-el="topbar-mcp-link"
          data-open-inspector-mcps="${esc(agent.agent_id)}"
          type="button"
          title="直达当前 Agent 的 MCP 启停与重连控制"
        >
          ${mcpDisplay.icon}
          <span>${esc(mcpDisplay.label)}</span>
        </button>
      </div>

      <div class="ws-meta-tools">
        <div class="token-meter mono" title="${esc(breakdownTitle)}">
          <div class="meter-track"><div class="meter-fill ${meter.warn ? 'warn' : ''}" style="width:${meter.pct}%"></div></div>
          <span>${esc(meterText)}</span>
        </div>
        <button
          id="btnCopyWait"
          class="wait-copy-btn mono ${isCopied ? 'is-copied' : ''}"
          data-copy-text="${esc(waitCmd)}"
          data-copy-label="等待命令"
          type="button"
          title="复制阻塞等待命令：${esc(waitCmd)}"
        >
          ${isCopied ? ICONS.check : ICONS.copy}
          <span class="truncate">${isCopied ? '已复制 wait 命令' : esc(waitCmd)}</span>
        </button>
      </div>
    </div>
  `;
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
  const code = composerError.code
    ? `<span class="mono error-code-label">${esc(composerError.code)}</span> `
    : '';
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
    <header class="ws-topbar" data-region="topbar"></header>
    <section class="stream-scroll" data-region="stream" aria-label="实时对话流"></section>
    <div data-region="closed-banner"></div>
    <footer class="composer-wrap">
      <div class="composer-inner">
        <div class="composer-popover-anchor" data-region="composer-popover"></div>
        <div data-region="composer-error"></div>
        <div id="composerBox" class="composer-box" data-el="composer-box">
          <div class="composer-drop-overlay" aria-hidden="true">
            ${ICONS.upload}
            <span>松开上传附件至临时目录，自动转为本地路径</span>
          </div>

          <textarea
            id="composerInput"
            class="composer-textarea"
            data-el="composer-input"
            rows="2"
            aria-label="向当前常驻 Agent 发送指令或输入 / 唤起斜杠命令"
          ></textarea>

          <input
            id="composerFileInput"
            data-el="composer-file-input"
            type="file"
            multiple
            hidden
          />

          <div class="composer-foot">
            <div class="composer-foot-left" data-region="composer-left"></div>
            <div class="composer-foot-right">
              <div class="composer-model-slot" data-region="composer-model"></div>
              <div class="composer-primary-slot" data-region="composer-primary"></div>
            </div>
          </div>
        </div>
      </div>
    </footer>
  `;
}

function updateComposerRegion(container, agent, state, switchedContext) {
  syncRegionHtml(
    container.querySelector('[data-region="composer-error"]'),
    renderComposerErrorHtml(state.composer?.error),
  );

  const isRunning = agent.status === 'running';
  const isClosed = agent.status === 'closed';
  const isLocked = isRunning || isClosed;
  const sending = Boolean(state.composer?.sending);
  const uploading = Boolean(state.composer?.uploading);
  const uploadingCount = Number(state.composer?.uploadingCount) || 0;
  const switchingModel = Boolean(state.composer?.switchingModel);
  const compacting = Boolean(state.compacting);
  const draft = String(state.composer?.draft || '');
  const draftSyncSeq = String(state.composer?.draftSyncSeq ?? '');

  const composerBox = container.querySelector('[data-el="composer-box"]');
  if (composerBox) {
    composerBox.classList.toggle('is-running', isRunning);
    composerBox.classList.toggle('is-closed', isClosed);
    if (isLocked) composerBox.classList.remove('is-file-dragover');
  }

  const textarea = container.querySelector('[data-el="composer-input"]');
  if (textarea) {
    textarea.disabled = isLocked || sending;
    textarea.placeholder = isRunning
      ? compacting
        ? '正在压缩当前会话上下文，点击右侧「停止」可安全取消…'
        : '当前 Agent 正在执行，请先点击右侧「停止」后再发送下一条消息…'
      : isClosed
        ? '当前 Agent 已关闭，请先点击上方「重新激活 Agent」…'
        : `向 ${agent.name} 发送指令，或以 / 开头唤起斜杠命令（/new /compact /model /history /usage /help）…`;

    const forceSync = Boolean(draftSyncSeq && textarea.dataset.lastSyncSeq !== draftSyncSeq);
    if (forceSync) {
      textarea.dataset.lastSyncSeq = draftSyncSeq;
      textarea.value = draft;
      if (!textarea.disabled) {
        textarea.focus();
        const caretPos = state.composer?.caretPos;
        if (typeof caretPos === 'number' && typeof textarea.setSelectionRange === 'function') {
          try {
            textarea.setSelectionRange(caretPos, caretPos);
          } catch (_err) {
            // ignore unsupported selection range
          }
        }
      }
    } else if (draft === '' || document.activeElement !== textarea || switchedContext) {
      if (textarea.value !== draft) textarea.value = draft;
    }
  }

  const slashOpen = state.popover?.type === 'slash';
  const uploadLabel = uploadingCount > 1 ? `上传中 (${uploadingCount})…` : '上传中…';
  const leftHtml = `
    <button
      id="btnAttachFile"
      class="composer-ctl-btn"
      data-action="attach-file"
      type="button"
      title="选择或拖拽文件上传至临时目录，自动插入本地路径"
      aria-label="添加附件"
      ${isLocked || uploading ? 'disabled' : ''}
    >${ICONS.paperclip}<span>附件</span></button>
    <button
      id="btnSlashMenu"
      class="composer-ctl-btn ${slashOpen ? 'is-open' : ''}"
      data-action="toggle-slash-menu"
      type="button"
      title="打开斜杠命令菜单 (/new /compact /model /history /usage /help)"
      aria-expanded="${slashOpen ? 'true' : 'false'}"
    ><span>/ 命令</span></button>
    ${
      uploading
        ? `<span class="composer-upload-status" role="status"><span class="pulse-dot" aria-hidden="true"></span><span>${esc(uploadLabel)}</span></span>`
        : isRunning
          ? `<span class="composer-hint is-running truncate"><span class="pulse-dot" aria-hidden="true"></span><span class="truncate">${compacting ? '上下文压缩中 · 可点击停止安全取消' : '执行中 · 停止后方可发送或切换模型'}</span></span>`
          : isClosed
            ? `<span class="composer-hint truncate">会话已关闭 · 仅开放只读命令与模型查看</span>`
            : `<span class="composer-hint composer-hint-kbd"><span class="kbd">/</span><span>命令</span><span class="kbd">Enter</span><span>发送</span></span>`
    }
  `;
  syncRegionHtml(container.querySelector('[data-region="composer-left"]'), leftHtml);

  const modelOpen = state.popover?.type === 'model';
  const modelLabel = switchingModel ? '切换中…' : agent.model || '未配置模型';
  const modelBtnHtml = `
    <button
      id="btnModelPicker"
      class="composer-model-btn mono ${modelOpen ? 'is-open' : ''} ${isLocked ? 'is-locked' : ''}"
      data-action="toggle-model-popover"
      data-el="composer-model-btn"
      type="button"
      aria-expanded="${modelOpen ? 'true' : 'false'}"
      title="${isLocked ? '查看模型目录（运行中/已关闭不可热切换）' : '点击快速切换模型 (/model)'}"
    >
      ${switchingModel ? '<span class="pulse-dot" aria-hidden="true"></span>' : ICONS.cpu}
      <span class="truncate">${esc(modelLabel)}</span>
      ${modelOpen ? ICONS.chevronDown : ICONS.chevronUp}
    </button>
  `;
  syncRegionHtml(container.querySelector('[data-region="composer-model"]'), modelBtnHtml);

  const primaryHtml = isRunning
    ? `<button id="btnStop" class="btn btn-danger-outline btn-sm" data-cancel-agent="${esc(agent.agent_id)}" type="button">${ICONS.stop}<span>停止</span></button>`
    : `<button id="btnSend" class="btn btn-primary btn-sm" data-action="send-message" type="button" ${isClosed || sending || uploading ? 'disabled' : ''}>${ICONS.send}<span>${sending ? '发送中…' : '发送'}</span></button>`;
  syncRegionHtml(container.querySelector('[data-region="composer-primary"]'), primaryHtml);

  const popoverAnchor = container.querySelector('[data-region="composer-popover"]');
  renderComposerPopover(popoverAnchor, state);
}

export function renderWorkspace(container, state, callbacks = {}, options = {}) {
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
      <header class="ws-topbar">
        <div class="ws-topbar-row">
          <div class="ws-topbar-left">
            <button class="icon-btn mobile-menu-btn" data-action="toggle-rail" type="button" aria-label="展开项目树">${ICONS.menu}</button>
            <h1 class="agent-heading">常驻 Agent 工作台</h1>
          </div>
        </div>
      </header>
      <div class="center-state">
        <div class="state-icon-box">${ICONS.spark}</div>
        <h2 class="state-title">未选中常驻 Agent</h2>
        <p class="state-desc">请展开左侧项目树并选择一个 Agent 查看实时流与对话。</p>
      </div>
    `;
    return;
  }

  // State 4: Active Agent workspace (stable shell keeps composer & search input IME intact)
  if (container.dataset.viewMode !== 'agent') {
    mountAgentWorkspaceShell(container);
  }

  const prevAgentId = container.dataset.activeAgentId || '';
  const prevSessionId = container.dataset.activeSessionId || '';
  const curSessionId = String(agent.active_session_id || '');
  const switchedContext = prevAgentId !== agent.agent_id || prevSessionId !== curSessionId;
  container.dataset.activeAgentId = agent.agent_id;
  container.dataset.activeSessionId = curSessionId;

  const reason = options.reason || 'full';
  const targetTurnId = options.targetTurnId ?? null;
  const targetCompactId = options.targetCompactId ?? null;
  const streamEl = container.querySelector('[data-region="stream"]');

  // Fast incremental paths when staying on the same Agent + Session
  if (!switchedContext) {
    if (reason === 'tick') {
      patchStreamDom(streamEl, agent, state, { reason: 'tick' });
      return;
    }

    if (
      reason === 'copied-wait' ||
      reason === 'agent-mcps' ||
      reason === 'mcp-pending' ||
      reason === 'sse:mcp.updated'
    ) {
      syncRegionHtml(container.querySelector('[data-region="topbar"]'), renderTopbarHtml(agent, state));
      return;
    }

    if (reason === 'agent-summary') {
      syncRegionHtml(container.querySelector('[data-region="topbar"]'), renderTopbarHtml(agent, state));
      syncRegionHtml(
        container.querySelector('[data-region="closed-banner"]'),
        renderClosedBannerHtml(agent),
      );
      updateComposerRegion(container, agent, state, false);
      return;
    }

    if (COMPOSER_ONLY_REASONS.has(reason)) {
      updateComposerRegion(container, agent, state, false);
      return;
    }

    if (STREAM_ONLY_REASONS.has(reason)) {
      patchStreamDom(streamEl, agent, state, {
        reason,
        targetTurnId,
        targetCompactId,
        switchedContext: false,
      });
      return;
    }
  }

  syncRegionHtml(container.querySelector('[data-region="topbar"]'), renderTopbarHtml(agent, state));
  patchStreamDom(streamEl, agent, state, {
    reason: switchedContext ? 'full' : reason,
    targetTurnId,
    targetCompactId,
    switchedContext,
  });
  syncRegionHtml(
    container.querySelector('[data-region="closed-banner"]'),
    renderClosedBannerHtml(agent),
  );
  updateComposerRegion(container, agent, state, switchedContext);
}
