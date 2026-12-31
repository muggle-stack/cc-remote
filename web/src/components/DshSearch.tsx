import { useEffect, useState } from "react";
import type { DshRead } from "../dsh-api";
import type { DshItem, DshReadResult } from "../protocol";
import "./DshFeatures.css";

const fieldNames: Record<string, string> = {
  title: "标题", prompt: "提问", response: "回答", thinking: "思考", "tool-call": "工具调用",
};

export function DshExcerpt({ item }: { item: DshItem }) {
  const label = fieldNames[String(item.data?.field ?? "")];
  if (!label || !Array.isArray(item.data?.highlights)) return <>{item.detail}</>;
  // DSH supplies UTF-16 offsets, the same units used by String.slice.
  let from = 0;
  const parts = [];
  for (const span of item.data.highlights) {
    if (!Array.isArray(span)) continue;
    const [start, end] = span;
    if (!Number.isInteger(start) || !Number.isInteger(end) || start < from || end <= start || end > item.detail.length) continue;
    parts.push(item.detail.slice(from, start), <mark key={start}>{item.detail.slice(start, end)}</mark>);
    from = end;
  }
  return <><small>{label} · </small>{parts}{item.detail.slice(from)}</>;
}

export default function DshSearch({ query, sid, read, onSelect }: {
  query: string; sid: string; read: DshRead; onSelect: (sid: string, query: string, match?: string) => void;
}) {
  const [result, setResult] = useState<DshReadResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const abort = new AbortController();
    setResult(null); setError(null);
    const timer = setTimeout(() => {
      read(sid, "search", { query: query.trim(), signal: abort.signal }).then(value => {
        if (!abort.signal.aborted) { setResult(value); setError(value.error ?? null); }
      }).catch(err => { if (!abort.signal.aborted) setError(err.message); });
    }, 300);
    return () => { clearTimeout(timer); abort.abort(); };
  }, [query, sid, read, retry]);
  return <section className="dsh-search" aria-label="全文搜索结果">
    <div className="s-group">对话内容</div>
    {result?.items.map(item => <button key={item.id} onClick={() => item.sid && onSelect(item.sid,
        item.data?.field === "title" ? "" : query.trim(), typeof item.data?.match === "string" ? item.data.match : undefined)}>
      <strong>{item.title}</strong><p><DshExcerpt item={item} /></p>
    </button>)}
    {error ? <p role="status">{error}<button onClick={() => setRetry(x => x + 1)}>重试</button></p>
      : !result ? <p role="status">搜索内容中…</p>
      : !result.items.length ? <p>内容中没有匹配</p> : null}
    {result?.has_more && <p>显示前 20 条，请添加关键词缩小范围</p>}
  </section>;
}
