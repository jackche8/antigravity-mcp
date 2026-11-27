/**
 * Pure UI sub-drawer: Runtime (`agy` CLI Version, Update & Live `agy acp` Processes),
 * Live Account Quota (`agy -p /usage`), and Models Catalog (`agy models`).
 * Strictly consumes backend authoritative RuntimeSnapshot fields (`is_outdated`,
 * `outdated_*_count`, `update_status`, `update_error`) without recomputing version rules.
 * Authoritative default_model is read-only (Decision #4); provides "切当前 Agent" action
 * disabled whenever no Agent is selected or active Agent is running/closed.
 * Zero network calls, zero localStorage, zero optimistic mutations.
 */

import { handleBatchMcpClick, renderBatchMcpSection } from './drawer_mcps.js';
import {
  ICONS,
  formatCompactElapsed,
  formatCompactRelativeTime,
  formatRuntimeTrigger,
  formatShortTime,
  formatVersionTag,
  renderStatusBadge,
} from './icons.js';
import { esc } from './markdown.js';

function isAgentPending(pendingAgents, agentId) {
  if (!pendingAgents || !agentId) return false;
  if (pendingAgents instanceof Set) return pendingAgents.has(agentId);
  if (Array.isArray(pendingAgents)) return pendingAgents.includes(agentId);
  return Boolean(pendingAgents[agentId]);
}

function renderRuntimeStatusBadge(updateStatus, diskVer, prevVer) {
  if (updateStatus === 'updating') {
    return '<span class="status-badge running" data-el="runtime-status-badge"><span class="pulse-dot" aria-hidden="true"></span><span>更新中…</span></span>';
  }
  if (updateStatus === 'error') {
    return `<span class="status-badge error" data-el="runtime-status-badge">${ICONS.alert}<span>更新失败</span></span>`;
  }
  if (updateStatus === 'updated') {
    const label =
      prevVer && diskVer
        ? `已更新 ${prevVer} → ${diskVer}`
        : diskVer
          ? `已更新至 ${diskVer}`
          : '已更新';
    return `<span class="status-badge idle" data-el="runtime-status-badge">${ICONS.check}<span>${esc(label)}</span></span>`;
  }
  if (updateStatus === 'up_to_date') {
    const label = diskVer ? `已是最新 ${diskVer}` : '已是最新';
    return `<span class="status-badge idle" data-el="runtime-status-badge">${ICONS.check}<span>${esc(label)}</span></span>`;
  }
  if (updateStatus === 'idle') {
    return `<span class="status-badge" data-el="runtime-status-badge">${ICONS.terminal}<span>尚未检查更新</span></span>`;
  }
  return `<span class="status-badge" data-el="runtime-status-badge"><span>${esc(String(updateStatus))}</span></span>`;
}

function formatRuntimeCheckLabel(rt, isUpdating) {
  if (rt?.last_check_at) {
    const timeStr = formatShortTime(rt.last_check_at);
    const triggerLabel = formatRuntimeTrigger(rt.last_check_trigger);
    return triggerLabel ? `${timeStr} · ${triggerLabel}` : timeStr;
  }
  if (isUpdating) {
    return '正在执行检查…';
  }
  if (rt?.updater_state?.updated_at) {
    return `${formatShortTime(rt.updater_state.updated_at)} · 上次更新记录`;
  }
  return '尚未检查';
}

