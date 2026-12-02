/**
 * Pure UI component: Right slide-over drawer.
 * Handles Inspector, Create/Edit Agent, Presets CRUD, and delegates
 * History (`drawer_history.js`), Runtime, Quota & Models (`drawer_quota.js`),
 * and Local FS Browser (`drawer_fs.js`) to dedicated lean sub-drawers.
 * Zero network calls, zero localStorage access, zero hardcoded models.
 */

import {
  handleFsDrawerClick,
  handleFsDrawerInput,
  handleFsDrawerKeydown,
  renderFsDrawerBody,
  renderFsDrawerFooter,
} from './drawer_fs.js';
import {
  handleHistoryDrawerClick,
  handleHistoryDrawerInput,
  renderHistoryDrawerBody,
  renderHistoryDrawerFooter,
} from './drawer_history.js';
import {
  handleInspectorMcpClick,
  renderInspectorMcpSection,
  renderInspectorOpSnippetSection,
} from './drawer_mcps.js';
import {
  handleQuotaDrawerClick,
  handleQuotaDrawerInput,
  renderQuotaDrawerBody,
  renderQuotaDrawerFooter,
} from './drawer_quota.js';
import { DEFAULT_LOCALE, t } from './i18n.js';
import {
  ICONS,
  renderMcpSourceBadge,
  renderOriginBadge,
  renderStatusBadge,
  shortProjectName,
} from './icons.js';
import { esc } from './markdown.js';
import { mergeImportedMcpServers, parseMcpServersJsonText } from './mcp_json.js';

const mountedCtx = new WeakMap();
const mcpImportUiByBackdrop = new WeakMap();
const inspectorUiByBackdrop = new WeakMap();

function getInspectorUi(backdropEl, drawer, agentId) {
  const contextKey = `${drawer?.type || ''}::${agentId || drawer?.agentId || ''}`;
  let ui = inspectorUiByBackdrop.get(backdropEl);
  if (!ui || ui.contextKey !== contextKey) {
    if (ui?.copyTimer) clearTimeout(ui.copyTimer);
    ui = {
      contextKey,
      opSnippetTab: 'send',
      copiedOpSnippet: false,
      copyTimer: null,
      scrolledFocusKey: '',
    };
    inspectorUiByBackdrop.set(backdropEl, ui);
  }
  return ui;
}

function getMcpImportContextKey(drawer) {
  if (!drawer) return '';
  return `${drawer.type || ''}::${drawer.agentId || drawer.form?.agent_id || ''}::${drawer.form?.preset_id || ''}`;
}

function getMcpImportUi(backdropEl, drawer) {
  const contextKey = getMcpImportContextKey(drawer);
  let ui = mcpImportUiByBackdrop.get(backdropEl);
  if (!ui || ui.contextKey !== contextKey) {
    ui = { open: false, text: '', error: '', contextKey };
    mcpImportUiByBackdrop.set(backdropEl, ui);
  }
  return ui;
}

/**
 * Parse space/newline-separated CLI arguments (respecting single/double quotes) into string[].
 */
export function parseArgsInput(raw) {
  if (Array.isArray(raw)) {
    return raw.map((item) => String(item)).filter((item) => item.length > 0);
  }
  const text = String(raw || '').trim();
  if (!text) return [];

  const tokens = [];
  let current = '';
  let quote = null;
  let escaped = false;

  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (escaped) {
      current += ch;
      escaped = false;
      continue;
    }
    if (ch === '\\' && quote !== "'") {
      escaped = true;
      continue;
    }
    if (quote) {
      if (ch === quote) {
        quote = null;
      } else {
        current += ch;
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      continue;
    }
    if (/\s/.test(ch)) {
      if (current.length > 0) {
        tokens.push(current);
        current = '';
      }
      continue;
    }
    current += ch;
  }
  if (current.length > 0) tokens.push(current);
  return tokens;
}

/**
 * Format string[] CLI args back into an editable shell-style string.
 */
export function formatArgsValue(args) {
  if (typeof args === 'string') return args;
  if (!Array.isArray(args)) return '';
  return args
    .map((arg) => {
      const s = String(arg);
      if (/\s|["']/.test(s)) {
        return `"${s.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"`;
      }
      return s;
    })
    .join(' ');
}

/**
 * Parse optional KEY=VALUE (or Header: Value) lines into Record<string, string>.
 * Returns null if blank (signaling backend to preserve existing stored secrets on PATCH).
 */
export function parseKeyValueLines(raw, allowColon = false) {
  const text = String(raw || '').trim();
  if (!text) return null;
  const out = {};
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    const eqIdx = line.indexOf('=');
    const colonIdx = allowColon ? line.indexOf(':') : -1;
    let sepIdx = eqIdx;
    if (allowColon && colonIdx > 0 && (eqIdx < 0 || colonIdx < eqIdx)) {
      sepIdx = colonIdx;
    }
    if (sepIdx <= 0) continue;
    const key = line.slice(0, sepIdx).trim();
    const val = line.slice(sepIdx + 1).trim();
    if (key) out[key] = val;
  }
  return Object.keys(out).length > 0 ? out : null;
}

function extractProjectCwd(item) {
  if (!item) return '';
  if (typeof item === 'string') return item.trim();
  return String(item.cwd || '').trim();
}

function buildCustomMcpInputs(rawServers, locale = DEFAULT_LOCALE) {
  const result = [];
  for (const srv of rawServers || []) {
    const name = String(srv?.name || '').trim();
    if (!name) continue;
    const transport = srv.transport === 'http' ? 'http' : 'stdio';
    const item = {
      name,
      transport,
      enabled: srv.enabled !== false,
    };

    if (transport === 'http') {
      const url = String(srv.url || '').trim();
      if (!url || (!url.startsWith('http://') && !url.startsWith('https://'))) {
        return {
          error: t('drawer.validationMcpHttpUrl', { name }, locale),
        };
      }
      item.url = url;
      const headers = parseKeyValueLines(srv.headers_text, true);
      if (headers !== null) item.headers = headers;
    } else {
      const command = String(srv.command || '').trim();
      if (!command) {
        return { error: t('drawer.validationMcpStdioCmd', { name }, locale) };
      }
      item.command = command;
      item.args = parseArgsInput(srv.args_text !== undefined ? srv.args_text : srv.args);
      const srvCwd = String(srv.cwd || '').trim();
      if (srvCwd) item.cwd = srvCwd;
      const env = parseKeyValueLines(srv.env_text, false);
      if (env !== null) item.env = env;
    }

    result.push(item);
  }
  return { items: result };
}

