/**
 * Pure UI parser and merger for standard MCP Server JSON / JSONC configurations.
 * Supports:
 *   1) Wrapper object:  {"mcpServers": {"name": {"command": "...", "args": [...], "env": {...}}}}
 *   2) Flat map:        {"name": {"url": "http://...", "headers": {...}}}
 *   3) Server array:    [{"name": "name", "transport": "stdio", "command": "..."}]
 * Zero network access, zero localStorage, zero biz imports.
 */

import { DEFAULT_LOCALE, t } from './i18n.js';

/**
 * Strip JSONC single-line (`//`) and multi-line (`/* *\/`) comments outside quoted strings,
 * preserving URLs like "http://..." and line structure.
 */
export function stripJsoncComments(text) {
  const src = String(text ?? '');
  let out = '';
  let inString = false;
  let escaped = false;
  let i = 0;

  while (i < src.length) {
    const ch = src[i];
    const next = i + 1 < src.length ? src[i + 1] : '';

    if (inString) {
      out += ch;
      if (escaped) {
        escaped = false;
      } else if (ch === '\\') {
        escaped = true;
      } else if (ch === '"') {
        inString = false;
      }
      i += 1;
      continue;
    }

    if (ch === '"') {
      inString = true;
      out += ch;
      i += 1;
      continue;
    }

    if (ch === '/' && next === '/') {
      i += 2;
      while (i < src.length && src[i] !== '\n') {
        i += 1;
      }
      continue;
    }

    if (ch === '/' && next === '*') {
      i += 2;
      while (i < src.length) {
        if (src[i] === '*' && i + 1 < src.length && src[i + 1] === '/') {
          i += 2;
          break;
        }
        if (src[i] === '\n') out += '\n';
        i += 1;
      }
      continue;
    }

    out += ch;
    i += 1;
  }

  return out;
}

