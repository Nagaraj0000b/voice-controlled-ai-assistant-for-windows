/**
 * Zero-dependency, XSS-safe Markdown renderer for Chat and Deep Think output cards.
 * Supports headings, nested bullet/numbered lists, fenced code blocks with copy,
 * inline bold/italic/code/links, blockquotes, tables, and subtle dividers.
 */

import { Check, Copy } from 'lucide-react';
import { Fragment, useState, type ReactNode } from 'react';

function renderInline(text: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  const tokenRe = /(`[^`]+`|\*\*[^*]+\*\*|__[^_]+__|\*[^*\n]+\*|\[[^\]]+\]\(https?:\/\/[^)\s]+\))/g;
  let lastIdx = 0;
  let match: RegExpExecArray | null;
  let key = 0;

  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIdx) {
      nodes.push(text.slice(lastIdx, match.index));
    }
    const tok = match[0];
    if (tok.startsWith('`') && tok.endsWith('`')) {
      nodes.push(
        <code
          key={key++}
          className="rounded bg-white/[0.08] px-1 py-0.5 font-mono text-[11px] text-zinc-100"
        >
          {tok.slice(1, -1)}
        </code>
      );
    } else if ((tok.startsWith('**') && tok.endsWith('**')) || (tok.startsWith('__') && tok.endsWith('__'))) {
      nodes.push(
        <strong key={key++} className="font-semibold text-zinc-50">
          {tok.slice(2, -2)}
        </strong>
      );
    } else if (tok.startsWith('*') && tok.endsWith('*')) {
      nodes.push(
        <em key={key++} className="italic text-zinc-200">
          {tok.slice(1, -1)}
        </em>
      );
    } else if (tok.startsWith('[')) {
      const linkMatch = /^\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)$/.exec(tok);
      if (linkMatch) {
        nodes.push(
          <a
            key={key++}
            href={linkMatch[2]}
            target="_blank"
            rel="noreferrer"
            className="text-sky-400 underline decoration-sky-400/40 underline-offset-2 hover:text-sky-300"
          >
            {linkMatch[1]}
          </a>
        );
      } else {
        nodes.push(tok);
      }
    }
    lastIdx = match.index + tok.length;
  }

  if (lastIdx < text.length) {
    nodes.push(text.slice(lastIdx));
  }
  return nodes;
}

function CodeBlock({ lang, code }: { lang: string; code: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="my-2 overflow-hidden rounded-lg border border-white/[0.08] bg-[#0d0f13]">
      <div className="flex items-center justify-between border-b border-white/[0.06] px-2.5 py-1">
        <span className="font-mono text-[10px] text-zinc-500">{lang || 'text'}</span>
        <button
          type="button"
          onClick={() => {
            void navigator.clipboard?.writeText(code).then(() => {
              setCopied(true);
              window.setTimeout(() => setCopied(false), 1500);
            });
          }}
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] text-zinc-400 hover:bg-white/[0.06] hover:text-zinc-100"
        >
          {copied ? <Check className="h-3 w-3 text-emerald-400" /> : <Copy className="h-3 w-3" />}
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
      <pre className="overflow-x-auto p-2.5 font-mono text-[11px] leading-relaxed text-zinc-200 select-text">
        <code>{code}</code>
      </pre>
    </div>
  );
}

function isTableSeparator(line: string): boolean {
  return /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
}

function splitTableRow(line: string): string[] {
  return line
    .trim()
    .replace(/^\|/, '')
    .replace(/\|$/, '')
    .split('|')
    .map((c) => c.trim());
}

export function MarkdownContent({ text }: { text: string }) {
  const lines = text.replace(/\r\n/g, '\n').split('\n');
  const blocks: ReactNode[] = [];
  let i = 0;
  let blockKey = 0;

  while (i < lines.length) {
    const raw = lines[i];
    const trimmed = raw.trim();

    if (!trimmed) {
      i++;
      continue;
    }

    // Fenced code block
    const fenceMatch = /^```([a-zA-Z0-9_+-]*)\s*$/.exec(trimmed);
    if (fenceMatch) {
      const lang = fenceMatch[1] ?? '';
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !/^```\s*$/.test(lines[i].trim())) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      blocks.push(<CodeBlock key={blockKey++} lang={lang} code={codeLines.join('\n')} />);
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      blocks.push(<hr key={blockKey++} className="my-2.5 border-white/[0.08]" />);
      i++;
      continue;
    }

    // Headings (# .. ####)
    const headingMatch = /^(#{1,4})\s+(.+)$/.exec(trimmed);
    if (headingMatch) {
      const level = headingMatch[1].length;
      const cleanTitle = headingMatch[2].replace(/^\*\*(.+)\*\*$/, '$1').trim();
      const cls =
        level === 1
          ? 'mt-3 mb-1.5 text-[15px] font-semibold text-zinc-50'
          : level === 2
            ? 'mt-3 mb-1 text-[14px] font-semibold text-zinc-50'
            : level === 3
              ? 'mt-2.5 mb-1 text-[13px] font-semibold text-zinc-100'
              : 'mt-2 mb-0.5 text-[12px] font-semibold text-zinc-200';
      blocks.push(
        <div key={blockKey++} className={cls}>
          {renderInline(cleanTitle)}
        </div>
      );
      i++;
      continue;
    }

    // Markdown table
    if (trimmed.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(lines[i]);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim().includes('|') && lines[i].trim() !== '') {
        rows.push(splitTableRow(lines[i]));
        i++;
      }
      blocks.push(
        <div key={blockKey++} className="my-2 overflow-x-auto rounded-lg border border-white/[0.08]">
          <table className="w-full border-collapse text-left text-[11px]">
            <thead className="bg-white/[0.04] text-zinc-200">
              <tr>
                {headers.map((h, hi) => (
                  <th key={hi} className="border-b border-white/[0.08] px-2.5 py-1.5 font-semibold">
                    {renderInline(h)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-white/[0.06] text-zinc-300">
              {rows.map((r, ri) => (
                <tr key={ri}>
                  {headers.map((_, ci) => (
                    <td key={ci} className="px-2.5 py-1.5 align-top">
                      {renderInline(r[ci] ?? '')}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
      continue;
    }

    // Blockquote
    if (trimmed.startsWith('>')) {
      const quoteLines: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith('>')) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ''));
        i++;
      }
      blocks.push(
        <blockquote
          key={blockKey++}
          className="my-2 border-l-2 border-white/20 pl-3 text-zinc-300"
        >
          {quoteLines.map((ql, qi) => (
            <p key={qi} className="leading-relaxed">
              {renderInline(ql)}
            </p>
          ))}
        </blockquote>
      );
      continue;
    }

    // Unordered or ordered list (with indentation support)
    if (/^(\s*)([-*•]|\d+\.)\s+/.test(raw)) {
      const items: Array<{ indent: number; ordered: boolean; marker: string; content: string }> = [];
      while (i < lines.length) {
        const lm = /^(\s*)([-*•]|(\d+)\.)\s+(.+)$/.exec(lines[i]);
        if (!lm) break;
        items.push({
          indent: lm[1].length,
          ordered: Boolean(lm[3]),
          marker: lm[3] ? `${lm[3]}.` : '•',
          content: lm[4].trim(),
        });
        i++;
      }
      blocks.push(
        <ul key={blockKey++} className="my-1.5 space-y-1">
          {items.map((item, idx) => (
            <li
              key={idx}
              style={{ paddingLeft: `${Math.min(3, Math.floor(item.indent / 2)) * 14}px` }}
              className="flex items-start gap-2 leading-relaxed text-zinc-200"
            >
              <span className="mt-0.5 shrink-0 font-mono text-[11px] text-zinc-500">
                {item.marker}
              </span>
              <span className="min-w-0 flex-1">{renderInline(item.content)}</span>
            </li>
          ))}
        </ul>
      );
      continue;
    }

    // Paragraph (collect consecutive plain lines)
    const paraLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() !== '' &&
      !/^```/.test(lines[i].trim()) &&
      !/^#{1,4}\s+/.test(lines[i].trim()) &&
      !/^(-{3,}|\*{3,}|_{3,})$/.test(lines[i].trim()) &&
      !/^(\s*)([-*•]|\d+\.)\s+/.test(lines[i]) &&
      !lines[i].trim().startsWith('>')
    ) {
      paraLines.push(lines[i].trim());
      i++;
    }
    blocks.push(
      <p key={blockKey++} className="my-1.5 leading-relaxed text-zinc-200">
        {paraLines.map((pl, pi) => (
          <Fragment key={pi}>
            {pi > 0 && ' '}
            {renderInline(pl)}
          </Fragment>
        ))}
      </p>
    );
  }

  return <div className="space-y-0.5 select-text text-[12px]">{blocks}</div>;
}
