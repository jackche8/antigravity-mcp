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
import { DEFAULT_LOCALE, t } from './i18n.js';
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

function renderRuntimeStatusBadge(updateStatus, diskVer, prevVer, locale = DEFAULT_LOCALE) {
  if (updateStatus === 'updating') {
    return `<span class="status-badge running" data-el="runtime-status-badge"><span class="pulse-dot" aria-hidden="true"></span><span>${esc(t('quota.statusUpdating', {}, locale))}</span></span>`;
  }
  if (updateStatus === 'error') {
    return `<span class="status-badge error" data-el="runtime-status-badge">${ICONS.alert}<span>${esc(t('quota.statusUpdateFailed', {}, locale))}</span></span>`;
  }
  if (updateStatus === 'updated') {
    const label =
      prevVer && diskVer
        ? t('quota.statusUpdatedRange', { prev: prevVer, cur: diskVer }, locale)
        : diskVer
          ? t('quota.statusUpdatedTo', { cur: diskVer }, locale)
          : t('quota.statusUpdated', {}, locale);
    return `<span class="status-badge idle" data-el="runtime-status-badge">${ICONS.check}<span>${esc(label)}</span></span>`;
  }
  if (updateStatus === 'up_to_date') {
    const label = diskVer
      ? t('quota.statusUpToDateVer', { ver: diskVer }, locale)
      : t('quota.statusUpToDate', {}, locale);
    return `<span class="status-badge idle" data-el="runtime-status-badge">${ICONS.check}<span>${esc(label)}</span></span>`;
  }
  if (updateStatus === 'idle') {
    return `<span class="status-badge" data-el="runtime-status-badge">${ICONS.terminal}<span>${esc(t('quota.statusNotChecked', {}, locale))}</span></span>`;
  }
  return `<span class="status-badge" data-el="runtime-status-badge"><span>${esc(String(updateStatus))}</span></span>`;
}

function formatRuntimeCheckLabel(rt, isUpdating, locale = DEFAULT_LOCALE) {
  if (rt?.last_check_at) {
    const timeStr = formatShortTime(rt.last_check_at);
    const triggerLabel = formatRuntimeTrigger(rt.last_check_trigger, locale);
    return triggerLabel ? `${timeStr} · ${triggerLabel}` : timeStr;
  }
  if (isUpdating) {
    return t('quota.checkRunning', {}, locale);
  }
  if (rt?.updater_state?.updated_at) {
    return t(
      'quota.checkLastUpdated',
      { time: formatShortTime(rt.updater_state.updated_at) },
      locale,
    );
  }
  return t('quota.checkNever', {}, locale);
}

