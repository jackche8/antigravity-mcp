/**
 * Pure UI component: Anchored composer popovers (Template A minimal style).
 * Covers:
 *   1. Quick Model Switcher Popover (persistent #modelSearchInput for IME safety,
 *      pinned recent models, single-row family groups with inline 1-click effort chips,
 *      running/closed locked notice, non-optimistic switching state, loading/error retry).
 *   2. 6-Command Slash Autocomplete Popover (keyboard Up/Down/Tab/Enter/Esc,
 *      strict first-token /^\/[a-zA-Z]*$/ matching so /home/... paths are never intercepted,
 *      mutating commands disabled in running/closed states while read-only commands stay usable).
 *   3. Non-destructive Dismissible Inline /help Reference Card.
 * Zero network, zero EventSource, zero localStorage, zero biz imports.
 */

import { DEFAULT_LOCALE, t } from './i18n.js';
import { ICONS } from './icons.js';
import { esc } from './markdown.js';

export const SLASH_FIRST_TOKEN_RE = /^\/[a-zA-Z]*$/;

export const SLASH_COMMANDS = Object.freeze([
  Object.freeze({ name: '/new', argKey: 'slash.newArg', descKey: 'slash.newDesc', mutating: true }),
  Object.freeze({
    name: '/compact',
    argKey: 'slash.compactArg',
    descKey: 'slash.compactDesc',
    mutating: true,
  }),
  Object.freeze({
    name: '/model',
    argKey: 'slash.modelArg',
    descKey: 'slash.modelDesc',
    mutating: true,
  }),
  Object.freeze({ name: '/history', argKey: '', descKey: 'slash.historyDesc', mutating: false }),
  Object.freeze({ name: '/usage', argKey: '', descKey: 'slash.usageDesc', mutating: false }),
  Object.freeze({ name: '/help', argKey: '', descKey: 'slash.helpDesc', mutating: false }),
]);

const STANDARD_EFFORT_ORDER = Object.freeze({
  low: 1,
  med: 2,
  medium: 2,
  high: 3,
  xhigh: 4,
});

const EFFORT_SHORT_LABELS = Object.freeze({
  low: 'Low',
  medium: 'Med',
  med: 'Med',
  high: 'High',
  xhigh: 'XHigh',
});

/**
 * True only while typing the first slash token without whitespace or newlines.
 * Guarantees uploaded/pasted absolute paths such as /home/user/file.png never open slash menu.
 */
export function isSlashAutocompleteActive(draft) {
  const text = String(draft || '');
  if (!text || text.includes('\n')) return false;
  if (!text.startsWith('/')) return false;
  if (/\s/.test(text)) return false;
  return SLASH_FIRST_TOKEN_RE.test(text);
}

/**
 * True when a submitted single-line composer input is a slash command invocation
 * (first whitespace-delimited token matches /^\/[a-zA-Z]+$/).
 */
export function isSlashCommandSubmission(draft) {
  const trimmed = String(draft || '').trim();
  if (!trimmed || trimmed.includes('\n') || !trimmed.startsWith('/')) return false;
  const firstToken = trimmed.split(/\s+/)[0] || '';
  return firstToken.length > 1 && SLASH_FIRST_TOKEN_RE.test(firstToken);
}

export function filterSlashCommands(draft) {
  const raw = String(draft || '').trimStart();
  if (!raw.startsWith('/')) return SLASH_COMMANDS;
  const firstToken = (raw.split(/\s+/)[0] || '').toLowerCase();
  if (!SLASH_FIRST_TOKEN_RE.test(firstToken)) return [];
  return SLASH_COMMANDS.filter((cmd) => cmd.name.startsWith(firstToken));
}

export function resolveAvailableModels(agent, state) {
  const raw = Array.isArray(state?.modelsCatalog?.data?.models)
    ? state.modelsCatalog.data.models
    : Array.isArray(state?.meta?.models)
      ? state.meta.models
      : [];
  const currentId = String(agent?.model || '').trim();
  const hasCurrent = currentId && raw.some((m) => m.id === currentId);
  if (currentId && !hasCurrent) {
    return [{ id: currentId, label: currentId }, ...raw];
  }
  return raw;
}

