/**
 * Pure UI component: Lightweight conversation stream renderer & incremental DOM patcher.
 * Handles top 4-state load-older banner, collapsed-by-default historical traces with
 * on-demand loading skeletons and inline retry, chronological /compact checkpoint cards,
 * compacting progress banner, and incremental DOM patching without rebuilding history.
 * Zero network, zero EventSource, zero localStorage, zero biz imports.
 */

import { DEFAULT_LOCALE, t } from './i18n.js';
import {
  ICONS,
  TOOL_STATUS_META,
  formatByteSize,
  formatCompactTokens,
  formatDurationMs,
  formatShortTime,
  renderOriginBadge,
} from './icons.js';
import { esc, renderMarkdown } from './markdown.js';

/** Single source of truth for default thinking expansion on non-running historical turns. */
export const DEFAULT_THINKING_EXPANDED = false;

export function isTraceExpanded(state, key, defaultExpanded) {
  if (state?.expandedTraceIds instanceof Set && state.expandedTraceIds.has(key)) {
    return true;
  }
  if (state?.collapsedTraceIds instanceof Set && state.collapsedTraceIds.has(key)) {
    return false;
  }
  return Boolean(defaultExpanded);
}

function htmlToElement(html) {
  const tpl = document.createElement('template');
  tpl.innerHTML = html.trim();
  return tpl.content.firstElementChild;
}

function findDirectChildByAttr(parent, attr, value) {
  if (!parent || value == null) return null;
  const target = String(value);
  for (const child of parent.children) {
    if (child.getAttribute(attr) === target) return child;
  }
  return null;
}

function formatTurnDurationText(agent, turn, locale = DEFAULT_LOCALE) {
  if (turn.status === 'running') {
    return `${formatDurationMs(agent?.elapsed_ms || turn.duration_ms)} ${t('stream.runningSuffix', {}, locale)}`;
  }
  return formatDurationMs(turn.duration_ms);
}

function renderToolStatusTag(status, locale = DEFAULT_LOCALE) {
  const statusLabel = Object.prototype.hasOwnProperty.call(TOOL_STATUS_META, status)
    ? t(TOOL_STATUS_META[status].labelKey, {}, locale)
    : String(status || '');
  if (status === 'ok') {
    return `<span class="trace-status-tag is-ok">${ICONS.check}<span>${esc(statusLabel)}</span></span>`;
  }
  if (status === 'error') {
    return `<span class="trace-status-tag is-err">${ICONS.alert}<span>${esc(statusLabel)}</span></span>`;
  }
  if (status === 'running') {
    return `<span class="trace-status-tag is-run"><span>${esc(statusLabel)}</span></span>`;
  }
  if (status === 'cancelled') {
    return `<span class="trace-status-tag is-cancelled">${ICONS.slash}<span>${esc(statusLabel)}</span></span>`;
  }
  return `<span class="trace-status-tag"><span>${esc(statusLabel)}</span></span>`;
}

function renderTraceBodySkeleton(caption) {
  return `
    <div class="trace-body-skel" aria-busy="true">
      <div class="trace-skel-caption">
        <span class="pulse-dot" aria-hidden="true"></span>
        <span>${esc(caption)}</span>
      </div>
      <div class="skel skel-line-full"></div>
      <div class="skel skel-line-mid"></div>
    </div>
  `;
}

function renderTraceBodyError(turnId, error, locale = DEFAULT_LOCALE) {
  const code = error?.code ? `<span class="mono error-code-label">${esc(error.code)}</span>` : '';
  const msg = esc(error?.message || t('stream.traceFetchFailed', {}, locale));
  return `
    <div class="trace-body-error" role="alert">
      <span class="inline-error-text">
        ${ICONS.alert}
        ${code}
        <span>${msg}</span>
      </span>
      <button
        class="btn btn-outline btn-xs"
        data-retry-trace="${esc(turnId)}"
        type="button"
      >${ICONS.refresh}<span>${esc(t('common.retry', {}, locale))}</span></button>
    </div>
  `;
}

