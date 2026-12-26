// Safe, lightweight Markdown & inline-markup renderer (zero HTML injection)

export function esc(s) {
  return String(s ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function safeUrl(raw) {
  const u = String(raw || "").trim();
  if (/^https?:\/\//i.test(u) || u.startsWith("/")) return esc(u);
  return "";
}

export function renderInlineMarkdown(raw) {
  let txt = String(raw ?? "");
  const codeTokens = [];
  txt = txt.replace(/`([^`\n]+?)`/g, (_, code) => {
    const idx = codeTokens.length;
    codeTokens.push(`<code class="md-code">${esc(code)}</code>`);
    return `\u0000CODE${idx}\u0000`;
  });

  const linkTokens = [];
  txt = txt.replace(/\[([^\]]{1,120})\]\(([^)\s]+)\)/g, (_, label, url) => {
    const safe = safeUrl(url);
    if (!safe) return `${label} (${url})`;
    const idx = linkTokens.length;
    linkTokens.push(
      `<a class="md-link" href="${safe}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>`
    );
    return `\u0000LINK${idx}\u0000`;
  });

  txt = esc(txt);
  // Bold & italic (after HTML escaping so injected HTML cannot execute)
  txt = txt.replace(/\*\*([^*\n]+?)\*\*/g, "<strong>$1</strong>");
  txt = txt.replace(/__([^_\n]+?)__/g, "<strong>$1</strong>");
  txt = txt.replace(/(^|[^\w*])\*([^*\n]+?)\*(?!\*)/g, "$1<em>$2</em>");
  txt = txt.replace(/~~([^~\n]+?)~~/g, "<del>$1</del>");
  // Bare URLs (only when not already tokenized)
  txt = txt.replace(/(^|[\s(>])(https?:\/\/[^\s<)]+)/g, (_, pre, url) => {
    const clean = url.replace(/[.,;!?)]+$/, "");
    const tail = url.slice(clean.length);
    return `${pre}<a class="md-link" href="${clean}" target="_blank" rel="noopener noreferrer">${clean}</a>${tail}`;
  });

  txt = txt.replace(/\u0000LINK(\d+)\u0000/g, (_, i) => linkTokens[Number(i)] || "");
  txt = txt.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeTokens[Number(i)] || "");
  return txt;
}

function isTableDivider(line) {
  return /^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{0,}:?\s*\|?\s*$/.test(line);
}

function splitTableRow(line) {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|")) s = s.slice(0, -1);
  return s.split("|").map((c) => c.trim());
}

export function renderMarkdown(raw) {
  const norm = String(raw ?? "").replace(/\r\n?/g, "\n").trim();
  if (!norm) return `<p class="md-empty">暂无内容</p>`;

  const lines = norm.split("\n");
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i += 1;
      continue;
    }

    // Fenced code block
    const fence = trimmed.match(/^```([A-Za-z0-9_+-]*)\s*$/);
    if (fence) {
      const lang = fence[1] || "";
      const buf = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        buf.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      out.push(
        `<pre class="md-pre">${lang ? `<span class="md-lang">${esc(lang)}</span>` : ""}<code>${esc(buf.join("\n"))}</code></pre>`
      );
      continue;
    }

    // Horizontal rule
    if (/^(?:---+|\*\*\*+|___+)\s*$/.test(trimmed)) {
      out.push(`<hr class="md-hr" />`);
      i += 1;
      continue;
    }

    // Headings
    const hm = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hm) {
      const lvl = hm[1].length;
      out.push(`<h${lvl} class="md-h${lvl}">${renderInlineMarkdown(hm[2])}</h${lvl}>`);
      i += 1;
      continue;
    }

    // Table
    if (trimmed.includes("|") && i + 1 < lines.length && isTableDivider(lines[i + 1])) {
      const headers = splitTableRow(lines[i]);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim().includes("|") && lines[i].trim() !== "") {
        bodyRows.push(splitTableRow(lines[i]));
        i += 1;
      }
      const th = headers.map((h) => `<th>${renderInlineMarkdown(h)}</th>`).join("");
      const trs = bodyRows
        .map((r) => `<tr>${headers.map((_, ci) => `<td>${renderInlineMarkdown(r[ci] ?? "")}</td>`).join("")}</tr>`)
        .join("");
      out.push(`<div class="md-table-wrap"><table class="md-table"><thead><tr>${th}</tr></thead><tbody>${trs}</tbody></table></div>`);
      continue;
    }

    // Blockquote
    if (trimmed.startsWith(">")) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith(">")) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ""));
        i += 1;
      }
      out.push(`<blockquote class="md-quote">${qLines.map(renderInlineMarkdown).join("<br/>")}</blockquote>`);
      continue;
    }

    // Unordered list
    if (/^[-*+]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        const itemTxt = lines[i].replace(/^\s*[-*+]\s+/, "");
        const chk = itemTxt.match(/^\[( |x|X)\]\s+(.*)$/);
        if (chk) {
          const done = chk[1].toLowerCase() === "x";
          items.push(`<li class="md-task"><input type="checkbox" disabled ${done ? "checked" : ""} /> <span>${renderInlineMarkdown(chk[2])}</span></li>`);
        } else {
          items.push(`<li>${renderInlineMarkdown(itemTxt)}</li>`);
        }
        i += 1;
      }
      out.push(`<ul class="md-ul">${items.join("")}</ul>`);
      continue;
    }

    // Ordered list
    if (/^\d+\.\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${renderInlineMarkdown(lines[i].replace(/^\s*\d+\.\s+/, ""))}</li>`);
        i += 1;
      }
      out.push(`<ol class="md-ol">${items.join("")}</ol>`);
      continue;
    }

    // Paragraph (gather contiguous non-special lines)
    const pLines = [];
    while (i < lines.length) {
      const t = lines[i].trim();
      if (
        !t ||
        /^#{1,4}\s+/.test(t) ||
        t.startsWith("```") ||
        t.startsWith(">") ||
        /^[-*+]\s+/.test(t) ||
        /^\d+\.\s+/.test(t) ||
        /^(?:---+|\*\*\*+|___+)\s*$/.test(t)
      ) {
        break;
      }
      pLines.push(renderInlineMarkdown(lines[i].trimEnd()));
      i += 1;
    }
    if (pLines.length) {
      out.push(`<p class="md-p">${pLines.join("<br/>")}</p>`);
    }
  }

  return out.join("");
}