function parseModelFamilyAndEffort(model, locale = DEFAULT_LOCALE) {
  const id = String(model?.id || '').trim();
  const label = String(model?.label || id).trim();
  const parenMatch = label.match(/^(.+?)\s*\(([^)]+)\)\s*$/);
  if (parenMatch) {
    const family = parenMatch[1].trim();
    const rawEffort = parenMatch[2].trim();
    const lowerEffort = rawEffort.toLowerCase();
    return {
      family,
      effortRaw: rawEffort,
      effortShort: EFFORT_SHORT_LABELS[lowerEffort] || rawEffort,
      sortOrder: STANDARD_EFFORT_ORDER[lowerEffort] || 100,
    };
  }

  const suffixMatch = id.match(/^(.+?)-(xhigh|high|medium|low)$/i);
  if (suffixMatch) {
    const lowerEffort = suffixMatch[2].toLowerCase();
    const family = suffixMatch[1]
      .split('-')
      .map((part) => (part ? part[0].toUpperCase() + part.slice(1) : part))
      .join(' ');
    return {
      family,
      effortRaw: suffixMatch[2],
      effortShort: EFFORT_SHORT_LABELS[lowerEffort] || suffixMatch[2],
      sortOrder: STANDARD_EFFORT_ORDER[lowerEffort] || 100,
    };
  }

  return {
    family: label || id,
    effortRaw: id,
    effortShort: t('common.default', {}, locale),
    sortOrder: 100,
  };
}

export function groupModelsByFamily(models, defaultModel = '', locale = DEFAULT_LOCALE) {
  const groups = [];
  const byFamily = new Map();

  for (let idx = 0; idx < (models || []).length; idx += 1) {
    const item = models[idx];
    if (!item || !item.id) continue;
    const parsed = parseModelFamilyAndEffort(item, locale);
    const isDefault = Boolean(item.is_default) || Boolean(defaultModel && item.id === defaultModel);
    let grp = byFamily.get(parsed.family);
    if (!grp) {
      grp = {
        family: parsed.family,
        hasDefault: false,
        variants: [],
      };
      byFamily.set(parsed.family, grp);
      groups.push(grp);
    }
    if (isDefault) grp.hasDefault = true;
    grp.variants.push({
      id: item.id,
      label: item.label || item.id,
      effortRaw: parsed.effortRaw,
      effortShort: parsed.effortShort,
      sortOrder: parsed.sortOrder,
      origIndex: idx,
      is_default: isDefault,
    });
  }

  for (const grp of groups) {
    const allStandard = grp.variants.every((v) => v.sortOrder < 100);
    if (allStandard && grp.variants.length > 1) {
      grp.variants.sort((a, b) => a.sortOrder - b.sortOrder || a.origIndex - b.origIndex);
    }
  }

  return groups;
}

function matchesModelQuery(entry, queryLower) {
  if (!queryLower) return true;
  return (
    String(entry.id || '').toLowerCase().includes(queryLower) ||
    String(entry.label || '').toLowerCase().includes(queryLower) ||
    String(entry.effortRaw || '').toLowerCase().includes(queryLower) ||
    String(entry.effortShort || '').toLowerCase().includes(queryLower)
  );
}

function renderModelNoticeHtml(agent, switchingModel, locale = DEFAULT_LOCALE) {
  if (agent?.status === 'running') {
    return `
      <div class="popover-notice-bar" role="status">
        <span class="pulse-dot" aria-hidden="true"></span>
        <span>${esc(t('popover.modelLockedRunning', {}, locale))}</span>
      </div>
    `;
  }
  if (agent?.status === 'closed') {
    return `
      <div class="popover-notice-bar is-closed" role="status">
        ${ICONS.power}
        <span>${esc(t('popover.modelLockedClosed', {}, locale))}</span>
      </div>
    `;
  }
  if (switchingModel) {
    return `
      <div class="popover-notice-bar" role="status">
        <span class="pulse-dot" aria-hidden="true"></span>
        <span>${esc(t('popover.modelSwitching', {}, locale))}</span>
      </div>
    `;
  }
  return '';
}