function renderThinkingItemHtml(turn, th, state, isTurnRunning) {
  const locale = state?.locale ?? DEFAULT_LOCALE;
  const traceKey = `th:${turn.turn_id}:${th.id}`;
  const defaultOpen = isTurnRunning ? Boolean(th.streaming) : DEFAULT_THINKING_EXPANDED;
  const expanded = isTraceExpanded(state, traceKey, defaultOpen);
  const sizeLabel = formatByteSize(th.size_bytes);
  const detailLoaded = th.detail_loaded !== false;
  const turnFetch = state?.traceFetchByTurn?.[turn.turn_id] || null;

  let bodyHtml = '';
  if (expanded) {
    if (!detailLoaded) {
      if (turnFetch?.error) {
        bodyHtml = renderTraceBodyError(turn.turn_id, turnFetch.error, locale);
      } else {
        const hint = sizeLabel
          ? t('stream.loadingThinkingSized', { size: sizeLabel }, locale)
          : t('stream.loadingThinking', {}, locale);
        bodyHtml = renderTraceBodySkeleton(hint);
      }
    } else {
      bodyHtml = `<div class="trace-body trace-thinking-prose">${renderMarkdown(th.content || '', locale)}</div>`;
    }
  }

  return `
    <div class="trace-item trace-thinking-item ${th.streaming ? 'running' : ''}" data-trace-key="${esc(traceKey)}">
      <button
        class="trace-toggle"
        data-toggle-thinking="${esc(turn.turn_id)}::${esc(th.id)}"
        type="button"
        aria-expanded="${expanded ? 'true' : 'false'}"
      >
        <span class="trace-toggle-left truncate">
          ${expanded ? ICONS.chevronDown : ICONS.chevronRight}
          ${th.streaming ? '<span class="pulse-dot" aria-hidden="true"></span>' : ICONS.thought}
          <span>${esc(th.streaming ? t('stream.thinkingLive', {}, locale) : t('stream.thinking', {}, locale))}</span>
          <span class="trace-summary-text truncate">· ${esc(th.summary || t('stream.reasoningFallback', {}, locale))}</span>
        </span>
        <span class="trace-meta-right mono">
          ${sizeLabel ? `<span class="trace-size-hint">${esc(sizeLabel)}</span>` : ''}
          <span class="trace-duration">${esc(formatDurationMs(th.duration_ms))}</span>
        </span>
      </button>
      ${bodyHtml}
    </div>
  `;
}

function renderToolCallItemHtml(turn, tc, state, isTurnRunning) {
  const locale = state?.locale ?? DEFAULT_LOCALE;
  const traceKey = `tc:${turn.turn_id}:${tc.id}`;
  // All historical tool calls (including error/cancelled) default collapsed; only live running tool expands.
  const defaultOpen = isTurnRunning && tc.status === 'running';
  const expanded = isTraceExpanded(state, traceKey, defaultOpen);
  const sizeLabel = formatByteSize(tc.size_bytes);
  const detailLoaded = tc.detail_loaded !== false;
  const turnFetch = state?.traceFetchByTurn?.[turn.turn_id] || null;
  const railCls = tc.status === 'running' ? 'running' : tc.status === 'error' ? 'error' : '';

  let bodyHtml = '';
  if (expanded) {
    if (!detailLoaded) {
      if (turnFetch?.error) {
        bodyHtml = renderTraceBodyError(turn.turn_id, turnFetch.error, locale);
      } else {
        const hint = sizeLabel
          ? t('stream.loadingToolSized', { size: sizeLabel }, locale)
          : t('stream.loadingTool', {}, locale);
        bodyHtml = renderTraceBodySkeleton(hint);
      }
    } else {
      bodyHtml = `
        <div class="trace-body">
          <div class="trace-section-label">${esc(t('stream.toolArgsLabel', {}, locale))}</div>
          <pre>${esc(tc.args || t('stream.noArgs', {}, locale))}</pre>
          <div class="trace-section-label">${esc(t('stream.toolOutputLabel', {}, locale))}</div>
          <pre>${esc(tc.output || (tc.status === 'running' ? t('stream.waitingOutput', {}, locale) : t('stream.noOutput', {}, locale)))}</pre>
        </div>
      `;
    }
  }

  return `
    <div class="trace-item ${railCls}" data-trace-key="${esc(traceKey)}">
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
          ${renderToolStatusTag(tc.status, locale)}
          ${tc.summary ? `<span class="trace-summary-text mono truncate">${esc(tc.summary)}</span>` : ''}
        </span>
        <span class="trace-meta-right mono">
          ${sizeLabel ? `<span class="trace-size-hint">${esc(sizeLabel)}</span>` : ''}
          <span class="trace-duration">${esc(formatDurationMs(tc.duration_ms))}</span>
        </span>
      </button>
      ${bodyHtml}
    </div>
  `;
}