function renderRuntimeSection(runtimeState, meta) {
  const loading = Boolean(runtimeState?.loading);
  const rt = runtimeState?.data || null;
  const isUpdating = Boolean(runtimeState?.updating) || rt?.update_status === 'updating';
  const updateStatus = isUpdating ? 'updating' : rt?.update_status || 'idle';
  const diskVersion = rt?.disk_version || meta?.agy_version || '';
  const prevVersion = rt?.previous_version || '';
  const diskTag = formatVersionTag(diskVersion);
  const sectionSub =
    rt?.auto_update_on_startup === true
      ? '守护进程启动时后台自动检查，可随时手动触发更新'
      : '默认仅读本地版本，可随时手动触发检查并更新';

  const headHtml = `
    <div class="drawer-section-head">
      <div class="drawer-section-title-col">
        <h3 class="drawer-section-title">agy CLI 版本与更新</h3>
        <span class="field-hint">${esc(sectionSub)}</span>
      </div>
    </div>
  `;

  if (loading && !rt) {
    return `
      <section class="drawer-section" data-section="runtime-cli" aria-label="agy CLI 版本与更新">
        ${headHtml}
        <div class="skel skel-block-lg"></div>
      </section>
    `;
  }

  const progressHtml = isUpdating
    ? `
      <div class="runtime-progress-strip" data-el="runtime-progress" role="status">
        <div class="runtime-progress-head">
          <span class="pulse-dot" aria-hidden="true"></span>
          <span>正在执行 agy update 下载并校验二进制…</span>
        </div>
        <div class="runtime-progress-track"><div class="runtime-progress-bar"></div></div>
        <span class="field-hint">更新仅替换磁盘 CLI，不会自动强杀运行中的 ACP 任务。</span>
      </div>
    `
    : '';

  const updateError = rt?.update_error || (updateStatus === 'error' ? runtimeState?.error : null);
  const fetchError = !updateError && runtimeState?.error ? runtimeState.error : null;

  let errorHtml = '';
  if (updateError) {
    errorHtml = `
      <div class="inline-error-box inline-error-compact" data-el="runtime-update-error" role="alert">
        <div class="inline-error-text">
          <span class="error-icon-wrap">${ICONS.alert}</span>
          <div>
            ${updateError.code ? `<span class="mono error-code-label">${esc(updateError.code)}</span> ` : ''}
            <span>${esc(updateError.message || '执行 agy update 失败')}</span>
          </div>
        </div>
        <button class="btn btn-outline btn-xs" data-action="runtime-update" type="button">
          ${ICONS.refresh}<span>重试</span>
        </button>
      </div>
    `;
  } else if (fetchError) {
    errorHtml = `
      <div class="inline-error-box inline-error-compact" data-el="runtime-fetch-error" role="alert">
        <div class="inline-error-text">
          <span class="error-icon-wrap">${ICONS.alert}</span>
          <div>
            ${fetchError.code ? `<span class="mono error-code-label">${esc(fetchError.code)}</span> ` : ''}
            <span>${esc(fetchError.message || '查询 agy 运行环境失败')}</span>
          </div>
        </div>
        <button class="btn btn-outline btn-xs" data-action="refresh-runtime" type="button">
          ${ICONS.refresh}<span>重试</span>
        </button>
      </div>
    `;
  }

  const execPath = rt?.executable_path || '—';
  const checkLabel = formatRuntimeCheckLabel(rt, isUpdating);

  return `
    <section class="drawer-section" data-section="runtime-cli" aria-label="agy CLI 版本与更新">
      ${headHtml}
      <div class="runtime-card">
        <div class="runtime-card-head">
          <div class="runtime-ver-group">
            <span class="runtime-ver-value mono" data-el="runtime-disk-version">${esc(diskTag || '未检测到')}</span>
            ${renderRuntimeStatusBadge(updateStatus, diskVersion, prevVersion)}
          </div>
          <button
            class="btn btn-primary btn-xs ${isUpdating ? 'spin' : ''}"
            data-action="runtime-update"
            type="button"
            ${isUpdating ? 'disabled' : ''}
          >
            ${ICONS.refresh}
            <span>${isUpdating ? '更新中…' : '检查并更新 (agy update)'}</span>
          </button>
        </div>

        <div class="runtime-meta-list">
          <div class="runtime-meta-row">
            <span class="runtime-meta-key">磁盘路径</span>
            <span class="runtime-meta-val mono truncate" title="${esc(execPath)}">${esc(execPath)}</span>
          </div>
          <div class="runtime-meta-row">
            <span class="runtime-meta-key">最近检查</span>
            <span class="runtime-meta-val mono truncate">${esc(checkLabel)}</span>
          </div>
        </div>

        ${progressHtml}
        ${errorHtml}
      </div>
    </section>
  `;
}