function renderModelPopoverBodyHtml(agent, state, locale = state?.locale ?? DEFAULT_LOCALE) {
  const modelsCatalog = state?.modelsCatalog || {};
  const catalogData = modelsCatalog.data || null;
  const models = resolveAvailableModels(agent, state);
  const defaultModel = catalogData?.default_model || state?.meta?.default_model || '';
  const catalogError = modelsCatalog.error?.message || catalogData?.models_error || '';
  const catalogErrorCode = modelsCatalog.error?.code || '';
  const loading = Boolean(modelsCatalog.loading) && models.length === 0;
  const switchingModel = Boolean(state?.composer?.switchingModel);
  const isLocked =
    !agent || agent.status === 'running' || agent.status === 'closed' || switchingModel;
  const activeModel = String(agent?.model || '');
  const query = String(state?.popover?.modelQuery || '');
  const queryLower = query.trim().toLowerCase();

  if (loading) {
    return `
      <div class="stack-col-sm" aria-busy="true">
        <div class="skel skel-model-row"></div>
        <div class="skel skel-model-row"></div>
        <div class="skel skel-model-row"></div>
        <div class="skel skel-model-row"></div>
      </div>
    `;
  }

  const errorBannerHtml = catalogError
    ? `
      <div class="inline-error-box inline-error-compact" role="alert">
        <div class="inline-error-text">
          <span class="error-icon-wrap">${ICONS.alert}</span>
          <div>
            ${catalogErrorCode ? `<span class="mono error-code-label">${esc(catalogErrorCode)}</span> ` : ''}
            <span>${esc(catalogError)}</span>
          </div>
        </div>
        <button class="btn btn-outline btn-xs" data-action="refresh-models-popover" type="button">
          ${ICONS.refresh}<span>${esc(t('common.retry', {}, locale))}</span>
        </button>
      </div>
    `
    : '';

  const modelById = new Map(models.map((m) => [m.id, m]));
  const rawRecents = Array.isArray(state?.recentModels) ? state.recentModels : [];
  const recentItems = rawRecents
    .map((id) => {
      const m = modelById.get(id);
      if (!m) return null;
      const parsed = parseModelFamilyAndEffort(m, locale);
      return {
        id: m.id,
        label: m.label || m.id,
        effortRaw: parsed.effortRaw,
        effortShort: parsed.effortShort,
      };
    })
    .filter((item) => item && matchesModelQuery(item, queryLower));

  const recentHtml =
    recentItems.length > 0
      ? `
      <div class="popover-section">
        <div class="popover-section-label">
          <span>${esc(t('popover.recentTitle', {}, locale))}</span>
          <span class="mono">${recentItems.length}</span>
        </div>
        <div class="recent-model-row">
          ${recentItems
            .map((m) => {
              const isActive = m.id === activeModel;
              return `
                <button
                  class="recent-model-pill mono ${isActive ? 'is-active' : ''}"
                  type="button"
                  data-pick-model="${esc(m.id)}"
                  title="${esc(m.label)}"
                  ${isLocked ? 'disabled' : ''}
                >
                  ${isActive ? ICONS.check : ''}
                  <span class="truncate">${esc(m.id)}</span>
                </button>
              `;
            })
            .join('')}
        </div>
      </div>
    `
      : '';

  const allGroups = groupModelsByFamily(models, defaultModel, locale);
  const filteredGroups = allGroups
    .map((grp) => {
      const familyMatch = queryLower && grp.family.toLowerCase().includes(queryLower);
      const variants = grp.variants.filter(
        (v) => !queryLower || familyMatch || matchesModelQuery(v, queryLower),
      );
      return { ...grp, variants };
    })
    .filter((grp) => grp.variants.length > 0);

  const totalMatches = filteredGroups.reduce((sum, g) => sum + g.variants.length, 0);

  const familiesHtml =
    filteredGroups.length === 0
      ? `
      <div class="empty-inline-box">
        <span>${esc(models.length === 0 ? t('popover.emptyNoModels', {}, locale) : t('popover.emptyNoMatch', { query }, locale))}</span>
        ${
          query
            ? `<button class="btn btn-outline btn-xs" data-action="clear-model-search" type="button">${esc(t('popover.clearSearch', {}, locale))}</button>`
            : `<button class="btn btn-outline btn-xs" data-action="refresh-models-popover" type="button">${esc(t('popover.refreshCatalog', {}, locale))}</button>`
        }
      </div>
    `
      : `
      <div class="popover-section">
        <div class="popover-section-label">
          <span>${esc(t('popover.familiesTitle', {}, locale))}</span>
          <span class="mono">${esc(t('popover.familiesCount', { count: totalMatches }, locale))}</span>
        </div>
        <div class="model-family-list">
          ${filteredGroups
            .map((grp) => {
              const isActiveFamily = grp.variants.some((v) => v.id === activeModel);
              return `
                <div class="model-family-row ${isActiveFamily ? 'is-active-family' : ''}">
                  <div class="model-family-meta">
                    <span class="model-family-name truncate" title="${esc(grp.family)}">${esc(grp.family)}</span>
                    ${grp.hasDefault ? `<span class="mini-tag is-default">${esc(t('common.default', {}, locale))}</span>` : ''}
                  </div>
                  <div class="effort-chip-group">
                    ${grp.variants
                      .map((v) => {
                        const isActive = v.id === activeModel;
                        return `
                          <button
                            class="effort-chip ${isActive ? 'is-active' : ''}"
                            type="button"
                            data-pick-model="${esc(v.id)}"
                            title="${esc(v.id)} · ${esc(v.label)}"
                            ${isLocked ? 'disabled' : ''}
                          >
                            ${isActive ? ICONS.check : ''}
                            <span>${esc(v.effortShort)}</span>
                          </button>
                        `;
                      })
                      .join('')}
                  </div>
                </div>
              `;
            })
            .join('')}
        </div>
      </div>
    `;

  return `${errorBannerHtml}${recentHtml}${familiesHtml}`;
}

