/**
 * Pure HTML escaping, complete GFM Markdown renderer (tables, headings h1-h6,
 * hr, strikethrough, task lists, code blocks), and sandboxed HTML preview cards.
 * No network calls, no external dependencies, safe against script injection.
 */

import { DEFAULT_LOCALE, normalizeLocale, t } from './i18n.js';

export function esc(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function isSafeHttpUrl(rawUrl) {
  const trimmed = String(rawUrl || '').trim();
  return /^https?:\/\/[^\s<>"']+$/i.test(trimmed);
}

function stripScriptTags(rawHtml) {
  return String(rawHtml || '')
    .replace(/<script\b[^>]*>[\s\S]*?<\/script\s*>/gi, '')
    .replace(/<script\b[^>]*\/?>/gi, '');
}

function buildSandboxedSrcdoc(rawHtml, locale = DEFAULT_LOCALE) {
  const safeBody = stripScriptTags(rawHtml).trim();
  if (/^\s*(?:<!doctype\s+html|<html[\s>])/i.test(safeBody)) {
    return safeBody;
  }
  const htmlLang = normalizeLocale(locale) === 'zh' ? 'zh-CN' : 'en';
  const baseStyle = [
    '*,*::before,*::after{box-sizing:border-box}',
    'html,body{margin:0;padding:12px;font-family:system-ui,-apple-system,"PingFang SC","Noto Sans SC",sans-serif;font-size:14px;line-height:1.6;color:#131A1C;background:#FFFFFF;overflow-x:auto}',
    'img,svg,table{max-width:100%}',
  ].join('');
  return `<!DOCTYPE html><html lang="${htmlLang}"><head><meta charset="UTF-8"><style>${baseStyle}</style></head><body>${safeBody}</body></html>`;
}

function renderFencedBlock(rawLang, rawCode, locale = DEFAULT_LOCALE) {
  const lang = String(rawLang || '').trim();
  const normalizedLang = lang.toLowerCase();
  const code = String(rawCode || '').replace(/\n$/, '');

  if (normalizedLang === 'html' || normalizedLang === 'htm') {
    const srcdoc = buildSandboxedSrcdoc(code, locale);
    return (
      `<div class="md-html-card">` +
      `<div class="md-html-header">` +
      `<span class="source-tag">${esc(t('md.htmlPreview', {}, locale))}</span>` +
      `<span class="md-html-hint">${esc(t('md.htmlSandboxHint', {}, locale))}</span>` +
      `</div>` +
      `<iframe class="md-html-frame" sandbox="" referrerpolicy="no-referrer" title="${esc(t('md.htmlFrameTitle', {}, locale))}" srcdoc="${esc(srcdoc)}"></iframe>` +
      `<details class="md-html-source">` +
      `<summary>${esc(t('md.viewHtmlSource', {}, locale))}</summary>` +
      `<pre data-lang="html"><code>${esc(code)}</code></pre>` +
      `</details>` +
      `</div>`
    );
  }

  if (lang) {
    return (
      `<div class="md-code-block">` +
      `<div class="md-code-header"><span class="mono">${esc(lang)}</span></div>` +
      `<pre data-lang="${esc(lang)}"><code>${esc(code)}</code></pre>` +
      `</div>`
    );
  }
  return `<pre><code>${esc(code)}</code></pre>`;
}

function formatInline(escapedText) {
  const inlineCodeSlots = [];
  let text = escapedText.replace(/`([^`\n]+)`/g, (_match, code) => {
    const idx = inlineCodeSlots.length;
    inlineCodeSlots.push(`<code>${code}</code>`);
    return `\u0000IC${idx}\u0000`;
  });

  // Safe links [label](https://...) — stash before bold/italic/strike so symbols in URLs stay intact
  const linkSlots = [];
  text = text.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (full, label, href) => {
    const unescapedHref = href.replace(/&amp;/g, '&');
    if (!isSafeHttpUrl(unescapedHref)) {
      return full;
    }
    const idx = linkSlots.length;
    linkSlots.push(
      `<a href="${esc(unescapedHref)}" target="_blank" rel="noopener noreferrer">${label}</a>`,
    );
    return `\u0000LK${idx}\u0000`;
  });

  // Safe explicit line break tags (<br> / <br/>) often used inside GFM table cells
  text = text.replace(/&lt;br\s*\/?&gt;/gi, '<br />');

  // Strikethrough (~~text~~), bold (**text**), italic (*text*)
  text = text.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
  text = text.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  text = text.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');

  text = text.replace(/\u0000LK(\d+)\u0000/g, (_m, idx) => linkSlots[Number(idx)] ?? '');
  return text.replace(/\u0000IC(\d+)\u0000/g, (_m, idx) => inlineCodeSlots[Number(idx)] ?? '');
}

function splitTableCells(rawLine) {
  let line = String(rawLine || '').trim();
  if (line.startsWith('|')) line = line.slice(1);
  if (line.endsWith('|') && !line.endsWith('\\|')) line = line.slice(0, -1);

  const cells = [];
  let cur = '';
  let inCode = false;

  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (ch === '\\' && i + 1 < line.length && line[i + 1] === '|') {
      cur += '|';
      i += 1;
      continue;
    }
    if (ch === '`') {
      inCode = !inCode;
      cur += ch;
      continue;
    }
    if (ch === '|' && !inCode) {
      cells.push(cur.trim());
      cur = '';
      continue;
    }
    cur += ch;
  }
  cells.push(cur.trim());
  return cells;
}

