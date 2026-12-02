/**
 * Pure UI sub-drawer: Local Directory Browser for adding persistent Projects.
 * Consumes FsListResponse ({ current_path, parent_path, entries: [{ name, path, has_git, has_mcp_config }] }).
 * Zero network calls, zero localStorage access.
 */

import { DEFAULT_LOCALE, t } from './i18n.js';
import { ICONS, shortProjectName } from './icons.js';
import { esc } from './markdown.js';

function getFsModel(state) {
  const fs = state.fsBrowser || {};
  const currentPath = String(fs.current_path || '');
  return {
    loading: Boolean(fs.loading),
    error: fs.error || null,
    currentPath,
    parentPath: fs.parent_path || null,
    entries: Array.isArray(fs.entries) ? fs.entries : [],
    pathInput: fs.pathInput !== undefined ? String(fs.pathInput) : currentPath,
    projectName: fs.projectName !== undefined ? String(fs.projectName) : '',
    submitting: Boolean(fs.submitting),
    submitError: fs.submitError || state.drawer?.error || null,
  };
}

export function renderFsDrawerBody(state) {
  const locale = state.locale ?? DEFAULT_LOCALE;
  const fs = getFsModel(state);
  const suggestedName = fs.currentPath ? shortProjectName(fs.currentPath, locale) : '';

  const navHtml = `
    <div class="fs-nav-bar">
      <button
        class="btn btn-outline btn-sm"
        type="button"
        data-action="fs-parent"
        data-parent-path="${esc(fs.parentPath || '')}"
        title="${esc(t('fs.parentTitle', {}, locale))}"
        aria-label="${esc(t('fs.parentAria', {}, locale))}"
        ${!fs.parentPath || fs.loading ? 'disabled' : ''}
      >
        ${ICONS.arrowUp}<span>..</span>
      </button>
      <input
        class="input-control input-sm mono fs-path-input"
        data-el="fs-path-input"
        data-field-key="fs-path-input"
        type="text"
        value="${esc(fs.pathInput)}"
        placeholder="${esc(t('fs.pathPlaceholder', {}, locale))}"
        aria-label="${esc(t('fs.pathAria', {}, locale))}"
      />
      <button
        class="btn btn-outline btn-sm"
        type="button"
        data-action="fs-go"
        ${fs.loading ? 'disabled' : ''}
      >${esc(t('fs.go', {}, locale))}</button>
    </div>
  `;

  const errorHtml = fs.error
    ? `
      <div class="inline-error-box inline-error-compact" role="alert">
        <div class="inline-error-text">
          <span class="error-icon-wrap">${ICONS.alert}</span>
          <div>
            ${fs.error.code ? `<span class="mono error-code-label">${esc(fs.error.code)}</span> ` : ''}
            <span>${esc(fs.error.message || t('fs.readDirFailed', {}, locale))}</span>
          </div>
        </div>
        <button class="btn btn-outline btn-xs" type="button" data-action="fs-refresh">
          ${ICONS.refresh}<span>${esc(t('common.retry', {}, locale))}</span>
        </button>
      </div>
    `
    : '';

  let listHtml = '';
  if (fs.loading) {
    listHtml = `
      <div class="stack-col-sm">
        <div class="skel skel-catalog-row"></div>
        <div class="skel skel-catalog-row"></div>
        <div class="skel skel-catalog-row"></div>
      </div>
    `;
  } else if (fs.entries.length === 0) {
    listHtml = `
      <div class="empty-inline-box">
        <span>${esc(t('fs.emptySubdirs', {}, locale))}</span>
      </div>
    `;
  } else {
    listHtml = `
      <div class="list-box fs-entry-list" role="list" aria-label="${esc(t('fs.subdirsAria', {}, locale))}">
        ${fs.entries
          .map(
            (entry) => `
          <button
            class="list-row fs-entry-row"
            type="button"
            role="listitem"
            data-fs-enter="${esc(entry.path)}"
            title="${esc(t('fs.enterDirTitle', { path: entry.path }, locale))}"
          >
            <span class="fs-entry-left truncate">
              <span class="tree-folder-ico">${ICONS.folder}</span>
              <span class="truncate">${esc(entry.name)}</span>
            </span>
            <span class="fs-entry-tags">
              ${entry.has_git ? '<span class="source-tag">.git</span>' : ''}
              ${entry.has_mcp_config ? '<span class="source-tag catalog-project_agy">MCP</span>' : ''}
              <span class="fs-entry-chevron">${ICONS.chevronRight}</span>
            </span>
          </button>
        `,
          )
          .join('')}
      </div>
    `;
  }

  const submitErrHtml = fs.submitError
    ? `
      <div class="inline-error-box inline-error-compact" role="alert">
        <div class="inline-error-text">
          <span class="error-icon-wrap">${ICONS.alert}</span>
          <div>
            ${fs.submitError.code ? `<span class="mono error-code-label">${esc(fs.submitError.code)}</span> ` : ''}
            <span>${esc(fs.submitError.message || t('fs.addProjectFailed', {}, locale))}</span>
          </div>
        </div>
      </div>
    `
    : '';

  return `
    ${navHtml}
    ${errorHtml}
    ${listHtml}
    <div class="field-group">
      <label class="field-label" for="fsCurrentCwd">${esc(t('fs.currentCwdLabel', {}, locale))}</label>
      <input
        class="input-control input-sm mono input-readonly"
        id="fsCurrentCwd"
        type="text"
        value="${esc(fs.currentPath)}"
        readonly
        disabled
      />
    </div>
    <div class="field-group">
      <label class="field-label" for="fsProjectName">
        <span>${esc(t('fs.projectNameLabel', {}, locale))}</span>
        <span class="field-hint">${esc(t('fs.projectNameHint', {}, locale))}</span>
      </label>
      <input
        class="input-control input-sm"
        id="fsProjectName"
        data-el="fs-project-name"
        data-field-key="fs-project-name"
        type="text"
        value="${esc(fs.projectName)}"
        placeholder="${esc(suggestedName || t('fs.projectNameAutoPlaceholder', {}, locale))}"
      />
    </div>
    ${submitErrHtml}
  `;
}

