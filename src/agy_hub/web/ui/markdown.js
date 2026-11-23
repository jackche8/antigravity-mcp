/**
 * Pure HTML escaping and safe lightweight Markdown renderer.
 * No network calls, no external dependencies, safe against script injection.
 */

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

function formatInline(escapedText) {
  const inlineCodeSlots = [];
  let text = escapedText.replace(/`([^`\n]+)`/g, (_match, code) => {
    const idx = inlineCodeSlots.length;
    inlineCodeSlots.push(`<code>${code}</code>`);
    return `\u0000IC${idx}\u0000`;
  });

  // Safe links [label](https://...) — stash before bold/italic so '*' in URLs cannot be mangled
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

  // Bold (**text**) and italic (*text*)
  text = text.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  text = text.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');

  text = text.replace(/\u0000LK(\d+)\u0000/g, (_m, idx) => linkSlots[Number(idx)] ?? '');
  return text.replace(/\u0000IC(\d+)\u0000/g, (_m, idx) => inlineCodeSlots[Number(idx)] ?? '');
}

export function renderMarkdown(markdown) {
  if (!markdown) return '';
  const normalized = String(markdown).replace(/\r\n?/g, '\n');

  const codeBlocks = [];
  const withCodePlaceholders = normalized.replace(
    /```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g,
    (_match, lang, code) => {
      const idx = codeBlocks.length;
      const langAttr = lang ? ` data-lang="${esc(lang)}"` : '';
      codeBlocks.push(`<pre${langAttr}><code>${esc(code.replace(/\n$/, ''))}</code></pre>`);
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
    html.push(`<blockquote><p>${quoteLines.map((l) => formatInline(esc(l))).join('<br />')}</p></blockquote>`);
    quoteLines = [];
  };

  const closeList = () => {
    if (!listType) return;
    html.push(`</${listType}>`);
    listType = null;
  };

  for (const rawLine of lines) {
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

    const headingMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (headingMatch) {
      flushParagraph();
      flushQuote();
      closeList();
      const level = headingMatch[1].length;
      html.push(`<h${level}>${formatInline(esc(headingMatch[2]))}</h${level}>`);
      continue;
    }

    if (trimmed.startsWith('> ')) {
      flushParagraph();
      closeList();
      quoteLines.push(trimmed.slice(2));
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
      html.push(`<li>${formatInline(esc(ulMatch[1]))}</li>`);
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