export function renderLoadOlderBannerHtml(agent, state) {
  const locale = state?.locale ?? DEFAULT_LOCALE;
  const turns = Array.isArray(agent?.turns) ? agent.turns : [];
  const totalTurns = Math.max(turns.length, Number(agent?.total_turns) || 0);
  if (totalTurns === 0) return '';

  const pagination = state?.pagination || {};
  const hasMore = Boolean(agent?.has_more_turns);
  const remaining = Math.max(0, Number(agent?.remaining_turns) || 0);

  if (pagination.loading) {
    return `
      <div class="load-older-bar" data-el="load-older-bar" role="status">
        <button class="load-older-btn is-loading" type="button" disabled>
          <span class="pulse-dot" aria-hidden="true"></span>
          <span>${esc(t('stream.loadingOlder', {}, locale))}</span>
        </button>
      </div>
    `;
  }

  if (pagination.error) {
    const code = pagination.error.code
      ? `<span class="mono error-code-label">${esc(pagination.error.code)}</span>`
      : '';
    const msg = esc(pagination.error.message || t('stream.loadOlderFailed', {}, locale));
    return `
      <div class="load-older-bar" data-el="load-older-bar" role="alert">
        <div class="load-older-error">
          ${ICONS.alert}
          ${code}
          <span class="truncate">${msg}</span>
          <button class="btn btn-outline btn-xs" data-action="load-older" type="button">
            ${ICONS.refresh}<span>${esc(t('common.retry', {}, locale))}</span>
          </button>
        </div>
      </div>
    `;
  }

  if (hasMore && remaining > 0) {
    return `
      <div class="load-older-bar" data-el="load-older-bar">
        <button class="load-older-btn" data-action="load-older" type="button">
          ${ICONS.arrowUp}
          <span>${esc(t('stream.loadOlder', {}, locale))}</span>
          <span class="mono">${esc(t('stream.remainingTurns', { count: remaining }, locale))}</span>
        </button>
      </div>
    `;
  }

  return `
    <div class="load-older-bar" data-el="load-older-bar">
      <span class="load-older-exhausted mono">${esc(t('stream.allTurnsLoaded', { count: totalTurns }, locale))}</span>
    </div>
  `;
}