export function renderFsDrawerFooter(state) {
  const locale = state.locale ?? DEFAULT_LOCALE;
  const fs = getFsModel(state);
  const canConfirm = Boolean(fs.currentPath) && !fs.loading && !fs.submitting;
  return `
    <button class="btn btn-outline btn-sm" data-action="close-drawer" type="button" ${fs.submitting ? 'disabled' : ''}>${esc(t('common.cancel', {}, locale))}</button>
    <button
      class="btn btn-primary btn-sm"
      data-action="fs-confirm-project"
      type="button"
      ${canConfirm ? '' : 'disabled'}
    >
      ${ICONS.plus}<span>${esc(fs.submitting ? t('fs.adding', {}, locale) : t('fs.confirmAddProject', {}, locale))}</span>
    </button>
  `;
}

export function handleFsDrawerClick(btn, state, callbacks) {
  const fs = getFsModel(state);
  if (btn.dataset.action === 'fs-parent') {
    const parent = btn.dataset.parentPath || fs.parentPath;
    if (parent) callbacks.onBrowseFs?.(parent);
    return true;
  }
  if (btn.dataset.action === 'fs-go') {
    const target = fs.pathInput.trim();
    if (target) callbacks.onBrowseFs?.(target);
    return true;
  }
  if (btn.dataset.action === 'fs-refresh') {
    callbacks.onBrowseFs?.(fs.pathInput.trim() || fs.currentPath || undefined);
    return true;
  }
  if (btn.dataset.fsEnter) {
    callbacks.onBrowseFs?.(btn.dataset.fsEnter);
    return true;
  }
  if (btn.dataset.action === 'fs-confirm-project') {
    const cwd = fs.currentPath.trim();
    if (!cwd) return true;
    const name = fs.projectName.trim() || shortProjectName(cwd, state.locale ?? DEFAULT_LOCALE);
    callbacks.onConfirmAddProject?.({ cwd, name });
    return true;
  }
  return false;
}

export function handleFsDrawerInput(el, _state, callbacks) {
  if (el.dataset.el === 'fs-path-input') {
    callbacks.onFsPathInputChange?.(el.value);
    return true;
  }
  if (el.dataset.el === 'fs-project-name') {
    callbacks.onFsProjectNameChange?.(el.value);
    return true;
  }
  return false;
}

export function handleFsDrawerKeydown(event, state, callbacks) {
  if (event.target?.dataset?.el === 'fs-path-input' && event.key === 'Enter') {
    event.preventDefault();
    const target = String(event.target.value || '').trim();
    if (target) callbacks.onBrowseFs?.(target);
    return true;
  }
  return false;
}