function renderRuntimeSection(runtimeState, meta, locale = DEFAULT_LOCALE) {
  const loading = Boolean(runtimeState?.loading);
  const rt = runtimeState?.data || null;
  const isUpdating = Boolean(runtimeState?.updating) || rt?.update_status === 'updating';
  const updateStatus = isUpdating ? 'updating' : rt?.update_status || 'idle';
  const diskVersion = rt?.disk_version || meta?.agy_version || '';
  const prevVersion = rt?.previous_version || '';
  const diskTag = formatVersionTag(diskVersion);
  const cliTitle = t('quota.cliTitle', {}, locale);
  const sectionSub =
    rt?.auto_update_on_startup === true
      ? t('quota.cliSubAuto', {}, locale)
      : t('quota.cliSubManual', {}, locale);

  const headHtml = `
    <div class="drawer-section-head">
      <div class="drawer-section-title-col">
        <h3 class="drawer-section-title">${esc(cliTitle)}</h3>
        <span class="field-hint">${esc(sectionSub)}</span>
      </div>
    </div>
  `;

  if (loading && !rt) {
    return `
      <section class="drawer-section" data-section="runtime-cli" aria-label="${esc(cliTitle)}">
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
          <span>${esc(t('quota.updateProgressText', {}, locale))}</span>
        </div>
        <div class="runtime-progress-track"><div class="runtime-progress-bar"></div></div>
        <span class="field-hint">${esc(t('quota.updateProgressHint', {}, locale))}</span>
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
            <span>${esc(updateError.message || t('quota.updateErrorFallback', {}, locale))}</span>
          </div>
        </div>
        <button class="btn btn-outline btn-xs" data-action="runtime-update" type="button">
          ${ICONS.refresh}<span>${esc(t('common.retry', {}, locale))}</span>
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
            <span>${esc(fetchError.message || t('quota.fetchErrorFallback', {}, locale))}</span>
          </div>
        </div>
        <button class="btn btn-outline btn-xs" data-action="refresh-runtime" type="button">
          ${ICONS.refresh}<span>${esc(t('common.retry', {}, locale))}</span>
        </button>
      </div>
    `;
  }

  const execPath = rt?.executable_path || '—';
  const checkLabel = formatRuntimeCheckLabel(rt, isUpdating, locale);

  return `
    <section class="drawer-section" data-section="runtime-cli" aria-label="${esc(cliTitle)}">
      ${headHtml}
      <div class="runtime-card">
        <div class="runtime-card-head">
          <div class="runtime-ver-group">
            <span class="runtime-ver-value mono" data-el="runtime-disk-version">${esc(diskTag || t('quota.notDetected', {}, locale))}</span>
            ${renderRuntimeStatusBadge(updateStatus, diskVersion, prevVersion, locale)}
          </div>
          <button
            class="btn btn-primary btn-xs ${isUpdating ? 'spin' : ''}"
            data-action="runtime-update"
            type="button"
            ${isUpdating ? 'disabled' : ''}
          >
            ${ICONS.refresh}
            <span>${esc(isUpdating ? t('quota.statusUpdating', {}, locale) : t('quota.checkAndUpdate', {}, locale))}</span>
          </button>
        </div>

        <div class="runtime-meta-list">
          <div class="runtime-meta-row">
            <span class="runtime-meta-key">${esc(t('quota.diskPath', {}, locale))}</span>
            <span class="runtime-meta-val mono truncate" title="${esc(execPath)}">${esc(execPath)}</span>
          </div>
          <div class="runtime-meta-row">
            <span class="runtime-meta-key">${esc(t('quota.lastCheck', {}, locale))}</span>
            <span class="runtime-meta-val mono truncate">${esc(checkLabel)}</span>
          </div>
        </div>

        ${progressHtml}
        ${errorHtml}
      </div>
    </section>
  `;
}

function formatProcessActivityLabel(proc, locale = DEFAULT_LOCALE) {
  if (proc.status === 'running') {
    return t('quota.procRunning', { elapsed: formatCompactElapsed(proc.elapsed_ms) }, locale);
  }
  if (proc.status === 'idle') {
    const rel = formatCompactRelativeTime(proc.last_activity_at, locale);
    return rel ? t('quota.procIdleRel', { rel }, locale) : t('quota.procIdle', {}, locale);
  }
  return String(proc.status || '—');
}