function parseTableAlignments(rawLine) {
  const trimmed = String(rawLine || '').trim();
  if (!trimmed.includes('-')) return null;
  if (!/^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$/.test(trimmed)) {
    return null;
  }
  return splitTableCells(trimmed).map((cell) => {
    const startsColon = cell.startsWith(':');
    const endsColon = cell.endsWith(':');
    if (startsColon && endsColon) return 'md-align-center';
    if (endsColon) return 'md-align-right';
    return 'md-align-left';
  });
}

function isHorizontalRule(trimmed) {
  return /^(?:[-*_])(?:\s*[-*_]){2,}$/.test(trimmed) && new Set(trimmed.replace(/\s+/g, '')).size === 1;
}

function renderGfmTable(headerCells, alignments, bodyRows) {
  const colCount = headerCells.length;
  const alignAt = (idx) => alignments[idx] || 'md-align-left';

  const thead = `<thead><tr>${headerCells
    .map((cell, idx) => `<th class="${alignAt(idx)}">${formatInline(esc(cell))}</th>`)
    .join('')}</tr></thead>`;

  const tbody = bodyRows.length
    ? `<tbody>${bodyRows
        .map((row) => {
          const cells = Array.from({ length: colCount }, (_v, idx) => row[idx] ?? '');
          return `<tr>${cells
            .map((cell, idx) => `<td class="${alignAt(idx)}">${formatInline(esc(cell))}</td>`)
            .join('')}</tr>`;
        })
        .join('')}</tbody>`
    : '';

  return `<div class="md-table-wrap"><table class="md-table">${thead}${tbody}</table></div>`;
}