function formatProcessActivityLabel(proc) {
  if (proc.status === 'running') {
    return `执行中 ${formatCompactElapsed(proc.elapsed_ms)}`;
  }
  if (proc.status === 'idle') {
    const rel = formatCompactRelativeTime(proc.last_activity_at);
    return rel ? `空闲 ${rel}` : '空闲';
  }
  return String(proc.status || '—');
}

function renderProcessesSection(runtimeState, meta) {
  const loading = Boolean(runtimeState?.loading);
  const rt = runtimeState?.data || null;
  const isUpdating = Boolean(runtimeState?.updating) || rt?.update_status === 'updating';
  const pendingBatch = runtimeState?.pendingBatch || null;
  const pendingAgents = runtimeState?.pendingAgents || null;
  const actionNotice = String(runtimeState?.actionNotice || '').trim();
  const actionError = runtimeState?.actionError || null;

  const processes = Array.isArray(rt?.processes) ? rt.processes : [];
  const total = Number(rt?.total_processes ?? processes.length) || 0;
  const outdatedCount = Number(rt?.outdated_count) || 0;
  const outdatedIdleCount = Number(rt?.outdated_idle_count) || 0;
  const outdatedRunningCount = Number(rt?.outdated_running_count) || 0;
  const diskVersion = rt?.disk_version || meta?.agy_version || '';
  const diskTag = formatVersionTag(diskVersion);

  let subtitle = '等待加载活跃 ACP 进程状态';
  if (rt) {
    if (total === 0) {
      subtitle = '当前无活跃常驻子进程';
    } else if (outdatedCount > 0) {
      subtitle = `共 ${total} 个活跃 · ${outdatedCount} 个与磁盘 ${diskTag || '当前版本'} 不一致`;
    } else {
      subtitle = `共 ${total} 个活跃 · 全部与磁盘 ${diskTag || '当前版本'} 一致`;
    }
  }

  const headHtml = `
    <div class="drawer-section-head">
      <div class="drawer-section-title-col">
        <h3 class="drawer-section-title">活跃 agy acp 进程</h3>
        <span class="field-hint mono">${esc(subtitle)}</span>
      </div>
    </div>
  `;

  if (loading && !rt) {
    return `
      <section class="drawer-section" data-section="runtime-processes" aria-label="活跃 agy acp 进程">
        ${headHtml}
        <div class="stack-col-sm">
          <div class="skel skel-catalog-row"></div>
          <div class="skel skel-catalog-row"></div>
        </div>
      </section>
    `;
  }

  let batchBarHtml = '';
  if (outdatedCount > 0) {
    const idleBusy = isUpdating || pendingBatch === 'recycle-idle' || outdatedIdleCount === 0;
    const runBusy = isUpdating || pendingBatch === 'resume-running' || outdatedRunningCount === 0;
    batchBarHtml = `
      <div class="proc-batch-bar" data-el="runtime-batch-bar" role="status">
        <span class="proc-batch-summary">
          ${ICONS.alert}
          <span>发现 ${outdatedCount} 个旧版 ACP 进程（空闲 ${outdatedIdleCount} / 运行中 ${outdatedRunningCount}）</span>
        </span>
        <div class="proc-batch-actions">
          <button
            class="btn btn-outline btn-xs"
            data-action="runtime-recycle-idle"
            type="button"
            title="优雅关闭所有空闲旧进程，下次交互自动拉起新版"
            ${idleBusy ? 'disabled' : ''}
          >
            ${ICONS.power}
            <span>${pendingBatch === 'recycle-idle' ? '回收中…' : `回收全部空闲旧进程 (${outdatedIdleCount})`}</span>
          </button>
          <button
            class="btn btn-warning-outline btn-xs"
            data-action="runtime-resume-running"
            type="button"
            title="打断运行中的旧版回合，切换至磁盘新版进程后沿原会话续跑"
            ${runBusy ? 'disabled' : ''}
          >
            ${ICONS.fastForward}
            <span>${pendingBatch === 'resume-running' ? '切新版续跑中…' : `打断并切新版续跑 (${outdatedRunningCount})`}</span>
          </button>
        </div>
      </div>
    `;
  } else if (total > 0 && !isUpdating) {
    batchBarHtml = `
      <div class="proc-batch-bar is-ok" data-el="runtime-batch-bar" role="status">
        <span class="proc-batch-summary">
          ${ICONS.check}
          <span>全部 ${total} 个活跃 ACP 进程均已运行磁盘版本 ${esc(diskTag || '当前版本')}</span>
        </span>
      </div>
    `;
  }

  const actionErrorHtml = actionError
    ? `
      <div class="inline-error-box inline-error-compact" data-el="runtime-action-error" role="alert">
        <div class="inline-error-text">
          <span class="error-icon-wrap">${ICONS.alert}</span>
          <div>
            ${actionError.code ? `<span class="mono error-code-label">${esc(actionError.code)}</span> ` : ''}
            <span>${esc(actionError.message || '切换 ACP 进程失败')}</span>
          </div>
        </div>
        <button class="btn btn-ghost btn-xs" data-action="dismiss-runtime-error" type="button" aria-label="关闭进程错误提示">
          ${ICONS.close}
        </button>
      </div>
    `
    : '';

  const noticeHtml = actionNotice
    ? `
      <div class="proc-notice-line" data-el="runtime-action-notice" role="status">
        <span>${esc(actionNotice)}</span>
        <button class="btn btn-ghost btn-xs" data-action="dismiss-runtime-notice" type="button">知道了</button>
      </div>
    `
    : '';

  const rowsHtml =
    processes.length === 0
      ? `<div class="empty-inline-box"><span>当前无常驻运行中的 agy acp 子进程；发送消息时将自动按磁盘 ${esc(diskTag || '当前版本')} 拉起。</span></div>`
      : `
        <div class="list-box" data-el="runtime-process-list">
          ${processes
            .map((proc) => {
              const isOutdated = Boolean(proc.is_outdated);
              const isRunning = proc.status === 'running';
              const isIdle = proc.status === 'idle';
              const isPending =
                isAgentPending(pendingAgents, proc.agent_id) ||
                (pendingBatch === 'recycle-idle' && isOutdated && isIdle) ||
                (pendingBatch === 'resume-running' && isOutdated && isRunning);

              const procVerTag = formatVersionTag(proc.acp_version) || '未知版本';
              const verBadge = isOutdated
                ? `<span class="ver-diff-tag is-stale mono">${esc(procVerTag)} → ${esc(diskTag || '新版')}</span>`
                : `<span class="ver-diff-tag is-current mono">${esc(procVerTag)}${proc.acp_version ? ' · 最新' : ''}</span>`;

              const metaParts = [
                proc.project_name || '',
                proc.pid != null ? `PID ${proc.pid}` : '',
                formatProcessActivityLabel(proc),
              ].filter(Boolean);

              let actionHtml = `<span class="proc-ok-label">${ICONS.check}<span>已同步</span></span>`;
              if (isOutdated && isIdle) {
                actionHtml = `
                  <button
                    class="btn btn-outline btn-xs"
                    data-runtime-recycle-agent="${esc(proc.agent_id)}"
                    type="button"
                    title="回收空闲旧进程，下次交互自动以 ${esc(diskTag || '新版')} 拉起"
                    ${isUpdating || isPending ? 'disabled' : ''}
                  >${isPending ? '回收中…' : '回收切新版'}</button>
                `;
              } else if (isOutdated && isRunning) {
                actionHtml = `
                  <button
                    class="btn btn-warning-outline btn-xs"
                    data-runtime-resume-agent="${esc(proc.agent_id)}"
                    type="button"
                    title="打断当前回合、切换至 ${esc(diskTag || '新版')} 进程并自动续跑"
                    ${isUpdating || isPending ? 'disabled' : ''}
                  >${isPending ? '切新版中…' : '打断续跑'}</button>
                `;
              } else if (isOutdated) {
                actionHtml = `<span class="field-hint">${esc(String(proc.status || ''))}</span>`;
              }

              const displayName = proc.agent_name || proc.agent_id;
              return `
                <div class="list-row ${isOutdated ? 'is-stale-row' : ''}" data-runtime-process-row="${esc(proc.agent_id)}">
                  <div class="list-row-main">
                    <div class="list-row-title-line">
                      <span class="list-row-title truncate" title="${esc(displayName)}">${esc(displayName)}</span>
                      ${renderStatusBadge(proc.status)}
                      ${verBadge}
                    </div>
                    <span class="list-row-sub mono truncate">${esc(metaParts.join(' · '))}</span>
                  </div>
                  ${actionHtml}
                </div>
              `;
            })
            .join('')}
        </div>
      `;

  return `
    <section class="drawer-section" data-section="runtime-processes" aria-label="活跃 agy acp 进程">
      ${headHtml}
      ${batchBarHtml}
      ${actionErrorHtml}
      ${noticeHtml}
      ${rowsHtml}
    </section>
  `;
}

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
    ${renderRuntimeSection(state.runtime, state.meta)}
    ${renderProcessesSection(state.runtime, state.meta)}
    ${renderBatchMcpSection(state.mcpsRuntime, state.mcpPending)}
    ${renderUsageSection(state.usage)}
    ${renderModelsSection(state)}
  `;
}

export function renderQuotaDrawerFooter(state) {
  const defaultModel =
    state.modelsCatalog?.data?.default_model || state.meta?.default_model || '—';
  const diskVersion = state.runtime?.data?.disk_version || state.meta?.agy_version || '';
  const verTag = formatVersionTag(diskVersion);
  const summaryText = verTag
    ? `agy ${verTag} · 默认模型：${defaultModel}`
    : `默认模型：${defaultModel}`;
  return `
    <span class="field-hint mono truncate" title="${esc(summaryText)}">${esc(summaryText)}</span>
    <button class="btn btn-outline btn-sm" data-action="close-drawer" type="button">关闭</button>
  `;
}

export function handleQuotaDrawerClick(btn, state, callbacks) {
  if (handleBatchMcpClick(btn, state, callbacks)) {
    return true;
  }
  if (btn.dataset.action === 'refresh-runtime') {
    callbacks.onRefreshRuntime?.({ force: true });
    return true;
  }
  if (btn.dataset.action === 'runtime-update') {
    callbacks.onUpdateRuntime?.();
    return true;
  }
  if (btn.dataset.action === 'runtime-recycle-idle') {
    callbacks.onRecycleOutdatedIdle?.();
    return true;
  }
  if (btn.dataset.action === 'runtime-resume-running') {
    callbacks.onInterruptResumeOutdatedRunning?.();
    return true;
  }
  if (btn.dataset.action === 'dismiss-runtime-notice') {
    callbacks.onDismissRuntimeNotice?.();
    return true;
  }
  if (btn.dataset.action === 'dismiss-runtime-error') {
    callbacks.onDismissRuntimeError?.();
    return true;
  }
  if (btn.dataset.runtimeRecycleAgent) {
    callbacks.onRecycleRuntimeAgent?.(btn.dataset.runtimeRecycleAgent);
    return true;
  }
  if (btn.dataset.runtimeResumeAgent) {
    callbacks.onInterruptResumeRuntimeAgent?.(btn.dataset.runtimeResumeAgent);
    return true;
  }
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
