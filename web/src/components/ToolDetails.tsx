import { useMemo, useState } from "react";
import { Icon } from "../icons";
import { readableToolInput, readableToolOutput, type SearchResult } from "../tool-details";

export function RawToolData({ label, value, iconOnly }: { label: string; value: unknown; iconOnly?: boolean }) {
  const [open, setOpen] = useState(false);
  return <details className="tool-raw" data-icon-only={iconOnly} onToggle={(event) => setOpen(event.currentTarget.open)}>
    {iconOnly
      ? <summary title={label} aria-label={label}><Icon name="code" size={16} /></summary>
      : <summary>{label}</summary>}
    {open && <pre className="tool-pre">{typeof value === "string"
      ? value : JSON.stringify(value, null, 2)}</pre>}
  </details>;
}

export function ToolInput({ input, omit = [], showRaw = true }: {
  input: Record<string, unknown>; omit?: string[]; showRaw?: boolean;
}) {
  return <>
    {readableToolInput(input, omit).map(({ label, text }) => <div key={label}>
      <div className="tool-lbl">{label}</div>
      <pre className="tool-pre">{text}</pre>
    </div>)}
    {showRaw && <RawToolData label="原始参数" value={input} />}
  </>;
}

function ToolSearchMatches({ names }: { names: string[] }) {
  if (!names.length) return <div className="tool-progress">没有匹配的工具</div>;
  return <ul className="claude-tool-matches" aria-label="匹配的工具" role="list">
    {names.map(id => {
      const parts = /^mcp__(.+?)__(.+)$/.exec(id);
      return <li key={id} title={id}>
        <Icon name="code" size={15} />
        <code>{parts?.[2] ?? id}</code>
        {parts && <span>{parts[1]}</span>}
      </li>;
    })}
  </ul>;
}

function highlightMatch(text: string, query: string) {
  // Grep accepts arbitrary regular expressions. Highlight literal occurrences
  // only, without executing the model's pattern in the browser.
  if (!query) return text;
  const parts = [];
  let pos = 0;
  for (let i = 0; i < 16; i++) {
    const at = text.indexOf(query, pos);
    if (at < 0) break;
    parts.push(text.slice(pos, at), <mark key={at}>{query}</mark>);
    pos = at + query.length;
  }
  return [...parts, text.slice(pos)];
}

export function SearchMatches({ result }: { result: SearchResult }) {
  if (result.kind === "tools") return <ToolSearchMatches names={result.names} />;
  if (result.kind === "files") return <ul className="claude-search-files" role="list" aria-label="匹配的文件">
    {result.paths.map((path, i) => {
      const split = Math.max(path.lastIndexOf("/"), path.lastIndexOf("\\")) + 1;
      return <li key={i}><Icon name="read" size={15} />
        <span><span className="search-directory">{path.slice(0, split)}</span>{path.slice(split)}</span>
      </li>;
    })}
  </ul>;
  if (result.kind === "web") return <div className="claude-search-web">
    {result.links.map(({ title, url, host }, i) =>
      <a key={i} href={url} target="_blank" rel="noopener noreferrer">{title}<span>{host}</span></a>)}
    {result.note && <div>{result.note}</div>}
  </div>;
  return <div className="claude-search-code">
    {result.files.map(({ path, hits }, i) => <div key={i}>
      <div className="search-hit-path"><span>{path}</span><small>{hits.length} 处匹配</small></div>
      <pre>{hits.map(({ line, text }, j) =>
        <span className="search-hit" key={j}><span>{line}</span><code>{highlightMatch(text, result.query)}</code></span>)}</pre>
    </div>)}
  </div>;
}

export function ToolOutput({ output, truncated, label = "输出" }: {
  output: string; truncated?: boolean | null; label?: string;
}) {
  const projection = useMemo(() => readableToolOutput(output), [output]);
  return <>
    <div className="tool-lbl">{label}</div>
    <pre className="tool-pre">{projection.text}{truncated ? "\n…（输出已截断）" : ""}</pre>
    {projection.unwrapped && <RawToolData label="原始结果" value={output} />}
  </>;
}
