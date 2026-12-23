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

function CodexWebMatches({ result, truncated }: {
  result: Extract<SearchResult, { kind: "codex-web" }>; truncated?: boolean | null;
}) {
  const [showQueries, setShowQueries] = useState(false);
  const [showAll, setShowAll] = useState(false);
  const { links, queries, note } = result;
  const preview = 2;
  return <div className="claude-search-web codex-web">
    {queries.length === 1 && <div>{queries[0]}</div>}
    {queries.length > 1 && <>
      <div className="codex-web-meta">
        <button type="button" aria-expanded={showQueries} onClick={() => setShowQueries(!showQueries)}>
          {queries.length} 个搜索词<Icon name="chev" size={13} />
        </button>
        {!!links.length && <span>{links.length} 条结果</span>}
      </div>
      {showQueries && <ol>{queries.map(query => <li key={query}>{query}</li>)}</ol>}
    </>}
    {(showAll ? links : links.slice(0, preview)).map(({ title, url, host }) =>
      <a key={url} href={url} target="_blank" rel="noopener noreferrer">
        <bdi>{title}</bdi><span>{host}</span>
      </a>)}
    {links.length > preview && <button type="button" aria-expanded={showAll} onClick={() => setShowAll(!showAll)}>
      {showAll ? "收起结果" : `查看其余 ${links.length - preview} 条结果`}<Icon name="chev" size={13} />
    </button>}
    {truncated && <small>仅显示部分结果</small>}
    {note && <div>{note}</div>}
  </div>;
}

export function SearchMatches({ result, truncated }: { result: SearchResult; truncated?: boolean | null }) {
  if (result.kind === "codex-web") return <CodexWebMatches result={result} truncated={truncated} />;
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