export function renderTurnHtml(agent, turn, state) {
  const locale = state?.locale ?? DEFAULT_LOCALE;
  const isTurnRunning = turn.status === 'running';
  const isTurnCancelled = turn.status === 'cancelled';

  const thinkingList = Array.isArray(turn.thinking) ? turn.thinking : [];
  const toolCalls = Array.isArray(turn.tool_calls) ? turn.tool_calls : [];

  const thinkingHtml = thinkingList
    .map((th) => renderThinkingItemHtml(turn, th, state, isTurnRunning))
    .join('');

  const toolsHtml = toolCalls
    .map((tc) => renderToolCallItemHtml(turn, tc, state, isTurnRunning))
    .join('');

  const durationText = formatTurnDurationText(agent, turn, locale);
  const waitCmd = turn.wait_command || `agy-agent wait ${agent.agent_id} --turn ${turn.turn_id}`;
  const hasProse = Boolean(turn.assistant_markdown);
  const showWaitingNote =
    isTurnRunning && !hasProse && thinkingList.length === 0 && toolCalls.length === 0;
  const displayModel = turn.model || agent.model || '';

  return `
    <article class="turn-block" data-turn-id="${esc(turn.turn_id)}">
      <div class="user-msg-wrap">
        <div class="user-msg-meta">
          ${renderOriginBadge(turn.source, locale)}
          <span class="mono">${esc(turn.turn_id)}</span>
          <span title="${esc(turn.created_at)}">${esc(formatShortTime(turn.created_at))}</span>
          <span class="mono" data-el="turn-duration">· ${esc(durationText)}</span>
          <button
            class="btn btn-ghost btn-xs"
            data-copy-text="${esc(waitCmd)}"
            data-copy-label="${esc(t('common.copyWaitCommand', {}, locale))}"
            type="button"
            title="${esc(t('stream.copyTurnWaitTitle', {}, locale))}"
          >
            ${ICONS.copy}<span class="mono">wait</span>
          </button>
        </div>
        <div class="user-bubble">${esc(turn.user_prompt)}</div>
      </div>

      <div class="assistant-msg">
        <div class="assistant-head">
          <span class="assistant-name">${esc(agent.name)}</span>
          <span class="mono">${esc(displayModel)}</span>
          <span class="mono">${esc(turn.turn_id)}</span>
        </div>

        ${thinkingHtml || toolsHtml ? `<div class="trace-stack" data-el="turn-traces">${thinkingHtml}${toolsHtml}</div>` : ''}

        ${
          hasProse
            ? `
          <div class="assistant-prose">
            ${renderMarkdown(turn.assistant_markdown, locale)}
            ${isTurnRunning ? `<span class="streaming-cursor" aria-label="${esc(t('stream.streamingAria', {}, locale))}"></span>` : ''}
          </div>
        `
            : ''
        }

        ${
          showWaitingNote
            ? `<div class="waiting-note"><span class="pulse-dot" aria-hidden="true"></span><span>${esc(t('stream.waitingOutputNote', {}, locale))}</span></div>`
            : ''
        }

        ${
          isTurnCancelled
            ? `<div class="interrupted-note">${ICONS.slash}<span>${esc(t('stream.turnCancelledNote', {}, locale))}</span></div>`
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
                <div>${esc(turn.error_detail.message || t('stream.turnErrorFallback', {}, locale))}</div>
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
                ${ICONS.refresh}<span>${esc(t('stream.retryTurn', {}, locale))}</span>
              </button>
            `
                : ''
            }
          </div>
        `
            : ''
        }
      </div>
    </article>
  `;
}

export function renderCompactCardHtml(checkpoint, state) {
  if (!checkpoint || !checkpoint.compact_id) return '';
  const locale = state?.locale ?? DEFAULT_LOCALE;
  const expanded =
    state?.expandedCompactIds instanceof Set &&
    state.expandedCompactIds.has(checkpoint.compact_id);
  const covered = Math.max(0, Number(checkpoint.covered_turns) || 0);
  const focus = String(checkpoint.focus || '').trim();
  const tokBefore = formatCompactTokens(checkpoint.tokens_before);
  const tokAfter = formatCompactTokens(checkpoint.tokens_after);
  const timeLabel = formatShortTime(checkpoint.created_at);
  const focusText = focus ? t('stream.compactFocus', { focus }, locale) : '';

  return `
    <section class="compact-block" data-compact-id="${esc(checkpoint.compact_id)}" aria-label="${esc(t('stream.compactAria', {}, locale))}">
      <div class="compact-divider">
        <span class="compact-divider-label">
          ${ICONS.layers}
          <span>${esc(t('stream.compactDivider', {}, locale))}</span>
          ${timeLabel ? `<span class="mono">· ${esc(timeLabel)}</span>` : ''}
        </span>
      </div>
      <div class="compact-card">
        <button
          class="compact-card-head"
          type="button"
          data-toggle-compact="${esc(checkpoint.compact_id)}"
          aria-expanded="${expanded ? 'true' : 'false'}"
        >
          <span class="compact-head-left truncate">
            ${expanded ? ICONS.chevronDown : ICONS.chevronRight}
            <span>${esc(t('stream.compactSummaryTitle', { count: covered }, locale))}</span>
            ${focusText ? `<span class="compact-focus-chip truncate" title="${esc(focusText)}">${esc(focusText)}</span>` : ''}
          </span>
          <span class="compact-token-pill mono">${esc(tokBefore)} → ${esc(tokAfter)} tok</span>
        </button>
        ${
          expanded
            ? `
          <div class="compact-card-body">
            <div class="assistant-prose compact-summary-prose">
              ${renderMarkdown(checkpoint.summary_markdown || '', locale)}
            </div>
            <div class="compact-card-note">${esc(t('stream.compactNote', {}, locale))}</div>
          </div>
        `
            : ''
        }
      </div>
    </section>
  `;
}