export function renderMarkdown(markdown, locale = DEFAULT_LOCALE) {
  if (!markdown) return '';
  const normalized = String(markdown).replace(/\r\n?/g, '\n');

  const codeBlocks = [];
  const withCodePlaceholders = normalized.replace(
    /```([a-zA-Z0-9_+-]*)[ \t]*\n([\s\S]*?)```/g,
    (_match, lang, code) => {
      const idx = codeBlocks.length;
      codeBlocks.push(renderFencedBlock(lang, code, locale));
      return `\n\u0000CB${idx}\u0000\n`;
    },
  );

  const lines = withCodePlaceholders.split('\n');
  const html = [];
  let listType = null; // 'ul' | 'ol' | null
  let quoteLines = [];
  let paraLines = [];

  const flushParagraph = () => {
    if (!paraLines.length) return;
    html.push(`<p>${paraLines.map((l) => formatInline(esc(l))).join('<br />')}</p>`);
    paraLines = [];
  };

  const flushQuote = () => {
    if (!quoteLines.length) return;
    html.push(
      `<blockquote><p>${quoteLines.map((l) => formatInline(esc(l))).join('<br />')}</p></blockquote>`,
    );
    quoteLines = [];
  };

  const closeList = () => {
    if (!listType) return;
    html.push(`</${listType}>`);
    listType = null;
  };

  for (let i = 0; i < lines.length; i += 1) {
    const rawLine = lines[i];
    const trimmed = rawLine.trim();

    const codeMatch = trimmed.match(/^\u0000CB(\d+)\u0000$/);
    if (codeMatch) {
      flushParagraph();
      flushQuote();
      closeList();
      html.push(codeBlocks[Number(codeMatch[1])] ?? '');
      continue;
    }

    if (trimmed === '') {
      flushParagraph();
      flushQuote();
      closeList();
      continue;
    }

    // Horizontal rule (checked before unordered lists so `---` / `***` parses as <hr>)
    if (isHorizontalRule(trimmed)) {
      flushParagraph();
      flushQuote();
      closeList();
      html.push('<hr class="md-hr" />');
      continue;
    }

    // GFM Pipe Table: header row with `|` followed by alignment separator row
    if (trimmed.includes('|') && i + 1 < lines.length) {
      const alignments = parseTableAlignments(lines[i + 1]);
      if (alignments) {
        const headerCells = splitTableCells(trimmed);
        if (headerCells.length === alignments.length) {
          flushParagraph();
          flushQuote();
          closeList();
          const bodyRows = [];
          let j = i + 2;
          while (j < lines.length) {
            const nextTrim = lines[j].trim();
            if (
              !nextTrim ||
              !nextTrim.includes('|') ||
              /^\u0000CB\d+\u0000$/.test(nextTrim) ||
              isHorizontalRule(nextTrim)
            ) {
              break;
            }
            bodyRows.push(splitTableCells(nextTrim));
            j += 1;
          }
          html.push(renderGfmTable(headerCells, alignments, bodyRows));
          i = j - 1;
          continue;
        }
      }
    }

    const headingMatch = trimmed.match(/^(#{1,6})\s+(.+)$/);
    if (headingMatch) {
      flushParagraph();
      flushQuote();
      closeList();
      const level = headingMatch[1].length;
      html.push(`<h${level}>${formatInline(esc(headingMatch[2]))}</h${level}>`);
      continue;
    }

    if (/^>\s?/.test(trimmed)) {
      flushParagraph();
      closeList();
      quoteLines.push(trimmed.replace(/^>\s?/, ''));
      continue;
    }
    flushQuote();

    const ulMatch = trimmed.match(/^[-*]\s+(.+)$/);
    if (ulMatch) {
      flushParagraph();
      if (listType !== 'ul') {
        closeList();
        html.push('<ul>');
        listType = 'ul';
      }
      const taskMatch = ulMatch[1].match(/^\[( |x|X)\]\s+(.*)$/);
      if (taskMatch) {
        const checked = taskMatch[1].toLowerCase() === 'x';
        const taskLabel = t(checked ? 'md.taskDone' : 'md.taskTodo', {}, locale);
        html.push(
          `<li class="md-task-item"><input class="md-task-box" type="checkbox" disabled ${checked ? 'checked' : ''} aria-label="${esc(taskLabel)}" /><span>${formatInline(esc(taskMatch[2]))}</span></li>`,
        );
      } else {
        html.push(`<li>${formatInline(esc(ulMatch[1]))}</li>`);
      }
      continue;
    }

    const olMatch = trimmed.match(/^\d+\.\s+(.+)$/);
    if (olMatch) {
      flushParagraph();
      if (listType !== 'ol') {
        closeList();
        html.push('<ol>');
        listType = 'ol';
      }
      html.push(`<li>${formatInline(esc(olMatch[1]))}</li>`);
      continue;
    }

    closeList();
    paraLines.push(rawLine);
  }

  flushParagraph();
  flushQuote();
  closeList();

  return html.join('');
}