function stripTrailingCommas(jsonText) {
  let out = '';
  let inString = false;
  let escaped = false;

  for (let i = 0; i < jsonText.length; i += 1) {
    const ch = jsonText[i];
    if (inString) {
      out += ch;
      if (escaped) {
        escaped = false;
      } else if (ch === '\\') {
        escaped = true;
      } else if (ch === '"') {
        inString = false;
      }
      continue;
    }
    if (ch === '"') {
      inString = true;
      out += ch;
      continue;
    }
    if (ch === ',') {
      let j = i + 1;
      while (j < jsonText.length && /\s/.test(jsonText[j])) j += 1;
      if (j < jsonText.length && (jsonText[j] === '}' || jsonText[j] === ']')) {
        continue;
      }
    }
    out += ch;
  }

  return out;
}

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function formatArgsToText(args) {
  if (typeof args === 'string') return args;
  if (!Array.isArray(args)) return '';
  return args
    .map((arg) => {
      const s = String(arg ?? '');
      if (/\s|["']/.test(s)) {
        return `"${s.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"`;
      }
      return s;
    })
    .filter((s) => s.length > 0)
    .join(' ');
}

function formatRecordLines(obj, separator) {
  if (!isPlainObject(obj)) return '';
  const lines = [];
  for (const [k, v] of Object.entries(obj)) {
    const key = String(k || '').trim();
    if (!key) continue;
    lines.push(`${key}${separator}${v == null ? '' : String(v)}`);
  }
  return lines.join('\n');
}

function normalizeServerEntry(name, rawCfg, locale = DEFAULT_LOCALE) {
  const trimmedName = String(name || '').trim();
  if (!trimmedName) {
    return { error: t('mcpJson.missingName', {}, locale) };
  }
  if (!isPlainObject(rawCfg)) {
    return { error: t('mcpJson.entryMustBeObject', { name: trimmedName }, locale) };
  }

  const rawUrl = String(rawCfg.url ?? rawCfg.serverUrl ?? '').trim();
  const rawType = String(rawCfg.type ?? rawCfg.transport ?? '').trim().toLowerCase();
  const isHttp =
    Boolean(rawUrl) ||
    rawType === 'http' ||
    rawType === 'streamable-http' ||
    rawType === 'sse';
  const transport = isHttp ? 'http' : 'stdio';

  let enabled = true;
  if (rawCfg.disabled !== undefined) {
    enabled = !Boolean(rawCfg.disabled);
  } else if (rawCfg.enabled !== undefined) {
    enabled = Boolean(rawCfg.enabled);
  }

  const hasEnvObj = isPlainObject(rawCfg.env) && Object.keys(rawCfg.env).length > 0;
  const hasHeadersObj = isPlainObject(rawCfg.headers) && Object.keys(rawCfg.headers).length > 0;

  if (transport === 'http') {
    if (!rawUrl || (!rawUrl.startsWith('http://') && !rawUrl.startsWith('https://'))) {
      return {
        error: t('mcpJson.httpUrlRequired', { name: trimmedName }, locale),
      };
    }
    return {
      item: {
        name: trimmedName,
        transport: 'http',
        command: '',
        args_text: '',
        cwd: '',
        url: rawUrl,
        enabled,
        env_text: '',
        headers_text: hasHeadersObj ? formatRecordLines(rawCfg.headers, ': ') : '',
      },
    };
  }

  const command = String(rawCfg.command ?? '').trim();
  if (!command) {
    return {
      error: t('mcpJson.stdioCommandRequired', { name: trimmedName }, locale),
    };
  }

  return {
    item: {
      name: trimmedName,
      transport: 'stdio',
      command,
      args_text: formatArgsToText(rawCfg.args),
      cwd: typeof rawCfg.cwd === 'string' ? rawCfg.cwd.trim() : '',
      url: '',
      enabled,
      env_text: hasEnvObj ? formatRecordLines(rawCfg.env, '=') : '',
      headers_text: '',
    },
  };
}

/**
 * Parse standard AGY/Claude/Gemini MCP JSON or JSONC text into drawer editable MCP rows.
 * Never throws; returns `{ items: [...] }` on success or `{ error: '...' }` on failure.
 */
export function parseMcpServersJsonText(text, locale = DEFAULT_LOCALE) {
  const raw = String(text ?? '').trim();
  if (!raw) {
    return { error: t('mcpJson.pasteFirst', {}, locale) };
  }

  const cleaned = stripTrailingCommas(stripJsoncComments(raw)).trim();
  if (!cleaned) {
    return { error: t('mcpJson.emptyContent', {}, locale) };
  }

  let parsed;
  try {
    parsed = JSON.parse(cleaned);
  } catch (_err) {
    return { error: t('mcpJson.invalidSyntax', {}, locale) };
  }

  const pairs = [];
  if (Array.isArray(parsed)) {
    for (const entry of parsed) {
      if (!isPlainObject(entry)) {
        return { error: t('mcpJson.arrayItemsMustBeObjects', {}, locale) };
      }
      pairs.push([entry.name, entry]);
    }
  } else if (isPlainObject(parsed)) {
    let mapObj = parsed;
    if (Object.prototype.hasOwnProperty.call(parsed, 'mcpServers')) {
      if (!isPlainObject(parsed.mcpServers)) {
        return { error: t('mcpJson.mcpServersMustBeObject', {}, locale) };
      }
      mapObj = parsed.mcpServers;
    }
    for (const [name, cfg] of Object.entries(mapObj)) {
      pairs.push([name, cfg]);
    }
  } else {
    return { error: t('mcpJson.rootMustBeObjectOrArray', {}, locale) };
  }

  if (pairs.length === 0) {
    return { error: t('mcpJson.noEntriesParsed', {}, locale) };
  }

  const items = [];
  for (const [name, cfg] of pairs) {
    const res = normalizeServerEntry(name, cfg, locale);
    if (res.error) return { error: res.error };
    items.push(res.item);
  }

  return { items };
}

/**
 * Upsert imported MCP rows into existing custom rows by trimmed `name`.
 * Preserves unrelated existing rows, and keeps existing `env_keys` / `header_keys`
 * when an imported row omits `env_text` / `headers_text` (so PATCH preserves stored secrets).
 */
export function mergeImportedMcpServers(existingList, importedList) {
  const merged = Array.isArray(existingList) ? existingList.map((srv) => ({ ...srv })) : [];
  const indexByName = new Map();

  for (let i = 0; i < merged.length; i += 1) {
    const key = String(merged[i]?.name || '').trim();
    if (key && !indexByName.has(key)) {
      indexByName.set(key, i);
    }
  }

  for (const incoming of importedList || []) {
    const key = String(incoming?.name || '').trim();
    if (!key) continue;

    if (indexByName.has(key)) {
      const idx = indexByName.get(key);
      const prev = merged[idx];
      const next = {
        ...prev,
        ...incoming,
        name: key,
      };
      // Preserve saved secret key metadata when imported JSON omits env / headers.
      if (!incoming.env_text && Array.isArray(prev.env_keys)) {
        next.env_keys = [...prev.env_keys];
      }
      if (!incoming.headers_text && Array.isArray(prev.header_keys)) {
        next.header_keys = [...prev.header_keys];
      }
      merged[idx] = next;
    } else {
      indexByName.set(key, merged.length);
      merged.push({ ...incoming, name: key });
    }
  }

  return merged;
}