export function renderCompactingBannerHtml(compacting, locale = DEFAULT_LOCALE) {
  if (!compacting) return '';
  const focus = String(compacting.focus || '').trim();
  const covered = Number(compacting.covered_turns) || 0;
  const tokBefore = Number(compacting.tokens_before) || 0;
  const stepText =
    String(compacting.active_step || '').trim() || t('stream.compactingDefault', {}, locale);
  const focusText = focus ? t('stream.compactFocus', { focus }, locale) : '';

  return `
    <section class="compact-block compacting-banner" data-el="compacting-banner" role="status" aria-busy="true">
      <div class="compact-divider">
        <span class="compact-divider-label">
          <span class="pulse-dot" aria-hidden="true"></span>
          <span>${esc(stepText)}</span>
        </span>
      </div>
      <div class="compact-card compact-card-loading">
        <div class="compact-card-head compact-card-head-static">
          <span class="compact-head-left truncate">
            <span class="pulse-dot" aria-hidden="true"></span>
            <span>${esc(covered > 0 ? t('stream.compactingCovered', { count: covered }, locale) : t('stream.compactingGenerating', {}, locale))}</span>
            ${focusText ? `<span class="compact-focus-chip truncate">${esc(focusText)}</span>` : ''}
          </span>
          ${tokBefore > 0 ? `<span class="compact-token-pill mono">${esc(formatCompactTokens(tokBefore))} tok → …</span>` : ''}
        </div>
        <div class="trace-body-skel">
          <div class="skel skel-line-full"></div>
          <div class="skel skel-line-mid"></div>
          <div class="compact-card-note">${esc(t('stream.compactingCancelNote', {}, locale))}</div>
        </div>
      </div>
    </section>
  `;
}

function buildStreamTimelineEntries(agent) {
  const turns = Array.isArray(agent?.turns) ? agent.turns : [];
  const compacts = Array.isArray(agent?.compacts) ? agent.compacts : [];

  const compactsByAfter = new Map();
  for (const cp of compacts) {
    if (!cp || !cp.compact_id) continue;
    const key = String(cp.after_turn_id || '');
    if (!compactsByAfter.has(key)) compactsByAfter.set(key, []);
    compactsByAfter.get(key).push(cp);
  }

  const attachedIds = new Set();
  const entries = [];

  for (const turn of turns) {
    entries.push({ kind: 'turn', id: turn.turn_id, data: turn });
    const matched = compactsByAfter.get(String(turn.turn_id || ''));
    if (matched) {
      for (const cp of matched) {
        attachedIds.add(cp.compact_id);
        entries.push({ kind: 'compact', id: cp.compact_id, data: cp });
      }
    }
  }

  // Chronological unanchored compacts (e.g., checkpoint right before oldest loaded turn) go ahead of visible turns.
  const leadingCompacts = [];
  for (const cp of compacts) {
    if (!cp || !cp.compact_id || attachedIds.has(cp.compact_id)) continue;
    leadingCompacts.push({ kind: 'compact', id: cp.compact_id, data: cp });
  }

  return [...leadingCompacts, ...entries];
}

function renderEntryHtml(agent, entry, state) {
  if (entry.kind === 'compact') {
    return renderCompactCardHtml(entry.data, state);
  }
  return renderTurnHtml(agent, entry.data, state);
}

