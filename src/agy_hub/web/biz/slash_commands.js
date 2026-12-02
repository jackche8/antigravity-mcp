/**
 * Frontend business helper: 6-command slash parser/dispatcher and recent-models persistence.
 * Consumes single-source SLASH_COMMANDS / SLASH_FIRST_TOKEN_RE / isSlashCommandSubmission
 * from ../ui/composer_popovers.js (zero duplicated command tables).
 */

import {
  SLASH_COMMANDS,
  SLASH_FIRST_TOKEN_RE,
  isSlashCommandSubmission,
} from '../ui/composer_popovers.js';
import { DEFAULT_LOCALE, t } from '../ui/i18n.js';

export const RECENT_MODELS_STORAGE_KEY = 'agy_hub_recent_models_v3';
export const MAX_RECENT_MODELS = 4;

export function loadRecentModels() {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return [];
    const raw = window.localStorage.getItem(RECENT_MODELS_STORAGE_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    const seen = new Set();
    const out = [];
    for (const item of parsed) {
      const id = String(item || '').trim();
      if (!id || seen.has(id)) continue;
      seen.add(id);
      out.push(id);
      if (out.length >= MAX_RECENT_MODELS) break;
    }
    return out;
  } catch (_err) {
    return [];
  }
}

export function saveRecentModels(models) {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return;
    const normalized = Array.isArray(models) ? models.slice(0, MAX_RECENT_MODELS) : [];
    window.localStorage.setItem(RECENT_MODELS_STORAGE_KEY, JSON.stringify(normalized));
  } catch (_err) {
    // Ignore storage quota or private-mode restrictions.
  }
}

export function recordRecentModel(currentList, modelId) {
  const cleaned = String(modelId || '').trim();
  const base = Array.isArray(currentList) ? currentList : [];
  if (!cleaned) return base.slice(0, MAX_RECENT_MODELS);
  const next = [cleaned, ...base.filter((id) => id !== cleaned)].slice(0, MAX_RECENT_MODELS);
  saveRecentModels(next);
  return next;
}

/**
 * Parse a single-line slash command string. Returns null for non-slash inputs
 * (including absolute attachment paths such as /home/user/file.png).
 */
export function parseSlashCommand(rawInput) {
  const trimmed = String(rawInput || '').trim();
  if (!isSlashCommandSubmission(trimmed)) return null;

  const firstWs = trimmed.search(/\s/);
  const command = (firstWs < 0 ? trimmed : trimmed.slice(0, firstWs)).toLowerCase();
  if (!SLASH_FIRST_TOKEN_RE.test(command) || command.length <= 1) return null;

  const args = firstWs < 0 ? '' : trimmed.slice(firstWs + 1).trim();
  const spec = SLASH_COMMANDS.find((c) => c.name === command) || null;
  return { command, args, spec };
}

/**
 * Dispatch a validated slash command across the 6 core console actions.
 * Enforces Decision #9 lock guard on mutating commands in running/closed states and
 * fails loudly via onError on unknown commands.
 */
export function dispatchSlashCommand({
  rawInput,
  agent,
  availableModels = [],
  handlers = {},
  locale = DEFAULT_LOCALE,
}) {
  const parsed = parseSlashCommand(rawInput);
  if (!parsed) {
    return { handled: false };
  }

  const { command, args, spec } = parsed;
  if (!spec) {
    handlers.onError?.({
      code: 'UNKNOWN_SLASH_COMMAND',
      message: t('slash.unknownCommand', { command, count: SLASH_COMMANDS.length }, locale),
    });
    return { handled: true, ok: false, command, errorCode: 'UNKNOWN_SLASH_COMMAND' };
  }

  const agentStatus = agent?.status || '';
  if (spec.mutating && (!agent || agentStatus === 'running' || agentStatus === 'closed')) {
    const isClosed = agentStatus === 'closed';
    const errorCode = !agent ? 'AGENT_NOT_SELECTED' : isClosed ? 'AGENT_CLOSED' : 'AGENT_BUSY';
    const message = !agent
      ? t('slash.agentNotSelected', { command }, locale)
      : isClosed
        ? t('slash.agentClosed', { command }, locale)
        : t('slash.agentBusy', { command }, locale);
    handlers.onError?.({ code: errorCode, message });
    return { handled: true, ok: false, command, errorCode };
  }

  switch (command) {
    case '/new':
      handlers.onNewSession?.(agent.agent_id, { title: args });
      return { handled: true, ok: true, command, args, clearDraft: true, closePopover: true };

    case '/compact':
      handlers.onCompactSession?.(agent.agent_id, { focus: args });
      return { handled: true, ok: true, command, args, clearDraft: true, closePopover: true };

    case '/model': {
      const keyword = args.trim();
      const exact = keyword
        ? availableModels.find((m) => String(m?.id || '').toLowerCase() === keyword.toLowerCase())
        : null;
      if (exact) {
        handlers.onSwitchAgentModel?.(agent.agent_id, exact.id);
        return { handled: true, ok: true, command, args: keyword, clearDraft: true, closePopover: true };
      }
      handlers.onOpenModelPopover?.({ initialQuery: keyword });
      return { handled: true, ok: true, command, args: keyword, clearDraft: true, closePopover: false };
    }

    case '/history':
      if (!agent?.agent_id) {
        handlers.onError?.({
          code: 'AGENT_NOT_SELECTED',
          message: t('slash.historyAgentNotSelected', {}, locale),
        });
        return { handled: true, ok: false, command, errorCode: 'AGENT_NOT_SELECTED' };
      }
      handlers.onOpenHistory?.(agent.agent_id);
      return { handled: true, ok: true, command, args, clearDraft: true, closePopover: true };

    case '/usage':
      handlers.onOpenQuota?.();
      return { handled: true, ok: true, command, args, clearDraft: true, closePopover: true };

    case '/help':
      handlers.onOpenHelpPopover?.();
      return { handled: true, ok: true, command, args, clearDraft: true, closePopover: false };

    default:
      return { handled: false };
  }
}