function renderProcessesSection(runtimeState, meta, locale = DEFAULT_LOCALE) {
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
  const currentVerFallback = diskTag || t('quota.currentVersion', {}, locale);
  const newVerFallback = diskTag || t('quota.newVersion', {}, locale);

  let subtitle = t('quota.procSubLoading', {}, locale);
  if (rt) {
    if (total === 0) {
      subtitle = t('quota.procSubNone', {}, locale);
    } else if (outdatedCount > 0) {
      subtitle = t(
        'quota.procSubOutdated',
        { total, outdated: outdatedCount, ver: currentVerFallback },
        locale,
      );
    } else {
      subtitle = t('quota.procSubSynced', { total, ver: currentVerFallback }, locale);
    }
  }

  const procTitle = t('quota.procTitle', {}, locale);
  const headHtml = `
    <div class="drawer-section-head">
      <div class="drawer-section-title-col">
        <h3 class="drawer-section-title">${esc(procTitle)}</h3>
        <span class="field-hint mono">${esc(subtitle)}</span>
      </div>
    </div>
  `;

  if (loading && !rt) {
    return `
      <section class="drawer-section" data-section="runtime-processes" aria-label="${esc(procTitle)}">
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
          <span>${esc(t('quota.procBatchSummary', { outdated: outdatedCount, idle: outdatedIdleCount, running: outdatedRunningCount }, locale))}</span>
        </span>
        <div class="proc-batch-actions">
          <button
            class="btn btn-outline btn-xs"
            data-action="runtime-recycle-idle"
            type="button"
            title="${esc(t('quota.recycleIdleTitle', {}, locale))}"
            ${idleBusy ? 'disabled' : ''}
          >
            ${ICONS.power}
            <span>${esc(pendingBatch === 'recycle-idle' ? t('quota.recycling', {}, locale) : t('quota.recycleIdleBtn', { count: outdatedIdleCount }, locale))}</span>
          </button>
          <button
            class="btn btn-warning-outline btn-xs"
            data-action="runtime-resume-running"
            type="button"
            title="${esc(t('quota.resumeRunningTitle', {}, locale))}"
            ${runBusy ? 'disabled' : ''}
          >
            ${ICONS.fastForward}
            <span>${esc(pendingBatch === 'resume-running' ? t('quota.resuming', {}, locale) : t('quota.resumeRunningBtn', { count: outdatedRunningCount }, locale))}</span>
          </button>
        </div>
      </div>
    `;
  } else if (total > 0 && !isUpdating) {
    batchBarHtml = `
      <div class="proc-batch-bar is-ok" data-el="runtime-batch-bar" role="status">
        <span class="proc-batch-summary">
          ${ICONS.check}
          <span>${esc(t('quota.procAllSynced', { total, ver: currentVerFallback }, locale))}</span>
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
            <span>${esc(actionError.message || t('quota.procSwitchFailed', {}, locale))}</span>
          </div>
        </div>
        <button class="btn btn-ghost btn-xs" data-action="dismiss-runtime-error" type="button" aria-label="${esc(t('quota.dismissProcErrorAria', {}, locale))}">
          ${ICONS.close}
        </button>
      </div>
    `
    : '';

  const noticeHtml = actionNotice
    ? `
      <div class="proc-notice-line" data-el="runtime-action-notice" role="status">
        <span>${esc(actionNotice)}</span>
        <button class="btn btn-ghost btn-xs" data-action="dismiss-runtime-notice" type="button">${esc(t('common.gotIt', {}, locale))}</button>
      </div>
    `
    : '';

  const rowsHtml =
    processes.length === 0
      ? `<div class="empty-inline-box"><span>${esc(t('quota.procEmpty', { ver: currentVerFallback }, locale))}</span></div>`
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

              const procVerTag = formatVersionTag(proc.acp_version) || t('quota.unknownVersion', {}, locale);
              const verBadge = isOutdated
                ? `<span class="ver-diff-tag is-stale mono">${esc(procVerTag)} → ${esc(newVerFallback)}</span>`
                : `<span class="ver-diff-tag is-current mono">${esc(procVerTag)}${proc.acp_version ? esc(t('quota.latestTag', {}, locale)) : ''}</span>`;

              const metaParts = [
                proc.project_name || '',
                proc.pid != null ? `PID ${proc.pid}` : '',
                formatProcessActivityLabel(proc, locale),
              ].filter(Boolean);

              let actionHtml = `<span class="proc-ok-label">${ICONS.check}<span>${esc(t('quota.synced', {}, locale))}</span></span>`;
              if (isOutdated && isIdle) {
                actionHtml = `
                  <button
                    class="btn btn-outline btn-xs"
                    data-runtime-recycle-agent="${esc(proc.agent_id)}"
                    type="button"
                    title="${esc(t('quota.recycleAgentTitle', { ver: newVerFallback }, locale))}"
                    ${isUpdating || isPending ? 'disabled' : ''}
                  >${esc(isPending ? t('quota.recycling', {}, locale) : t('quota.recycleAgentBtn', {}, locale))}</button>
                `;
              } else if (isOutdated && isRunning) {
                actionHtml = `
                  <button
                    class="btn btn-warning-outline btn-xs"
                    data-runtime-resume-agent="${esc(proc.agent_id)}"
                    type="button"
                    title="${esc(t('quota.resumeAgentTitle', { ver: newVerFallback }, locale))}"
                    ${isUpdating || isPending ? 'disabled' : ''}
                  >${esc(isPending ? t('quota.switching', {}, locale) : t('quota.resumeAgentBtn', {}, locale))}</button>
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
                      ${renderStatusBadge(proc.status, locale)}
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
    <section class="drawer-section" data-section="runtime-processes" aria-label="${esc(procTitle)}">
      ${headHtml}
      ${batchBarHtml}
      ${actionErrorHtml}
      ${noticeHtml}
      ${rowsHtml}
    </section>
  `;
}

function renderWindowBar(title, win, locale = DEFAULT_LOCALE) {
  if (!win) {
    return `
      <div class="quota-row">
        <div class="quota-row-head">
          <span>${esc(title)}</span>
          <span class="mono field-hint">${esc(t('quota.noData', {}, locale))}</span>
        </div>
        <div class="quota-bar-lg"><div class="quota-fill quota-fill-empty"></div></div>
      </div>
    `;
  }
  const pct = Math.max(0, Math.min(100, Number(win.remaining_pct) || 0));
  const depleted = Boolean(win.depleted) || pct === 0;
  const fillCls = depleted ? 'is-danger' : pct < 25 ? 'is-warn' : '';
  const resetsLabel = win.resets_at ? t('quota.resetsAt', { time: win.resets_at }, locale) : '';

  return `
    <div class="quota-row">
      <div class="quota-row-head">
        <span>${esc(title)}${esc(resetsLabel)}</span>
        <span class="mono quota-pct ${depleted ? 'is-depleted' : ''}">${pct}%</span>
      </div>
      <div class="quota-bar-lg">
        <div class="quota-fill ${fillCls}" style="width:${depleted ? 3 : pct}%"></div>
      </div>
    </div>
  `;
}

function renderUsageSection(usageState, locale = DEFAULT_LOCALE) {
  const loading = Boolean(usageState?.loading);
  const error = usageState?.error || null;
  const data = usageState?.data || null;
  const buckets = Array.isArray(data?.buckets) ? data.buckets : [];

  const fetchedLabel = data?.fetched_at
    ? t(
        'quota.fetchedAt',
        {
          time: formatShortTime(data.fetched_at),
          cached: data.cached ? t('quota.cachedTag', {}, locale) : '',
        },
        locale,
      )
    : loading
      ? t('quota.usageQuerying', {}, locale)
      : t('quota.usageNever', {}, locale);

  const headHtml = `
    <div class="drawer-section-head">
      <div class="drawer-section-title-col">
        <h3 class="drawer-section-title">${esc(t('quota.usageTitle', {}, locale))}</h3>
        <span class="field-hint mono">${esc(fetchedLabel)}</span>
      </div>
      <button
        class="btn btn-outline btn-xs"
        data-action="refresh-quota"
        type="button"
        ${loading ? 'disabled' : ''}
      >
        ${ICONS.refresh}<span>${esc(loading ? t('common.refreshing', {}, locale) : t('common.refresh', {}, locale))}</span>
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
            <span>${esc(error.message || t('quota.usageErrorFallback', {}, locale))}</span>
          </div>
        </div>
        <button class="btn btn-outline btn-xs" data-action="refresh-quota" type="button">
          ${ICONS.refresh}<span>${esc(t('common.retry', {}, locale))}</span>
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
                      ? `<span class="status-badge error">${ICONS.alert}<span>${esc(t('quota.depleted5h', {}, locale))}</span></span>`
                      : `<span class="status-badge idle">${ICONS.check}<span>${esc(t('quota.available', {}, locale))}</span></span>`
                  }
                </div>
                ${renderWindowBar(t('quota.window5h', {}, locale), w5, locale)}
                ${renderWindowBar(t('quota.windowWeekly', {}, locale), bucket.window_weekly || null, locale)}
              </div>
            `;
          })
          .join('')}
      </div>
    `;
  } else if (!error) {
    bucketsHtml = `
      <div class="empty-inline-box">
        <span>${esc(t('quota.usageEmpty', {}, locale))}</span>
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
  const locale = state.locale ?? DEFAULT_LOCALE;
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
    ? t('quota.busyNoAgent', {}, locale)
    : agent.status === 'running'
      ? t('quota.busyRunning', {}, locale)
      : agent.status === 'closed'
        ? t('quota.busyClosed', {}, locale)
        : '';

  return `
    <section class="drawer-section">
      <div class="drawer-section-head">
        <div class="drawer-section-title-col">
          <h3 class="drawer-section-title">${esc(t('quota.modelsTitle', {}, locale))}</h3>
          <span class="field-hint mono">${filtered.length} / ${models.length}</span>
        </div>
        <button
          class="btn btn-outline btn-xs"
          data-action="refresh-models"
          type="button"
          ${modelsState.loading ? 'disabled' : ''}
        >
          ${ICONS.refresh}<span>${esc(t('quota.refreshModels', {}, locale))}</span>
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
          placeholder="${esc(t('quota.modelsSearchPlaceholder', {}, locale))}"
          aria-label="${esc(t('quota.modelsSearchAria', {}, locale))}"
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
            ? `<div class="empty-inline-box"><span>${esc(models.length === 0 ? t('quota.modelsEmpty', {}, locale) : t('quota.modelsNoMatch', {}, locale))}</span></div>`
            : `
        <div class="list-box">
          ${filtered
            .map((m) => {
              const isDefault = Boolean(m.is_default) || (defaultModel && m.id === defaultModel);
              const isCurrent = Boolean(agent && agent.model === m.id);
              const switchDisabled = agentBusy || isCurrent;
              const disabledTitle = isCurrent
                ? t('quota.currentModelTitle', {}, locale)
                : busyHint || t('quota.switchToModelTitle', { model: m.id }, locale);

              return `
                <div class="list-row ${isCurrent ? 'is-active' : ''}">
                  <div class="list-row-main">
                    <div class="list-row-title-line">
                      <span class="list-row-title mono truncate" title="${esc(m.id)}">${esc(m.id)}</span>
                      ${isDefault ? `<span class="source-tag catalog-project_agy">${esc(t('common.default', {}, locale))}</span>` : ''}
                      ${isCurrent ? `<span class="source-tag">${esc(t('common.current', {}, locale))}</span>` : ''}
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
                    ${esc(isCurrent ? t('quota.inUse', {}, locale) : t('quota.switchCurrentAgent', {}, locale))}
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
  const locale = state.locale ?? DEFAULT_LOCALE;
  return `
    ${renderRuntimeSection(state.runtime, state.meta, locale)}
    ${renderProcessesSection(state.runtime, state.meta, locale)}
    ${renderBatchMcpSection(state.mcpsRuntime, state.mcpPending, locale)}
    ${renderUsageSection(state.usage, locale)}
    ${renderModelsSection(state)}
  `;
}

export function renderQuotaDrawerFooter(state) {
  const locale = state.locale ?? DEFAULT_LOCALE;
  const defaultModel =
    state.modelsCatalog?.data?.default_model || state.meta?.default_model || '—';
  const diskVersion = state.runtime?.data?.disk_version || state.meta?.agy_version || '';
  const verTag = formatVersionTag(diskVersion);
  const summaryText = verTag
    ? t('quota.footerWithVer', { ver: verTag, model: defaultModel }, locale)
    : t('quota.footerNoVer', { model: defaultModel }, locale);
  return `
    <span class="field-hint mono truncate" title="${esc(summaryText)}">${esc(summaryText)}</span>
    <button class="btn btn-outline btn-sm" data-action="close-drawer" type="button">${esc(t('common.close', {}, locale))}</button>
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