function renderSlashPopoverHtml(agent, state, locale = state?.locale ?? DEFAULT_LOCALE) {
  const draft = String(state?.composer?.draft || '');
  const list = filterSlashCommands(draft);
  const rawIdx = Number(state?.popover?.slashSelectedIdx) || 0;
  const selectedIdx = list.length > 0 ? Math.max(0, Math.min(rawIdx, list.length - 1)) : 0;
  const isLocked = !agent || agent.status === 'running' || agent.status === 'closed';
  const lockText =
    agent?.status === 'running'
      ? t('popover.slashLockedRunning', {}, locale)
      : t('popover.slashLockedClosed', {}, locale);
  const typedToken = draft.trim().split(/\s+/)[0] || '/';

  const rowsHtml =
    list.length === 0
      ? `
      <div class="slash-empty-wrap">
        <div class="empty-inline-box">
          <span>${esc(t('popover.slashNoMatch', { token: typedToken }, locale))}</span>
          <button class="btn btn-outline btn-xs" data-run-slash="/help" type="button">${esc(t('popover.viewHelp', {}, locale))}</button>
        </div>
      </div>
    `
      : `
      <div class="slash-list" role="listbox" aria-label="${esc(t('popover.slashListAria', {}, locale))}">
        ${list
          .map((cmd, idx) => {
            const selected = idx === selectedIdx;
            const disabled = isLocked && cmd.mutating;
            const argLabel = cmd.argKey ? t(cmd.argKey, {}, locale) : '';
            const descLabel = t(cmd.descKey, {}, locale);
            return `
              <button
                class="slash-item ${selected ? 'is-selected' : ''}"
                type="button"
                role="option"
                aria-selected="${selected ? 'true' : 'false'}"
                data-run-slash="${esc(cmd.name)}"
                ${disabled ? 'disabled' : ''}
              >
                <span class="slash-item-left truncate">
                  <span class="slash-cmd-name mono">${esc(cmd.name)}</span>
                  ${argLabel ? `<span class="slash-cmd-arg mono">${esc(argLabel)}</span>` : ''}
                  <span class="slash-cmd-desc truncate">${esc(descLabel)}</span>
                </span>
                <span class="slash-item-right">
                  ${disabled ? `<span class="mini-tag">${esc(lockText)}</span>` : selected ? '<span class="kbd">Enter</span>' : ''}
                </span>
              </button>
            `;
          })
          .join('')}
      </div>
    `;

  return `
    <div class="composer-popover slash-popover" data-el="slash-popover" role="region" aria-label="${esc(t('popover.slashRegionAria', {}, locale))}">
      ${rowsHtml}
      <div class="popover-footer">
        <span><span class="kbd">↑</span> <span class="kbd">↓</span> ${esc(t('popover.kbdSelect', {}, locale))} · <span class="kbd">Tab</span> ${esc(t('popover.kbdComplete', {}, locale))} · <span class="kbd">Enter</span> ${esc(t('popover.kbdRun', {}, locale))} · <span class="kbd">Esc</span> ${esc(t('popover.kbdClose', {}, locale))}</span>
        <span class="mono">${list.length} / ${SLASH_COMMANDS.length}</span>
      </div>
    </div>
  `;
}

