/**
 * Pure UI parser and merger for standard MCP Server JSON / JSONC configurations.
 * Supports:
 *   1) Wrapper object:  {"mcpServers": {"name": {"command": "...", "args": [...], "env": {...}}}}
 *   2) Flat map:        {"name": {"url": "http://...", "headers": {...}}}
 *   3) Server array:    [{"name": "name", "transport": "stdio", "command": "..."}]
 * Zero network access, zero localStorage, zero biz imports.
 */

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

function normalizeServerEntry(name, rawCfg) {
  const trimmedName = String(name || '').trim();
  if (!trimmedName) {
    return { error: '存在缺少服务名称 (name) 的 MCP 配置项。' };
  }
  if (!isPlainObject(rawCfg)) {
    return { error: `MCP「${trimmedName}」的配置必须是 JSON 对象。` };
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
        error: `MCP「${trimmedName}」为 HTTP 模式，请提供以 http:// 或 https:// 开头的 url 或 serverUrl。`,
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
      error: `MCP「${trimmedName}」为 stdio 模式，请提供启动命令 (command)。`,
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
export function parseMcpServersJsonText(text) {
  const raw = String(text ?? '').trim();
  if (!raw) {
    return { error: '请先粘贴标准 MCP Server JSON 配置。' };
  }

  const cleaned = stripTrailingCommas(stripJsoncComments(raw)).trim();
  if (!cleaned) {
    return { error: '未检测到有效的 JSON 内容（仅包含注释或空白）。' };
  }

  let parsed;
  try {
    parsed = JSON.parse(cleaned);
  } catch (_err) {
    return { error: 'JSON 语法无效，请检查引号、逗号与括号是否配对。' };
  }

  const pairs = [];
  if (Array.isArray(parsed)) {
    for (const entry of parsed) {
      if (!isPlainObject(entry)) {
        return { error: '数组中的每一项都必须是包含 name 的 JSON 对象。' };
      }
      pairs.push([entry.name, entry]);
    }
  } else if (isPlainObject(parsed)) {
    let mapObj = parsed;
    if (Object.prototype.hasOwnProperty.call(parsed, 'mcpServers')) {
      if (!isPlainObject(parsed.mcpServers)) {
        return { error: 'mcpServers 字段必须是对象映射（例如 {"mcpServers": {"name": {...}}}）。' };
      }
      mapObj = parsed.mcpServers;
    }
    for (const [name, cfg] of Object.entries(mapObj)) {
      pairs.push([name, cfg]);
    }
  } else {
    return { error: 'JSON 根结构必须为对象（mcpServers 或服务映射）或服务数组。' };
  }

  if (pairs.length === 0) {
    return { error: '未解析到任何 MCP Server 配置项。' };
  }

  const items = [];
  for (const [name, cfg] of pairs) {
    const res = normalizeServerEntry(name, cfg);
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