export function renderStreamContentHtml(agent, state) {
  const locale = state?.locale ?? DEFAULT_LOCALE;
  const turns = Array.isArray(agent?.turns) ? agent.turns : [];
  const compacts = Array.isArray(agent?.compacts) ? agent.compacts : [];
  const compacting = state?.compacting || null;

  if (state?.detailLoading && turns.length === 0 && compacts.length === 0 && !compacting) {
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

  if (turns.length === 0 && compacts.length === 0 && !compacting) {
    return `
      <div class="stream-inner">
        <div class="center-state center-state-compact">
          <div class="state-icon-box">${ICONS.spark}</div>
          <h2 class="state-title">${esc(t('stream.emptyChatTitle', {}, locale))}</h2>
          <p class="state-desc">${esc(t('stream.emptyChatDesc', {}, locale))}</p>
        </div>
      </div>
    `;
  }

  const timeline = buildStreamTimelineEntries(agent);
  const itemsHtml = timeline.map((entry) => renderEntryHtml(agent, entry, state)).join('');

  return `
    <div class="stream-inner">
      <div data-region="load-older">${renderLoadOlderBannerHtml(agent, state)}</div>
      <div class="stream-items" data-region="stream-items">${itemsHtml}</div>
      <div data-region="compacting-banner">${renderCompactingBannerHtml(compacting, locale)}</div>
    </div>
  `;
}

function syncRegionHtml(regionEl, nextHtml) {
  if (!regionEl) return;
  if (regionEl.dataset.lastHtml === nextHtml) return;
  regionEl.innerHTML = nextHtml;
  regionEl.dataset.lastHtml = nextHtml;
}

function patchSingleTurnNode(itemsEl, agent, turn, state) {
  if (!itemsEl || !turn || !turn.turn_id) return false;
  const html = renderTurnHtml(agent, turn, state);
  const existing = findDirectChildByAttr(itemsEl, 'data-turn-id', turn.turn_id);
  if (existing) {
    if (existing.dataset.lastHtml === html) return true;
    const nextNode = htmlToElement(html);
    if (nextNode) {
      nextNode.dataset.lastHtml = html;
      existing.replaceWith(nextNode);
    }
    return true;
  }
  const nextNode = htmlToElement(html);
  if (nextNode) {
    nextNode.dataset.lastHtml = html;
    itemsEl.appendChild(nextNode);
  }
  return true;
}

function patchSingleCompactNode(itemsEl, agent, checkpoint, state) {
  if (!itemsEl || !checkpoint || !checkpoint.compact_id) return false;
  const html = renderCompactCardHtml(checkpoint, state);
  const existing = findDirectChildByAttr(itemsEl, 'data-compact-id', checkpoint.compact_id);
  if (existing) {
    if (existing.dataset.lastHtml === html) return true;
    const nextNode = htmlToElement(html);
    if (nextNode) {
      nextNode.dataset.lastHtml = html;
      existing.replaceWith(nextNode);
    }
    return true;
  }
  const nextNode = htmlToElement(html);
  if (!nextNode) return false;
  nextNode.dataset.lastHtml = html;

  const anchor = checkpoint.after_turn_id
    ? findDirectChildByAttr(itemsEl, 'data-turn-id', checkpoint.after_turn_id)
    : null;
  if (anchor) {
    // Place after anchor turn and any earlier compacts already attached to that same turn.
    let insertAfter = anchor;
    while (insertAfter.nextElementSibling?.hasAttribute('data-compact-id')) {
      const siblingId = insertAfter.nextElementSibling.getAttribute('data-compact-id');
      const siblingCp = (agent.compacts || []).find((c) => c.compact_id === siblingId);
      if (siblingCp && String(siblingCp.after_turn_id) === String(checkpoint.after_turn_id)) {
        insertAfter = insertAfter.nextElementSibling;
      } else {
        break;
      }
    }
    insertAfter.after(nextNode);
  } else {
    itemsEl.appendChild(nextNode);
  }
  return true;
}

function reconcileStreamItems(itemsEl, agent, state) {
  const timeline = buildStreamTimelineEntries(agent);
  const existingKeys = Array.from(itemsEl.children).map((el) =>
    el.hasAttribute('data-turn-id')
      ? `turn:${el.getAttribute('data-turn-id')}`
      : `compact:${el.getAttribute('data-compact-id') || ''}`,
  );
  const nextKeys = timeline.map((e) => `${e.kind}:${e.id}`);

  const sameSequence =
    existingKeys.length === nextKeys.length &&
    existingKeys.every((k, idx) => k === nextKeys[idx]);

  if (sameSequence) {
    for (let i = 0; i < timeline.length; i += 1) {
      const entry = timeline[i];
      const html = renderEntryHtml(agent, entry, state);
      const node = itemsEl.children[i];
      if (!node || node.dataset.lastHtml === html) continue;
      const nextNode = htmlToElement(html);
      if (nextNode) {
        nextNode.dataset.lastHtml = html;
        node.replaceWith(nextNode);
      }
    }
    return;
  }

  // Rebuild stream-items cleanly when sequence changed (e.g., session switch or reload).
  const frag = document.createDocumentFragment();
  for (const entry of timeline) {
    const html = renderEntryHtml(agent, entry, state);
    const node = htmlToElement(html);
    if (node) {
      node.dataset.lastHtml = html;
      frag.appendChild(node);
    }
  }
  itemsEl.replaceChildren(frag);
}

/**
 * Incrementally patch the conversation stream DOM without destroying untouched historical turns.
 * Supported reasons:
 *   - 'tick'             : updates ONLY elapsed duration text on active running turn
 *   - 'load-older-state' : updates ONLY top load-older banner (loading / error)
 *   - 'prepend-older'    : prepends newly loaded older turns + compacts, locking scrollTop
 *   - 'patch-turn'       : patches or appends target running/completed turn only
 *   - 'patch-trace' / 'toggle-trace' / 'trace-fetch' : patches target turn trace only
 *   - 'patch-compact' / 'toggle-compact' / 'compact-state' : patches compact card / progress banner only
 *   - 'full' (default)   : reconciles changed items in-place, full mount on context switch
 */
export function patchStreamDom(streamEl, agent, state, options = {}) {
  if (!streamEl) return;

  const {
    reason = 'full',
    targetTurnId = null,
    targetCompactId = null,
    switchedContext = false,
  } = options;

  const locale = state?.locale ?? DEFAULT_LOCALE;
  const turns = Array.isArray(agent?.turns) ? agent.turns : [];
  const compacts = Array.isArray(agent?.compacts) ? agent.compacts : [];
  const compacting = state?.compacting || null;

  // Loading or empty workspace state
  if (state?.detailLoading && turns.length === 0 && compacts.length === 0 && !compacting) {
    streamEl.dataset.streamMode = 'loading';
    streamEl.innerHTML = renderStreamContentHtml(agent, state);
    return;
  }

  if (turns.length === 0 && compacts.length === 0 && !compacting) {
    streamEl.dataset.streamMode = 'empty';
    streamEl.innerHTML = renderStreamContentHtml(agent, state);
    return;
  }

  const itemsEl = streamEl.querySelector('[data-region="stream-items"]');
  const loadOlderEl = streamEl.querySelector('[data-region="load-older"]');
  const compactingEl = streamEl.querySelector('[data-region="compacting-banner"]');

  // Initial mount or Agent/Session switch (render each entry once and seed dataset.lastHtml)
  if (switchedContext || streamEl.dataset.streamMode !== 'active' || !itemsEl) {
    streamEl.dataset.streamMode = 'active';
    const loadOlderHtml = renderLoadOlderBannerHtml(agent, state);
    const compactingHtml = renderCompactingBannerHtml(compacting, locale);
    const timeline = buildStreamTimelineEntries(agent);
    const renderedEntries = timeline.map((entry) => renderEntryHtml(agent, entry, state));

    streamEl.innerHTML = `
      <div class="stream-inner">
        <div data-region="load-older">${loadOlderHtml}</div>
        <div class="stream-items" data-region="stream-items">${renderedEntries.join('')}</div>
        <div data-region="compacting-banner">${compactingHtml}</div>
      </div>
    `;
    const freshLoadOlder = streamEl.querySelector('[data-region="load-older"]');
    if (freshLoadOlder) freshLoadOlder.dataset.lastHtml = loadOlderHtml;
    const freshCompacting = streamEl.querySelector('[data-region="compacting-banner"]');
    if (freshCompacting) freshCompacting.dataset.lastHtml = compactingHtml;
    const freshItems = streamEl.querySelector('[data-region="stream-items"]');
    if (freshItems) {
      for (let i = 0; i < renderedEntries.length && i < freshItems.children.length; i += 1) {
        freshItems.children[i].dataset.lastHtml = renderedEntries[i];
      }
    }
    streamEl.scrollTop = streamEl.scrollHeight;
    return;
  }

  // 1. Live 1-second tick: mutate ONLY the running turn's elapsed text node
  if (reason === 'tick') {
    const runningTurn =
      (agent.active_turn_id && turns.find((t) => t.turn_id === agent.active_turn_id)) ||
      [...turns].reverse().find((t) => t.status === 'running');
    if (!runningTurn) return;
    const turnNode = findDirectChildByAttr(itemsEl, 'data-turn-id', runningTurn.turn_id);
    const durEl = turnNode?.querySelector('[data-el="turn-duration"]');
    if (durEl) {
      durEl.textContent = `· ${formatTurnDurationText(agent, runningTurn, locale)}`;
    }
    return;
  }

  // 2. Load-older banner state only (loading / error)
  if (reason === 'load-older-state') {
    syncRegionHtml(loadOlderEl, renderLoadOlderBannerHtml(agent, state));
    return;
  }

  // 3. Prepend older turns while strictly preserving viewport scroll anchor
  if (reason === 'prepend-older') {
    const prevScrollHeight = streamEl.scrollHeight;
    const prevScrollTop = streamEl.scrollTop;

    syncRegionHtml(loadOlderEl, renderLoadOlderBannerHtml(agent, state));

    const timeline = buildStreamTimelineEntries(agent);
    const existingTurnIds = new Set();
    const existingCompactIds = new Set();
    for (const child of itemsEl.children) {
      if (child.hasAttribute('data-turn-id')) existingTurnIds.add(child.getAttribute('data-turn-id'));
      if (child.hasAttribute('data-compact-id')) {
        existingCompactIds.add(child.getAttribute('data-compact-id'));
      }
    }

    const frag = document.createDocumentFragment();
    for (const entry of timeline) {
      if (entry.kind === 'turn' && existingTurnIds.has(entry.id)) break;
      if (entry.kind === 'compact' && existingCompactIds.has(entry.id)) continue;
      const html = renderEntryHtml(agent, entry, state);
      const node = htmlToElement(html);
      if (node) {
        node.dataset.lastHtml = html;
        frag.appendChild(node);
      }
    }
    if (frag.childNodes.length > 0) {
      itemsEl.prepend(frag);
    }
    streamEl.scrollTop = prevScrollTop + (streamEl.scrollHeight - prevScrollHeight);
    return;
  }

  const distanceFromBottom = streamEl.scrollHeight - streamEl.scrollTop - streamEl.clientHeight;
  const wasNearBottom = distanceFromBottom < 80;

  // 4. Patch single trace toggle / lazy fetch result (never auto-scroll away from user reading)
  if (reason === 'patch-trace' || reason === 'toggle-trace' || reason === 'trace-fetch') {
    if (targetTurnId) {
      const turn = turns.find((t) => t.turn_id === targetTurnId);
      if (turn) patchSingleTurnNode(itemsEl, agent, turn, state);
      return;
    }
    reconcileStreamItems(itemsEl, agent, state);
    return;
  }

  // 5. Patch single /compact checkpoint or compacting progress banner
  if (reason === 'patch-compact' || reason === 'toggle-compact' || reason === 'compact-state') {
    syncRegionHtml(compactingEl, renderCompactingBannerHtml(compacting, locale));
    if (targetCompactId) {
      const cp = compacts.find((c) => c.compact_id === targetCompactId);
      if (cp) patchSingleCompactNode(itemsEl, agent, cp, state);
    } else {
      for (const cp of compacts) {
        patchSingleCompactNode(itemsEl, agent, cp, state);
      }
    }
    if (wasNearBottom && reason !== 'toggle-compact') {
      streamEl.scrollTop = streamEl.scrollHeight;
    }
    return;
  }

  // 6. Patch active streaming/completed turn only
  if (reason === 'patch-turn') {
    syncRegionHtml(loadOlderEl, renderLoadOlderBannerHtml(agent, state));
    syncRegionHtml(compactingEl, renderCompactingBannerHtml(compacting, locale));
    const resolvedId =
      targetTurnId || agent.active_turn_id || (turns.length > 0 ? turns[turns.length - 1].turn_id : null);
    const turn = resolvedId ? turns.find((t) => t.turn_id === resolvedId) : null;
    if (turn) {
      patchSingleTurnNode(itemsEl, agent, turn, state);
    }
    if (wasNearBottom) {
      streamEl.scrollTop = streamEl.scrollHeight;
    }
    return;
  }

  // 7. Generic fallback sync (including reason === 'locale'): reconcile in place without wiping identical nodes
  syncRegionHtml(loadOlderEl, renderLoadOlderBannerHtml(agent, state));
  reconcileStreamItems(itemsEl, agent, state);
  syncRegionHtml(compactingEl, renderCompactingBannerHtml(compacting, locale));
  if (wasNearBottom && reason !== 'locale') {
    streamEl.scrollTop = streamEl.scrollHeight;
  }
}
