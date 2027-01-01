import type { DshItem } from "../protocol";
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