function renderHelpPopoverHtml(locale = DEFAULT_LOCALE) {
  return `
    <div class="composer-popover help-popover" data-el="help-popover" role="dialog" aria-label="${esc(t('popover.helpAria', {}, locale))}">
      <div class="help-head">
        <span class="help-head-title">
          ${ICONS.book}
          <span>${esc(t('popover.helpTitle', {}, locale))}</span>
          <span class="mini-tag">${esc(t('popover.helpCountTag', { count: SLASH_COMMANDS.length }, locale))}</span>
        </span>
        <button class="icon-btn" data-action="close-popover" type="button" aria-label="${esc(t('popover.closeHelpAria', {}, locale))}">
          ${ICONS.close}
        </button>
      </div>
      <div class="help-rows">
        ${SLASH_COMMANDS.map((cmd) => {
          const argLabel = cmd.argKey ? t(cmd.argKey, {}, locale) : '';
          const descLabel = t(cmd.descKey, {}, locale);
          return `
            <div class="help-row">
              <div class="help-row-main">
                <span class="help-cmd-col mono">
                  <strong class="slash-cmd-name">${esc(cmd.name)}</strong>
                  ${argLabel ? `<span class="slash-cmd-arg">${esc(argLabel)}</span>` : ''}
                </span>
                <span class="slash-cmd-desc">${esc(descLabel)}</span>
              </div>
              <button
                class="btn btn-outline btn-xs"
                data-insert-slash="${esc(cmd.name)}"
                type="button"
              >${esc(t('popover.insertSlash', {}, locale))}</button>
            </div>
          `;
        }).join('')}
      </div>
      <div class="popover-footer">
        <span>${esc(t('popover.helpFooterBefore', {}, locale))}<span class="kbd">Esc</span>${esc(t('popover.helpFooterAfter', {}, locale))}</span>
        <span class="mono">/help</span>
      </div>
    </div>
  `;
}

function mountModelPopoverShell(anchorEl, locale = DEFAULT_LOCALE) {
  anchorEl.dataset.mountedPopover = 'model';
  anchorEl.innerHTML = `
    <div class="composer-popover model-popover" data-el="model-popover" role="dialog" aria-label="${esc(t('popover.modelAria', {}, locale))}">
      <div class="popover-search-head">
        <div class="search-box">
          ${ICONS.search}
          <input
            id="modelSearchInput"
            class="input-control input-sm"
            data-el="model-search-input"
            type="search"
            placeholder="${esc(t('popover.modelSearchPlaceholder', {}, locale))}"
            aria-label="${esc(t('popover.modelSearchAria', {}, locale))}"
          />
        </div>
        <button
          class="icon-btn"
          data-action="refresh-models-popover"
          data-el="model-popover-refresh"
          type="button"
          title="${esc(t('popover.refreshCatalogTitle', {}, locale))}"
          aria-label="${esc(t('popover.refreshCatalogAria', {}, locale))}"
        >${ICONS.refresh}</button>
        <button
          class="icon-btn"
          data-action="close-popover"
          data-el="model-popover-close"
          type="button"
          aria-label="${esc(t('popover.closeModelAria', {}, locale))}"
        >
          ${ICONS.close}
        </button>
      </div>
      <div data-region="model-popover-notice"></div>
      <div class="popover-scroll" data-region="model-popover-body"></div>
      <div class="popover-footer" data-region="model-popover-footer"></div>
    </div>
  `;
}

function patchModelPopoverShellLabels(anchorEl, locale = DEFAULT_LOCALE) {
  const dialog = anchorEl.querySelector('[data-el="model-popover"]');
  if (dialog) {
    const aria = t('popover.modelAria', {}, locale);
    if (dialog.getAttribute('aria-label') !== aria) dialog.setAttribute('aria-label', aria);
  }
  const searchInput = anchorEl.querySelector('[data-el="model-search-input"]');
  if (searchInput) {
    const placeholder = t('popover.modelSearchPlaceholder', {}, locale);
    const aria = t('popover.modelSearchAria', {}, locale);
    if (searchInput.placeholder !== placeholder) searchInput.placeholder = placeholder;
    if (searchInput.getAttribute('aria-label') !== aria) searchInput.setAttribute('aria-label', aria);
  }
  const refreshBtn = anchorEl.querySelector('[data-el="model-popover-refresh"]');
  if (refreshBtn) {
    const title = t('popover.refreshCatalogTitle', {}, locale);
    const aria = t('popover.refreshCatalogAria', {}, locale);
    if (refreshBtn.title !== title) refreshBtn.title = title;
    if (refreshBtn.getAttribute('aria-label') !== aria) refreshBtn.setAttribute('aria-label', aria);
  }
  const closeBtn = anchorEl.querySelector('[data-el="model-popover-close"]');
  if (closeBtn) {
    const aria = t('popover.closeModelAria', {}, locale);
    if (closeBtn.getAttribute('aria-label') !== aria) closeBtn.setAttribute('aria-label', aria);
  }
}