function normalizeCatalogRefs(refs) {
  const seen = new Set();
  const out = [];
  for (const ref of refs || []) {
    const name = String(ref?.name || '').trim();
    const source = String(ref?.source || '').trim();
    if (!name || !source) continue;
    const key = `${source}::${name}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({ name, source, enabled: ref?.enabled !== false });
  }
  return out;
}

function formatCatalogSummary(item) {
  if (item.transport === 'http') {
    return item.url || '';
  }
  const argsStr = formatArgsValue(item.args || []);
  return [item.command || '', argsStr].filter(Boolean).join(' ');
}

function renderSecretKeyTags(envKeys, headerKeys) {
  const tags = [];
  for (const key of envKeys || []) {
    tags.push(`<span class="secret-key-tag mono">${ICONS.lock}<span>ENV:${esc(key)}</span></span>`);
  }
  for (const key of headerKeys || []) {
    tags.push(`<span class="secret-key-tag mono">${ICONS.lock}<span>HDR:${esc(key)}</span></span>`);
  }
  if (!tags.length) return '';
  return `<div class="mcp-keys-row">${tags.join('')}</div>`;
}

function renderInspectorBody(agent, state, inspectorUi) {
  const locale = state.locale ?? DEFAULT_LOCALE;
  const drawer = state.drawer || {};

  return `
    <div class="kv-list">
      <div class="kv-row">
        <span class="kv-key">${esc(t('drawer.nameStatusOrigin', {}, locale))}</span>
        <div class="kv-title-row">
          <strong class="kv-name">${esc(agent.name)}</strong>
          ${renderStatusBadge(agent.status, locale)}
        </div>
        <div class="kv-origin-pair">
          <span class="kv-origin-item">
            <span class="field-hint">${esc(t('drawer.createdBy', {}, locale))}</span>
            ${renderOriginBadge(agent.created_by, locale)}
          </span>
          <span class="kv-origin-item" data-el="inspector-last-called-by">
            <span class="field-hint">${esc(t('drawer.lastCalledBy', {}, locale))}</span>
            ${
              agent.last_called_by
                ? renderOriginBadge(agent.last_called_by, locale)
                : `<span class="source-tag">${esc(t('drawer.notCalled', {}, locale))}</span>`
            }
          </span>
        </div>
      </div>

      <div class="kv-row">
        <span class="kv-key">${esc(t('drawer.cwdLabel', {}, locale))}</span>
        <span class="kv-val mono">${esc(agent.cwd)}</span>
      </div>

      <div class="kv-row">
        <span class="kv-key">${esc(t('drawer.modelPresetSession', {}, locale))}</span>
        <span class="kv-val mono" data-inspector-model="true">${esc(agent.model)} · ${esc(agent.preset_name || t('drawer.customPreset', {}, locale))}</span>
        <span class="field-hint mono">session: ${esc(agent.active_session_id || agent.conversation_id || t('drawer.sessionUninit', {}, locale))}</span>
      </div>
    </div>

    ${renderInspectorMcpSection(agent, state)}

    <div class="kv-list">
      ${renderInspectorOpSnippetSection(agent, state, inspectorUi)}

      <div class="kv-row">
        <span class="kv-key">${esc(t('drawer.systemPromptLabel', {}, locale))}</span>
        <div class="trace-body kv-block trace-body-compact"><pre>${esc(agent.system_prompt || t('drawer.noSystemPrompt', {}, locale))}</pre></div>
      </div>
    </div>

    ${
      drawer.error
        ? `<div class="inline-error-box" role="alert"><div class="inline-error-text">${ICONS.alert}<span>${esc(drawer.error.message || t('common.operationFailed', {}, locale))}</span></div></div>`
        : ''
    }

    ${
      drawer.confirmDeleteAgentId === agent.agent_id
        ? `
      <div class="confirm-strip" role="alert">
        <span>${esc(t('drawer.confirmDeleteAgent', {}, locale))}</span>
        <div class="row-actions-tight">
          <button class="btn btn-outline btn-sm" data-action="cancel-delete-agent" type="button">${esc(t('common.cancel', {}, locale))}</button>
          <button class="btn btn-danger-outline btn-sm" data-confirm-delete-agent="${esc(agent.agent_id)}" type="button">${esc(t('common.confirmDelete', {}, locale))}</button>
        </div>
      </div>
    `
        : ''
    }
  `;
}

function renderInspectorFooter(agent, locale = DEFAULT_LOCALE) {
  const isClosed = agent.status === 'closed';
  return `
    <div class="row-actions">
      <button class="btn btn-outline btn-sm" data-clone-agent="${esc(agent.agent_id)}" type="button">
        ${ICONS.clone}<span>${esc(t('common.clone', {}, locale))}</span>
      </button>
      <button
        class="btn btn-outline btn-sm"
        data-${isClosed ? 'reopen' : 'close'}-agent="${esc(agent.agent_id)}"
        type="button"
      >
        ${ICONS.power}<span>${esc(isClosed ? t('drawer.reopen', {}, locale) : t('common.close', {}, locale))}</span>
      </button>
      <button class="btn btn-danger-outline btn-sm" data-ask-delete-agent="${esc(agent.agent_id)}" type="button">
        ${ICONS.trash}<span>${esc(t('common.delete', {}, locale))}</span>
      </button>
    </div>
    <button
      class="btn btn-primary btn-sm"
      data-edit-agent="${esc(agent.agent_id)}"
      type="button"
      title="${esc(isClosed ? t('drawer.editConfigDisabledTitle', {}, locale) : t('drawer.editConfigTitle', {}, locale))}"
      ${isClosed ? 'disabled' : ''}
    >
      ${esc(t('drawer.editConfig', {}, locale))}
    </button>
  `;
}

function renderPresetsBody(presets, drawer, locale = DEFAULT_LOCALE) {
  if (!presets || presets.length === 0) {
    return `
      <div class="center-state center-state-compact">
        <div class="state-icon-box">${ICONS.book}</div>
        <h3 class="state-title">${esc(t('drawer.presetsEmptyTitle', {}, locale))}</h3>
        <p class="state-desc">${esc(t('drawer.presetsEmptyDesc', {}, locale))}</p>
        <button class="btn btn-primary" data-action="new-preset" type="button">
          ${ICONS.plus}<span>${esc(t('drawer.createFirstPreset', {}, locale))}</span>
        </button>
      </div>
    `;
  }

  return `
    ${
      drawer.error
        ? `<div class="inline-error-box" role="alert"><div class="inline-error-text">${ICONS.alert}<span>${esc(drawer.error.message || t('common.operationFailed', {}, locale))}</span></div></div>`
        : ''
    }
    <div class="stack-col">
      ${presets
        .map((preset) => {
          const mcpCount =
            (Array.isArray(preset.catalog_refs) ? preset.catalog_refs.length : 0) +
            (Array.isArray(preset.mcp_servers) ? preset.mcp_servers.length : 0);
          const askingDel = drawer.confirmDeletePresetId === preset.preset_id;

          return `
            <div class="preset-item">
              <div class="preset-head">
                <div class="preset-head-left">
                  <span class="preset-name truncate" title="${esc(preset.name)}">${esc(preset.name)}</span>
                  ${renderOriginBadge(preset.created_by, locale)}
                </div>
                <span class="source-tag mono">${esc(preset.model)}</span>
              </div>
              <div class="preset-desc">${esc(preset.description || t('drawer.noDescription', {}, locale))}</div>
              <div class="preset-meta-row">
                <span class="field-hint">${esc(t('drawer.presetMcpCount', { count: mcpCount }, locale))}</span>
                <div class="row-actions-tight">
                  <button class="btn btn-outline btn-sm" data-use-preset="${esc(preset.preset_id)}" type="button">${esc(t('drawer.createAgentFromPreset', {}, locale))}</button>
                  <button class="btn btn-ghost btn-sm" data-edit-preset="${esc(preset.preset_id)}" type="button">${esc(t('common.edit', {}, locale))}</button>
                  <button class="btn btn-ghost btn-sm" data-ask-delete-preset="${esc(preset.preset_id)}" type="button">${esc(t('common.delete', {}, locale))}</button>
                </div>
              </div>
              ${
                askingDel
                  ? `
                <div class="confirm-strip" role="alert">
                  <span>${esc(t('drawer.confirmDeletePreset', { name: preset.name }, locale))}</span>
                  <div class="row-actions-tight">
                    <button class="btn btn-outline btn-xs" data-action="cancel-delete-preset" type="button">${esc(t('common.cancel', {}, locale))}</button>
                    <button class="btn btn-danger-outline btn-xs" data-confirm-delete-preset="${esc(preset.preset_id)}" type="button">${esc(t('common.confirmDelete', {}, locale))}</button>
                  </div>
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

function renderMcpCatalogSection(form, mcpCatalog, locale = DEFAULT_LOCALE) {
  const catalog = mcpCatalog || { loading: false, items: [], warnings: [], error: null };
  const selectedRefs = normalizeCatalogRefs(form.catalog_refs);
  const selectedByKey = new Map(selectedRefs.map((r) => [`${r.source}::${r.name}`, r]));
  const items = Array.isArray(catalog.items) ? catalog.items : [];
  const warnings = Array.isArray(catalog.warnings) ? catalog.warnings : [];

  let contentHtml = '';
  if (catalog.loading) {
    contentHtml = `
      <div class="stack-col-sm">
        <div class="skel skel-catalog-row"></div>
        <div class="skel skel-catalog-row"></div>
      </div>
    `;
  } else if (catalog.error) {
    contentHtml = `
      <div class="inline-error-box inline-error-compact" role="alert">
        <div class="inline-error-text">
          ${ICONS.alert}
          <span>${esc(catalog.error.message || t('drawer.catalogLoadFailed', {}, locale))}</span>
        </div>
        <button class="btn btn-outline btn-xs" data-action="refresh-catalog" type="button">${esc(t('common.retry', {}, locale))}</button>
      </div>
    `;
  } else if (items.length === 0) {
    contentHtml = `<span class="field-hint">${esc(t('drawer.catalogEmpty', {}, locale))}</span>`;
  } else {
    contentHtml = `
      <div class="catalog-list">
        ${items
          .map((item) => {
            const key = `${item.source}::${item.name}`;
            const isBlocked = Boolean(String(item.blocked_reason || '').trim());
            const selectedRef = !isBlocked ? selectedByKey.get(key) || null : null;
            const checked = Boolean(selectedRef);
            const isRefStopped = Boolean(selectedRef && selectedRef.enabled === false);
            const summary = formatCatalogSummary(item);
            const itemTitle = isBlocked
              ? t(
                  'drawer.catalogBlockedTitle',
                  {
                    prefix: item.source_path ? `${item.source_path} · ` : '',
                    reason: item.blocked_reason,
                  },
                  locale,
                )
              : item.source_path || '';
            return `
              <label class="catalog-item ${checked ? 'selected' : ''} ${isBlocked ? 'is-blocked' : ''}"${isBlocked ? ' data-mcp-blocked="true"' : ''} title="${esc(itemTitle)}">
                <input
                  type="checkbox"
                  data-catalog-ref="${esc(key)}"
                  ${checked ? 'checked' : ''}
                  ${isBlocked ? 'disabled' : ''}
                />
                <span class="catalog-item-main">
                  <span class="catalog-item-top">
                    <span class="catalog-item-name mono">${esc(item.name)}</span>
                    ${renderMcpSourceBadge(item.source, locale)}
                    <span class="source-tag">${esc(item.transport)}</span>
                    ${isBlocked ? `<span class="source-tag catalog-blocked">${esc(t('mcp.blockedAntiRecursion', {}, locale))}</span>` : ''}
                    ${!isBlocked && isRefStopped ? `<span class="source-tag">${esc(t('drawer.catalogStopped', {}, locale))}</span>` : ''}
                    ${!isBlocked && !isRefStopped && item.enabled === false ? `<span class="source-tag">${esc(t('drawer.catalogDisabled', {}, locale))}</span>` : ''}
                  </span>
                  ${summary ? `<span class="catalog-item-cmd mono truncate" title="${esc(summary)}">${esc(summary)}</span>` : ''}
                  ${renderSecretKeyTags(item.env_keys, item.header_keys)}
                </span>
              </label>
            `;
          })
          .join('')}
      </div>
    `;
  }

  return `
    <div class="field-group">
      <div class="field-label">
        <span>${esc(t('drawer.catalogLabel', { count: selectedRefs.length }, locale))}</span>
        <button class="btn btn-ghost btn-xs" data-action="refresh-catalog" type="button">
          ${ICONS.refresh}<span>${esc(t('drawer.refreshList', {}, locale))}</span>
        </button>
      </div>
      <div class="catalog-panel">
        ${contentHtml}
        ${
          warnings.length > 0
            ? `
          <div class="inline-warn-box">
            <strong>${esc(t('drawer.configWarnings', { count: warnings.length }, locale))}</strong>
            ${warnings.map((w) => `<span class="mono warn-line">${esc(w)}</span>`).join('')}
          </div>
        `
            : ''
        }
      </div>
    </div>
  `;
}

function renderEntityFormBody(state, mcpImportUi = null) {
  const locale = state.locale ?? DEFAULT_LOCALE;
  const { drawer, meta, presets, mcpCatalog } = state;
  const form = drawer.form || {};
  const isPreset = drawer.type === 'preset-form';
  const isEdit = drawer.type === 'edit';
  const lockCwd = isEdit || Boolean(drawer.lockCwd);

  const models = Array.isArray(state.modelsCatalog?.data?.models)
    ? state.modelsCatalog.data.models
    : Array.isArray(meta?.models)
      ? meta.models
      : [];
  const knownProjects = Array.from(
    new Set(
      [
        ...(state.projects || []).map(extractProjectCwd),
        ...(meta?.known_projects || []).map(extractProjectCwd),
      ].filter(Boolean),
    ),
  );

  const currentModel = form.model || meta?.default_model || '';
  const hasCurrentModel = models.some((m) => m.id === currentModel);
  const customServers = Array.isArray(form.mcp_servers) ? form.mcp_servers : [];

  const formErrorText =
    drawer.validationError ||
    (drawer.error
      ? `${drawer.error.code ? `[${drawer.error.code}] ` : ''}${drawer.error.message || t('common.operationFailed', {}, locale)}`
      : '');

  return `
    ${
      !meta
        ? `<div class="inline-warn-box">${esc(t('drawer.waitingMeta', {}, locale))}</div>`
        : ''
    }

    ${
      !isPreset && !isEdit
        ? `
      <div class="field-group">
        <label class="field-label" for="fPreset">${esc(t('drawer.importPresetLabel', {}, locale))} <span class="field-hint">${esc(t('drawer.optionalHint', {}, locale))}</span></label>
        <select class="select-control select-md" id="fPreset" data-field-key="preset_id">
          <option value="">${esc(t('drawer.noPresetCustom', {}, locale))}</option>
          ${(presets || [])
            .map(
              (p) =>
                `<option value="${esc(p.preset_id)}" ${form.preset_id === p.preset_id ? 'selected' : ''}>${esc(p.name)} (${esc(p.model)})</option>`,
            )
            .join('')}
        </select>
      </div>
    `
        : ''
    }

    <div class="field-row-2">
      <div class="field-group">
        <label class="field-label" for="fName">${esc(isPreset ? t('drawer.presetNameLabel', {}, locale) : t('drawer.agentNameLabel', {}, locale))} ${!isPreset ? `<span class="field-hint">${esc(t('drawer.autoNameHint', {}, locale))}</span>` : ''}</label>
        <input
          class="input-control"
          id="fName"
          data-field-key="name"
          value="${esc(form.name || '')}"
          placeholder="${esc(isPreset ? t('drawer.presetNamePlaceholder', {}, locale) : t('drawer.agentNamePlaceholder', {}, locale))}"
        />
      </div>
      <div class="field-group">
        <label class="field-label" for="fModel">${esc(t('drawer.modelLabel', {}, locale))}</label>
        <select class="select-control select-md" id="fModel" data-field-key="model">
          ${
            !hasCurrentModel && currentModel
              ? `<option value="${esc(currentModel)}" selected>${esc(currentModel)}</option>`
              : ''
          }
          ${
            models.length === 0 && !currentModel
              ? `<option value="">${esc(t('drawer.waitingModels', {}, locale))}</option>`
              : models
                  .map(
                    (m) =>
                      `<option value="${esc(m.id)}" ${currentModel === m.id ? 'selected' : ''}>${esc(m.label || m.id)}${m.is_default ? esc(t('drawer.modelDefaultSuffix', {}, locale)) : ''}</option>`,
                  )
                  .join('')
          }
        </select>
        ${meta?.models_error ? `<span class="field-hint">${esc(meta.models_error)}</span>` : ''}
      </div>
    </div>

    ${
      isPreset
        ? `
      <div class="field-group">
        <label class="field-label" for="fDesc">${esc(t('drawer.purposeLabel', {}, locale))}</label>
        <input
          class="input-control"
          id="fDesc"
          data-field-key="description"
          value="${esc(form.description || '')}"
          placeholder="${esc(t('drawer.purposePlaceholder', {}, locale))}"
        />
      </div>
      <div class="field-group">
        <label class="field-label" for="fCwd">${esc(t('drawer.presetCwdLabel', {}, locale))} <span class="field-hint">${esc(t('drawer.presetCwdHint', {}, locale))}</span></label>
        <input
          class="input-control mono"
          id="fCwd"
          data-field-key="cwd"
          value="${esc(form.cwd || '')}"
          placeholder="/path/to/project"
        />
        ${
          knownProjects.length > 0
            ? `<div class="tool-presets-row">${knownProjects
                .map((p) => `<button class="chip-btn" type="button" data-pick-cwd="${esc(p)}" title="${esc(p)}">${esc(shortProjectName(p, locale))}</button>`)
                .join('')}</div>`
            : ''
        }
      </div>
    `
        : `
      <div class="field-group">
        <label class="field-label" for="fCwd">
          <span>${esc(t('drawer.cwdLabel', {}, locale))} ${lockCwd ? '' : '*'}</span>
          <span class="field-hint">${esc(isEdit ? t('drawer.cwdImmutableHint', {}, locale) : drawer.lockCwd ? t('drawer.cwdLockedHint', {}, locale) : t('drawer.cwdIsolatedHint', {}, locale))}</span>
        </label>
        <input
          class="input-control mono ${lockCwd ? 'input-readonly' : ''}"
          id="fCwd"
          data-field-key="cwd"
          value="${esc(form.cwd || '')}"
          placeholder="/home/user/project"
          ${lockCwd ? 'readonly disabled' : ''}
        />
        ${
          isEdit
            ? `<span class="field-hint">${ICONS.lock} ${esc(t('drawer.cwdEditLockNote', {}, locale))}</span>`
            : drawer.lockCwd
              ? `<span class="field-hint">${ICONS.lock} ${esc(t('drawer.cwdProjectLockNote', {}, locale))}</span>`
              : knownProjects.length > 0
                ? `<div class="tool-presets-row">${knownProjects
                    .map((p) => `<button class="chip-btn" type="button" data-pick-cwd="${esc(p)}" title="${esc(p)}">${esc(shortProjectName(p, locale))}</button>`)
                    .join('')}</div>`
                : ''
        }
      </div>
    `
    }

    <div class="field-group">
      <div class="field-label">
        <label for="fPrompt">${esc(t('drawer.systemPromptFieldLabel', {}, locale))}</label>
      </div>
      <textarea
        class="textarea-control"
        id="fPrompt"
        data-field-key="system_prompt"
        placeholder="${esc(t('drawer.systemPromptPlaceholder', {}, locale))}"
      >${esc(form.system_prompt || '')}</textarea>
      <span class="field-hint">${esc(t('drawer.systemPromptHint', {}, locale))}</span>
    </div>

    ${renderMcpCatalogSection(form, mcpCatalog, locale)}

    <div class="field-group">
      <div class="field-label">
        <span>${esc(t('drawer.customMcpsLabel', { count: customServers.length }, locale))}</span>
        <label class="toggle-check">
          <input type="checkbox" id="fInheritMcp" data-field-key="inherit_mcp" ${form.inherit_mcp ? 'checked' : ''} />
          <span>inherit_mcp</span>
        </label>
      </div>
      <div class="mcp-list">
        ${customServers
          .map((srv, idx) => {
            const transport = srv.transport === 'http' ? 'http' : 'stdio';
            const argsVal = srv.args_text !== undefined ? srv.args_text : formatArgsValue(srv.args);
            const hasSavedEnv = Array.isArray(srv.env_keys) && srv.env_keys.length > 0;
            const hasSavedHeaders = Array.isArray(srv.header_keys) && srv.header_keys.length > 0;

            return `
              <div class="mcp-row">
                <div class="mcp-row-head">
                  <input
                    class="input-control input-sm"
                    data-mcp-field="${idx}::name"
                    data-field-key="mcp-${idx}-name"
                    value="${esc(srv.name || '')}"
                    placeholder="${esc(t('drawer.mcpNamePlaceholder', {}, locale))}"
                  />
                  <select
                    class="select-control select-transport"
                    data-mcp-field="${idx}::transport"
                    data-field-key="mcp-${idx}-transport"
                    aria-label="${esc(t('drawer.mcpTransportAria', {}, locale))}"
                  >
                    <option value="stdio" ${transport === 'stdio' ? 'selected' : ''}>stdio</option>
                    <option value="http" ${transport === 'http' ? 'selected' : ''}>http</option>
                  </select>
                  <label class="toggle-check" title="${esc(t('drawer.mcpEnableTitle', {}, locale))}">
                    <input type="checkbox" data-mcp-enabled="${idx}" ${srv.enabled !== false ? 'checked' : ''} />
                    <span>${esc(t('common.enable', {}, locale))}</span>
                  </label>
                  <button class="btn btn-ghost btn-xs" data-remove-mcp="${idx}" type="button" aria-label="${esc(t('drawer.mcpRemoveAria', {}, locale))}">
                    ${ICONS.trash}
                  </button>
                </div>

                ${
                  transport === 'http'
                    ? `
                  <input
                    class="input-control input-sm mono"
                    data-mcp-field="${idx}::url"
                    data-field-key="mcp-${idx}-url"
                    value="${esc(srv.url || '')}"
                    placeholder="http://127.0.0.1:4102/mcp"
                  />
                  ${hasSavedHeaders ? renderSecretKeyTags([], srv.header_keys) : ''}
                  <textarea
                    class="textarea-control textarea-sm mono"
                    data-mcp-field="${idx}::headers_text"
                    data-field-key="mcp-${idx}-headers"
                    placeholder="${esc(hasSavedHeaders ? t('drawer.mcpHeadersSavedPlaceholder', {}, locale) : t('drawer.mcpHeadersPlaceholder', {}, locale))}"
                  >${esc(srv.headers_text || '')}</textarea>
                `
                    : `
                  <div class="mcp-stdio-grid">
                    <input
                      class="input-control input-sm mono"
                      data-mcp-field="${idx}::command"
                      data-field-key="mcp-${idx}-command"
                      value="${esc(srv.command || '')}"
                      placeholder="command"
                    />
                    <input
                      class="input-control input-sm mono"
                      data-mcp-field="${idx}::args_text"
                      data-field-key="mcp-${idx}-args"
                      value="${esc(argsVal)}"
                      placeholder="${esc(t('drawer.mcpArgsPlaceholder', {}, locale))}"
                    />
                  </div>
                  ${hasSavedEnv ? renderSecretKeyTags(srv.env_keys, []) : ''}
                  <textarea
                    class="textarea-control textarea-sm mono"
                    data-mcp-field="${idx}::env_text"
                    data-field-key="mcp-${idx}-env"
                    placeholder="${esc(hasSavedEnv ? t('drawer.mcpEnvSavedPlaceholder', {}, locale) : t('drawer.mcpEnvPlaceholder', {}, locale))}"
                  >${esc(srv.env_text || '')}</textarea>
                `
                }
              </div>
            `;
          })
          .join('')}
        <div class="row-actions">
          <button class="btn btn-outline btn-sm" data-action="add-mcp" type="button">
            ${ICONS.plus}<span>${esc(t('drawer.addCustomMcp', {}, locale))}</span>
          </button>
          <button
            class="btn btn-ghost btn-sm"
            data-action="toggle-mcp-json-import"
            type="button"
            aria-expanded="${mcpImportUi?.open ? 'true' : 'false'}"
          >
            ${ICONS.code}<span>${esc(t('drawer.pasteJsonImport', {}, locale))}</span>
          </button>
        </div>
        ${
          mcpImportUi?.open
            ? `
          <div class="mcp-json-import-box" data-el="mcp-json-import-box">
            <div class="field-hint">${esc(t('drawer.mcpJsonImportHintBefore', {}, locale))}<code>mcpServers</code>${esc(t('drawer.mcpJsonImportHintAfter', {}, locale))}</div>
            <textarea
              class="textarea-control textarea-sm mono"
              data-el="mcp-json-input"
              data-field-key="mcp-json-input"
              rows="6"
              placeholder='{"mcpServers": {"name": {"command": "...", "args": [...]}}}'
            >${esc(mcpImportUi.text || '')}</textarea>
            <div
              class="inline-error-box inline-error-compact"
              data-el="mcp-json-error"
              role="alert"
              ${mcpImportUi.error ? '' : 'hidden'}
            >
              <div class="inline-error-text">
                ${ICONS.alert}
                <span>${esc(mcpImportUi.error || '')}</span>
              </div>
            </div>
            <div class="row-actions">
              <button class="btn btn-outline btn-sm" data-action="apply-mcp-json-import" type="button">${esc(t('drawer.importAndMerge', {}, locale))}</button>
              <button class="btn btn-ghost btn-sm" data-action="cancel-mcp-json-import" type="button">${esc(t('common.cancel', {}, locale))}</button>
            </div>
          </div>
        `
            : ''
        }
      </div>
    </div>

    ${
      formErrorText
        ? `<div class="inline-error-box" role="alert"><div class="inline-error-text">${ICONS.alert}<span>${esc(formErrorText)}</span></div></div>`
        : ''
    }
  `;
}

function submitCurrentForm(ctx) {
  const { state, callbacks } = ctx;
  const locale = state.locale ?? DEFAULT_LOCALE;
  const drawer = state.drawer;
  if (!drawer || !drawer.form) return;
  const form = drawer.form;
  const isPreset = drawer.type === 'preset-form';
  const isEdit = drawer.type === 'edit';

  const trimmedName = String(form.name || '').trim();
  if ((isPreset || isEdit) && !trimmedName) {
    callbacks.onFormValidationError?.(
      isPreset ? t('drawer.validationPresetName', {}, locale) : t('drawer.validationAgentName', {}, locale),
    );
    return;
  }

  const trimmedCwd = String(form.cwd || '').trim();
  if (!isPreset && !isEdit && !trimmedCwd) {
    callbacks.onFormValidationError?.(t('drawer.validationCwd', {}, locale));
    return;
  }

  const mcpBuilt = buildCustomMcpInputs(form.mcp_servers, locale);
  if (mcpBuilt.error) {
    callbacks.onFormValidationError?.(mcpBuilt.error);
    return;
  }

  const catalogRefs = normalizeCatalogRefs(form.catalog_refs);
  const model = String(form.model || state.meta?.default_model || '').trim() || undefined;

  if (isPreset) {
    const presetPayload = {
      name: trimmedName,
      description: String(form.description || ''),
      model,
      system_prompt: String(form.system_prompt || ''),
      inherit_mcp: Boolean(form.inherit_mcp),
      catalog_refs: catalogRefs,
      mcp_servers: mcpBuilt.items,
    };
    if (trimmedCwd) presetPayload.cwd = trimmedCwd;

    if (form.preset_id) {
      callbacks.onSubmitPresetUpdate?.(form.preset_id, presetPayload);
    } else {
      presetPayload.created_by = 'human';
      callbacks.onSubmitPresetCreate?.(presetPayload);
    }
    return;
  }

  if (isEdit) {
    // UpdateAgentRequest: NEVER include cwd (backend enforces 422 CWD_IMMUTABLE).
    const updatePayload = {
      model,
      system_prompt: String(form.system_prompt || ''),
      inherit_mcp: Boolean(form.inherit_mcp),
      catalog_refs: catalogRefs,
      mcp_servers: mcpBuilt.items,
    };
    if (trimmedName) updatePayload.name = trimmedName;
    callbacks.onSubmitAgentUpdate?.(drawer.agentId || form.agent_id, updatePayload);
    return;
  }

  const createPayload = {
    cwd: trimmedCwd,
    model,
    system_prompt: String(form.system_prompt || ''),
    inherit_mcp: Boolean(form.inherit_mcp),
    catalog_refs: catalogRefs,
    mcp_servers: mcpBuilt.items,
    created_by: 'human',
  };
  if (trimmedName) createPayload.name = trimmedName;
  if (form.preset_id) createPayload.preset_id = form.preset_id;
  callbacks.onSubmitAgentCreate?.(createPayload);
}

function mountDrawerShell(backdropEl, locale = DEFAULT_LOCALE) {
  backdropEl.innerHTML = `
    <div class="drawer-panel">
      <div class="drawer-header">
        <div class="drawer-header-text">
          <h2 class="drawer-title truncate" data-el="drawer-title">${esc(t('drawer.defaultTitle', {}, locale))}</h2>
          <div class="drawer-subtitle truncate" data-el="drawer-subtitle"></div>
        </div>
        <button class="icon-btn" data-action="close-drawer" type="button" aria-label="${esc(t('drawer.closeAria', {}, locale))}">
          ${ICONS.close}
        </button>
      </div>
      <div class="drawer-body" data-el="drawer-body"></div>
      <div class="drawer-footer" data-el="drawer-footer"></div>
    </div>
  `;

  backdropEl.addEventListener('click', (event) => {
    const ctx = mountedCtx.get(backdropEl);
    if (!ctx) return;
    const { state, callbacks } = ctx;

    if (event.target === backdropEl) {
      callbacks.onClose?.();
      return;
    }

    const btn = event.target.closest('button');
    if (!btn) return;

    if (btn.dataset.action === 'close-drawer') {
      callbacks.onClose?.();
      return;
    }

    // Sub-drawer click delegation
    const drawerType = state.drawer?.type;
    if (drawerType === 'history' && handleHistoryDrawerClick(btn, state, callbacks)) return;
    if (drawerType === 'quota' && handleQuotaDrawerClick(btn, state, callbacks)) return;
    if (drawerType === 'fs-browser' && handleFsDrawerClick(btn, state, callbacks)) return;
    if (drawerType === 'inspector') {
      const inspectorUi = getInspectorUi(backdropEl, state.drawer, state.agent?.agent_id);
      const res = handleInspectorMcpClick(btn, state, callbacks, inspectorUi);
      if (res.handled) {
        if (res.rerenderLocal) {
          renderDrawer(backdropEl, state, callbacks);
        }
        if (res.clearCopiedLater) {
          if (inspectorUi.copyTimer) clearTimeout(inspectorUi.copyTimer);
          inspectorUi.copyTimer = setTimeout(() => {
            inspectorUi.copiedOpSnippet = false;
            inspectorUi.copyTimer = null;
            const latest = mountedCtx.get(backdropEl);
            if (latest && latest.state?.drawer?.type === 'inspector') {
              renderDrawer(backdropEl, latest.state, latest.callbacks);
            }
          }, 1600);
        }
        return;
      }
    }

    if (btn.dataset.copyText !== undefined) {
      callbacks.onCopyText?.(
        btn.dataset.copyText,
        btn.dataset.copyLabel || t('common.copyContent', {}, state.locale ?? DEFAULT_LOCALE),
      );
      return;
    }
    if (btn.dataset.editAgent) {
      callbacks.onEditAgent?.(btn.dataset.editAgent);
      return;
    }
    if (btn.dataset.cloneAgent) {
      callbacks.onCloneAgent?.(btn.dataset.cloneAgent);
      return;
    }
    if (btn.dataset.closeAgent) {
      callbacks.onCloseAgent?.(btn.dataset.closeAgent);
      return;
    }
    if (btn.dataset.reopenAgent) {
      callbacks.onReopenAgent?.(btn.dataset.reopenAgent);
      return;
    }
    if (btn.dataset.askDeleteAgent) {
      callbacks.onRequestDeleteAgent?.(btn.dataset.askDeleteAgent);
      return;
    }
    if (btn.dataset.action === 'cancel-delete-agent') {
      callbacks.onCancelDeleteAgent?.();
      return;
    }
    if (btn.dataset.confirmDeleteAgent) {
      callbacks.onConfirmDeleteAgent?.(btn.dataset.confirmDeleteAgent);
      return;
    }
    if (btn.dataset.usePreset) {
      callbacks.onUsePreset?.(btn.dataset.usePreset);
      return;
    }
    if (btn.dataset.editPreset) {
      callbacks.onEditPreset?.(btn.dataset.editPreset);
      return;
    }
    if (btn.dataset.action === 'new-preset') {
      callbacks.onNewPreset?.();
      return;
    }
    if (btn.dataset.askDeletePreset) {
      callbacks.onRequestDeletePreset?.(btn.dataset.askDeletePreset);
      return;
    }
    if (btn.dataset.action === 'cancel-delete-preset') {
      callbacks.onCancelDeletePreset?.();
      return;
    }
    if (btn.dataset.confirmDeletePreset) {
      callbacks.onConfirmDeletePreset?.(btn.dataset.confirmDeletePreset);
      return;
    }
    if (btn.dataset.pickCwd) {
      callbacks.onFormChange?.({ cwd: btn.dataset.pickCwd }, { rerender: true });
      callbacks.onRefreshMcpCatalog?.(btn.dataset.pickCwd);
      return;
    }
    if (btn.dataset.action === 'refresh-catalog') {
      const cwd = String(state.drawer?.form?.cwd || '').trim();
      callbacks.onRefreshMcpCatalog?.(cwd);
      return;
    }
    if (btn.dataset.action === 'add-mcp') {
      const current = Array.isArray(state.drawer?.form?.mcp_servers)
        ? [...state.drawer.form.mcp_servers]
        : [];
      current.push({
        name: '',
        transport: 'stdio',
        command: '',
        args_text: '',
        url: '',
        env_text: '',
        headers_text: '',
        enabled: true,
      });
      callbacks.onFormChange?.({ mcp_servers: current }, { rerender: true });
      return;
    }
    if (btn.dataset.action === 'toggle-mcp-json-import') {
      const ui = getMcpImportUi(backdropEl, state.drawer);
      ui.open = !ui.open;
      ui.error = '';
      renderDrawer(backdropEl, state, callbacks);
      if (ui.open) {
        const inputEl = backdropEl.querySelector('[data-el="mcp-json-input"]');
        if (inputEl && typeof inputEl.focus === 'function') inputEl.focus();
      }
      return;
    }
    if (btn.dataset.action === 'cancel-mcp-json-import') {
      const ui = getMcpImportUi(backdropEl, state.drawer);
      ui.open = false;
      ui.text = '';
      ui.error = '';
      renderDrawer(backdropEl, state, callbacks);
      return;
    }
    if (btn.dataset.action === 'apply-mcp-json-import') {
      const ui = getMcpImportUi(backdropEl, state.drawer);
      const inputEl = backdropEl.querySelector('[data-el="mcp-json-input"]');
      if (inputEl) ui.text = inputEl.value;
      const parsed = parseMcpServersJsonText(ui.text, state.locale ?? DEFAULT_LOCALE);
      if (parsed.error) {
        ui.error = parsed.error;
        renderDrawer(backdropEl, state, callbacks);
        return;
      }
      const current = Array.isArray(state.drawer?.form?.mcp_servers)
        ? state.drawer.form.mcp_servers
        : [];
      const merged = mergeImportedMcpServers(current, parsed.items);
      ui.open = false;
      ui.text = '';
      ui.error = '';
      callbacks.onFormChange?.({ mcp_servers: merged }, { rerender: true });
      return;
    }
    if (btn.dataset.removeMcp !== undefined) {
      const idx = Number(btn.dataset.removeMcp);
      const current = Array.isArray(state.drawer?.form?.mcp_servers)
        ? [...state.drawer.form.mcp_servers]
        : [];
      current.splice(idx, 1);
      callbacks.onFormChange?.({ mcp_servers: current }, { rerender: true });
      return;
    }
    if (btn.dataset.action === 'submit-form') {
      submitCurrentForm(ctx);
    }
  });

  backdropEl.addEventListener('input', (event) => {
    const ctx = mountedCtx.get(backdropEl);
    if (!ctx) return;
    const { state, callbacks } = ctx;
    const el = event.target;
    const drawerType = state.drawer?.type;

    if (drawerType === 'history' && handleHistoryDrawerInput(el, state, callbacks)) return;
    if (drawerType === 'quota' && handleQuotaDrawerInput(el, state, callbacks)) return;
    if (drawerType === 'fs-browser' && handleFsDrawerInput(el, state, callbacks)) return;

    const form = state.drawer?.form;
    if (!form) return;

    if (el.id === 'fName') {
      callbacks.onFormChange?.({ name: el.value }, { rerender: false });
      return;
    }
    if (el.id === 'fCwd') {
      callbacks.onFormChange?.({ cwd: el.value }, { rerender: false });
      return;
    }
    if (el.id === 'fDesc') {
      callbacks.onFormChange?.({ description: el.value }, { rerender: false });
      return;
    }
    if (el.id === 'fPrompt') {
      callbacks.onFormChange?.({ system_prompt: el.value }, { rerender: false });
      return;
    }
    if (el.dataset.el === 'mcp-json-input') {
      const ui = getMcpImportUi(backdropEl, state.drawer);
      ui.text = el.value;
      if (ui.error) {
        ui.error = '';
        const errBox = backdropEl.querySelector('[data-el="mcp-json-error"]');
        if (errBox) errBox.hidden = true;
      }
      return;
    }
    if (el.dataset.mcpField) {
      const [idxStr, field] = el.dataset.mcpField.split('::');
      const idx = Number(idxStr);
      const list = Array.isArray(form.mcp_servers) ? form.mcp_servers.map((s) => ({ ...s })) : [];
      if (list[idx]) {
        list[idx][field] = el.value;
        callbacks.onFormChange?.({ mcp_servers: list }, { rerender: false });
      }
    }
  });

  backdropEl.addEventListener('keydown', (event) => {
    const ctx = mountedCtx.get(backdropEl);
    if (!ctx) return;
    const { state, callbacks } = ctx;
    if (state.drawer?.type === 'fs-browser' && handleFsDrawerKeydown(event, state, callbacks)) {
      return;
    }
    if (event.key === 'Escape') {
      callbacks.onClose?.();
    }
  });

  backdropEl.addEventListener('change', (event) => {
    const ctx = mountedCtx.get(backdropEl);
    if (!ctx) return;
    const { state, callbacks } = ctx;
    const form = state.drawer?.form;
    if (!form) return;
    const el = event.target;

    if (el.id === 'fPreset') {
      callbacks.onApplyPresetToForm?.(el.value);
      return;
    }
    if (el.id === 'fCwd' && !el.disabled) {
      callbacks.onRefreshMcpCatalog?.(el.value.trim());
      return;
    }
    if (el.id === 'fModel') {
      callbacks.onFormChange?.({ model: el.value }, { rerender: false });
      return;
    }
    if (el.id === 'fInheritMcp') {
      callbacks.onFormChange?.({ inherit_mcp: el.checked }, { rerender: false });
      return;
    }
    if (el.dataset.catalogRef) {
      if (el.disabled) return;
      const sep = el.dataset.catalogRef.indexOf('::');
      if (sep > 0) {
        const source = el.dataset.catalogRef.slice(0, sep);
        const name = el.dataset.catalogRef.slice(sep + 2);
        const cur = normalizeCatalogRefs(form.catalog_refs);
        const next = el.checked
          ? normalizeCatalogRefs([...cur, { name, source, enabled: true }])
          : cur.filter((r) => !(r.source === source && r.name === name));
        callbacks.onFormChange?.({ catalog_refs: next }, { rerender: true });
      }
      return;
    }
    if (el.dataset.mcpEnabled !== undefined) {
      const idx = Number(el.dataset.mcpEnabled);
      const list = Array.isArray(form.mcp_servers) ? form.mcp_servers.map((s) => ({ ...s })) : [];
      if (list[idx]) {
        list[idx].enabled = el.checked;
        callbacks.onFormChange?.({ mcp_servers: list }, { rerender: false });
      }
      return;
    }
    if (el.dataset.mcpField && el.dataset.mcpField.endsWith('::transport')) {
      const idx = Number(el.dataset.mcpField.split('::')[0]);
      const list = Array.isArray(form.mcp_servers) ? form.mcp_servers.map((s) => ({ ...s })) : [];
      if (list[idx]) {
        list[idx].transport = el.value;
        callbacks.onFormChange?.({ mcp_servers: list }, { rerender: true });
      }
    }
  });
}

function captureFocusSnapshot(backdropEl) {
  const active = document.activeElement;
  if (!active || !backdropEl.contains(active)) return null;
  const fieldKey = active.dataset?.fieldKey;
  if (!fieldKey) return null;
  return {
    fieldKey,
    selectionStart: typeof active.selectionStart === 'number' ? active.selectionStart : null,
    selectionEnd: typeof active.selectionEnd === 'number' ? active.selectionEnd : null,
  };
}

function restoreFocusSnapshot(backdropEl, snapshot) {
  if (!snapshot) return;
  const escapedKey =
    typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
      ? CSS.escape(snapshot.fieldKey)
      : String(snapshot.fieldKey).replace(/["\\]/g, '\\$&');
  const target = backdropEl.querySelector(`[data-field-key="${escapedKey}"]`);
  if (!target || typeof target.focus !== 'function') return;
  target.focus();
  if (
    snapshot.selectionStart !== null &&
    snapshot.selectionEnd !== null &&
    typeof target.setSelectionRange === 'function'
  ) {
    try {
      target.setSelectionRange(snapshot.selectionStart, snapshot.selectionEnd);
    } catch (_err) {
      // Ignore input types that do not support selection range.
    }
  }
}

export function renderDrawer(backdropEl, state, callbacks = {}) {
  if (!backdropEl) return;
  const locale = state.locale ?? DEFAULT_LOCALE;

  if (!mountedCtx.has(backdropEl)) {
    mountDrawerShell(backdropEl, locale);
  }
  mountedCtx.set(backdropEl, { state, callbacks });

  const closeBtn = backdropEl.querySelector('.drawer-header [data-action="close-drawer"]');
  if (closeBtn) {
    const closeAria = t('drawer.closeAria', {}, locale);
    if (closeBtn.getAttribute('aria-label') !== closeAria) {
      closeBtn.setAttribute('aria-label', closeAria);
    }
  }

  const drawer = state.drawer;
  if (!drawer) {
    mcpImportUiByBackdrop.delete(backdropEl);
    const prevUi = inspectorUiByBackdrop.get(backdropEl);
    if (prevUi?.copyTimer) clearTimeout(prevUi.copyTimer);
    inspectorUiByBackdrop.delete(backdropEl);
    backdropEl.classList.remove('open');
    return;
  }

  const focusSnapshot = captureFocusSnapshot(backdropEl);
  const titleEl = backdropEl.querySelector('[data-el="drawer-title"]');
  const subtitleEl = backdropEl.querySelector('[data-el="drawer-subtitle"]');
  const bodyEl = backdropEl.querySelector('[data-el="drawer-body"]');
  const footerEl = backdropEl.querySelector('[data-el="drawer-footer"]');
  const prevScrollTop = bodyEl ? bodyEl.scrollTop : 0;

  let subtitle = '';

  if (drawer.type === 'history') {
    const agent = state.agent;
    titleEl.textContent = t('drawer.historyTitle', {}, locale);
    subtitle = agent ? `${agent.name} · ${agent.cwd}` : '';
    bodyEl.innerHTML = renderHistoryDrawerBody(state);
    footerEl.innerHTML = renderHistoryDrawerFooter(state);
  } else if (drawer.type === 'quota') {
    titleEl.textContent = t('drawer.runtimeQuotaTitle', {}, locale);
    subtitle = t('drawer.runtimeQuotaSubtitle', {}, locale);
    bodyEl.innerHTML = renderQuotaDrawerBody(state);
    footerEl.innerHTML = renderQuotaDrawerFooter(state);
  } else if (drawer.type === 'fs-browser') {
    titleEl.textContent = t('drawer.fsTitle', {}, locale);
    subtitle = t('drawer.fsSubtitle', {}, locale);
    bodyEl.innerHTML = renderFsDrawerBody(state);
    footerEl.innerHTML = renderFsDrawerFooter(state);
  } else if (drawer.type === 'inspector') {
    const agent = state.agent;
    if (!agent) {
      backdropEl.classList.remove('open');
      return;
    }
    const inspectorUi = getInspectorUi(backdropEl, drawer, agent.agent_id);
    titleEl.textContent = t('drawer.inspectorTitle', {}, locale);
    subtitle = `${agent.agent_id} · ${agent.model}`;
    bodyEl.innerHTML = renderInspectorBody(agent, state, inspectorUi);
    footerEl.innerHTML = renderInspectorFooter(agent, locale);
    if (drawer.focusSection === 'mcps') {
      const focusKey = `${agent.agent_id}::${drawer.openedAt || 'mcps'}`;
      if (inspectorUi.scrolledFocusKey !== focusKey) {
        inspectorUi.scrolledFocusKey = focusKey;
        const mcpSection = bodyEl.querySelector('[data-section="inspector-mcps"]');
        if (mcpSection && typeof mcpSection.scrollIntoView === 'function') {
          requestAnimationFrame(() => mcpSection.scrollIntoView({ block: 'nearest' }));
        }
      }
    }
  } else if (drawer.type === 'presets') {
    const presets = state.presets || [];
    titleEl.textContent = t('drawer.presetsTitle', {}, locale);
    subtitle = t('drawer.presetsSubtitle', {}, locale);
    bodyEl.innerHTML = renderPresetsBody(presets, drawer, locale);
    footerEl.innerHTML =
      presets.length === 0
        ? `<span class="field-hint">${esc(t('drawer.presetsFooterEmpty', {}, locale))}</span><button class="btn btn-outline btn-sm" data-action="close-drawer" type="button">${esc(t('common.close', {}, locale))}</button>`
        : `<span class="field-hint">${esc(t('drawer.presetsFooterCount', { count: presets.length }, locale))}</span><button class="btn btn-primary btn-sm" data-action="new-preset" type="button">${ICONS.plus}<span>${esc(t('drawer.newPreset', {}, locale))}</span></button>`;
  } else if (drawer.type === 'create' || drawer.type === 'edit' || drawer.type === 'preset-form') {
    const isPreset = drawer.type === 'preset-form';
    const isEdit = drawer.type === 'edit';
    const submitting = Boolean(drawer.submitting);
    const submitLabel = submitting
      ? t('drawer.submitting', {}, locale)
      : isPreset
        ? t('drawer.savePreset', {}, locale)
        : isEdit
          ? t('drawer.saveAndApply', {}, locale)
          : t('drawer.createAndStart', {}, locale);

    titleEl.textContent = isPreset
      ? drawer.form?.preset_id
        ? t('drawer.editPresetTitle', {}, locale)
        : t('drawer.newPresetTitle', {}, locale)
      : isEdit
        ? t('drawer.editAgentTitle', {}, locale)
        : drawer.lockCwd && drawer.projectName
          ? t('drawer.newAgentInProjectTitle', { name: drawer.projectName }, locale)
          : t('drawer.newAgentTitle', {}, locale);
    subtitle =
      drawer.lockCwd && drawer.form?.cwd
        ? t('drawer.boundProjectCwd', { cwd: drawer.form.cwd }, locale)
        : '';
    bodyEl.innerHTML = renderEntityFormBody(state, getMcpImportUi(backdropEl, drawer));
    footerEl.innerHTML = `
      <button class="btn btn-outline btn-sm" data-action="close-drawer" type="button" ${submitting ? 'disabled' : ''}>${esc(t('common.cancel', {}, locale))}</button>
      <button class="btn btn-primary btn-sm" data-action="submit-form" type="button" ${submitting ? 'disabled' : ''}>${esc(submitLabel)}</button>
    `;
  }

  if (subtitleEl) {
    subtitleEl.textContent = subtitle;
    subtitleEl.hidden = !subtitle;
  }

  backdropEl.classList.add('open');
  if (bodyEl) bodyEl.scrollTop = prevScrollTop;
  restoreFocusSnapshot(backdropEl, focusSnapshot);
}