/**
 * Render or incrementally update the anchored composer popover.
 * Keeps #modelSearchInput persistently mounted to preserve focus and IME composition.
 */
export function renderComposerPopover(anchorEl, state) {
  if (!anchorEl) return;
  const popoverType = state?.popover?.type || null;
  const locale = state?.locale ?? DEFAULT_LOCALE;

  if (!popoverType) {
    if (anchorEl.dataset.mountedPopover) {
      anchorEl.innerHTML = '';
      delete anchorEl.dataset.mountedPopover;
      delete anchorEl.dataset.lastHtml;
    }
    return;
  }

  const agent = state?.selectedAgent || null;

  if (popoverType === 'model') {
    const newlyMounted = anchorEl.dataset.mountedPopover !== 'model';
    if (newlyMounted) {
      delete anchorEl.dataset.lastHtml;
      mountModelPopoverShell(anchorEl, locale);
    } else {
      patchModelPopoverShellLabels(anchorEl, locale);
    }

    const searchInput = anchorEl.querySelector('[data-el="model-search-input"]');
    if (searchInput) {
      const nextQuery = String(state?.popover?.modelQuery || '');
      const syncSeq = String(state?.popover?.modelQuerySyncSeq ?? '');
      const forceSync = Boolean(syncSeq && searchInput.dataset.lastSyncSeq !== syncSeq);
      if (forceSync) {
        searchInput.dataset.lastSyncSeq = syncSeq;
        searchInput.value = nextQuery;
      } else if (document.activeElement !== searchInput && searchInput.value !== nextQuery) {
        searchInput.value = nextQuery;
      }
      if (newlyMounted) {
        searchInput.focus();
      }
    }

    const refreshBtn = anchorEl.querySelector('[data-el="model-popover-refresh"]');
    if (refreshBtn) {
      refreshBtn.disabled = Boolean(state?.modelsCatalog?.loading);
    }

    const noticeEl = anchorEl.querySelector('[data-region="model-popover-notice"]');
    if (noticeEl) {
      const noticeHtml = renderModelNoticeHtml(
        agent,
        Boolean(state?.composer?.switchingModel),
        locale,
      );
      if (noticeEl.dataset.lastHtml !== noticeHtml) {
        noticeEl.innerHTML = noticeHtml;
        noticeEl.dataset.lastHtml = noticeHtml;
      }
    }

    const bodyEl = anchorEl.querySelector('[data-region="model-popover-body"]');
    if (bodyEl) {
      const bodyHtml = renderModelPopoverBodyHtml(agent, state, locale);
      if (bodyEl.dataset.lastHtml !== bodyHtml) {
        bodyEl.innerHTML = bodyHtml;
        bodyEl.dataset.lastHtml = bodyHtml;
      }
    }

    const footerEl = anchorEl.querySelector('[data-region="model-popover-footer"]');
    if (footerEl) {
      const footerHtml = `
        <span class="truncate">${esc(t('popover.modelFooterHint', {}, locale))}</span>
        <span class="mono truncate" title="${esc(agent?.model || '')}">${esc(agent?.model || '—')}</span>
      `;
      if (footerEl.dataset.lastHtml !== footerHtml) {
        footerEl.innerHTML = footerHtml;
        footerEl.dataset.lastHtml = footerHtml;
      }
    }
    return;
  }

  if (popoverType === 'slash') {
    const typeChanged = anchorEl.dataset.mountedPopover !== 'slash';
    anchorEl.dataset.mountedPopover = 'slash';
    const nextHtml = renderSlashPopoverHtml(agent, state, locale);
    if (typeChanged || anchorEl.dataset.lastHtml !== nextHtml) {
      anchorEl.innerHTML = nextHtml;
      anchorEl.dataset.lastHtml = nextHtml;
    }
    return;
  }

  if (popoverType === 'help') {
    const typeChanged = anchorEl.dataset.mountedPopover !== 'help';
    anchorEl.dataset.mountedPopover = 'help';
    const nextHtml = renderHelpPopoverHtml(locale);
    if (typeChanged || anchorEl.dataset.lastHtml !== nextHtml) {
      anchorEl.innerHTML = nextHtml;
      anchorEl.dataset.lastHtml = nextHtml;
    }
  }
}
