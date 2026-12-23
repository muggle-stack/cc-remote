import { displayCommand } from "./tool-command.ts";
export { displayCommand } from "./tool-command.ts";
import { filePathsFromInput } from "./file-changes.ts";

type Input = Record<string, unknown>;

export interface ToolInputField { label: string; text: string }

export function readableToolInput(input: Input, omit: string[] = []): ToolInputField[] {
  const fields: ToolInputField[] = [];
  const add = (label: string, keys: string[], transform?: (value: unknown) => string) => {
    for (const key of keys) {
      if (omit.includes(key)) continue;
      const raw = input[key];
      const text = transform ? transform(raw) : typeof raw === "string" ? raw : "";
      if (text.trim()) { fields.push({ label, text }); break; }
    }
  };
  add("命令", ["command", "cmd"], displayCommand);
  add("工作目录", ["cwd", "workdir"]);
  add("文件", ["file_path", "path", "file_paths"], (raw) =>
    typeof raw === "string" ? raw : Array.isArray(raw)
      && raw.every((item) => typeof item === "string") ? raw.join("\n") : "");
  if (!fields.some((field) => field.label === "文件") && !omit.includes("changes")) {
    const paths = filePathsFromInput(input);
    if (paths.length) fields.push({ label: "文件", text: paths.join("\n") });
  }
  add("搜索内容", ["pattern", "query", "search_term"]);
  add("搜索范围", ["glob", "include"]);
  add("地址", ["url"]);
  add("说明", ["description"]);
  return fields;
}

const record = (value: unknown): value is Input =>
  !!value && typeof value === "object" && !Array.isArray(value);

// Claude history can contain JSON or the wrapper's bounded_text rendering
// (one unquoted dictionary per line). Never extract names from mixed output.
export function toolReferences(text: string): string[] | null {
  if (!text || text.length > 64 * 1024) return null;
  const names = new Set<string>();
  const rows = text.trim().split(/\r?\n/, 65);
  if (rows.length <= 64 && rows.every(line => {
    const match = /^\{type: tool_reference, tool_name: ([\w.-]+)\}$/.exec(line.trim());
    if (!match) return false;
    names.add(match[1]);
    return true;
  })) return [...names];
  try {
    const data: unknown = JSON.parse(text);
    const items = Array.isArray(data) ? data : [data];
    if (items.length > 64) return null;
    names.clear();
    for (const item of items) {
      if (!record(item) || item.type !== "tool_reference" || Object.keys(item).length !== 2
        || typeof item.tool_name !== "string" || !/^[\w.-]+$/.test(item.tool_name)) return null;
      names.add(item.tool_name);
    }
    return [...names];
  } catch { return null; }
}

type CodeHit = { line: string; text: string };
type WebHit = { title: string; url: string; host: string };
type WebMatches = { kind: "web"; links: WebHit[]; note: string };
type CodexWeb = { action: "search" | "openPage" | "findInPage" | "other"; queries: string[];
  page?: WebHit; pattern?: string };
export type SearchResult =
  | { kind: "tools"; names: string[] }
  | { kind: "code"; files: { path: string; hits: CodeHit[] }[]; query: string }
  | { kind: "files"; paths: string[] }
  | WebMatches
  | (CodexWeb & { kind: "codex-web"; links: WebHit[]; note: string });

function webHit(url: unknown, title?: string): WebHit | undefined {
  if (typeof url !== "string" || !/^https?:\/\/[^\s\\\p{Cc}]+$/iu.test(url)) return;
  try {
    const { host, username, password } = new URL(url);
    if (host && !username && !password) return { title: title || host, url, host };
  } catch { /* Leave malformed links inert. */ }
}

// The outer query is often an abbreviated composite ending in "...".
export function codexWebInfo(input: Input, legacyOutput?: string): CodexWeb {
  if (!input.query && input.action == null && legacyOutput?.startsWith("{query: ")
    && legacyOutput.length <= 64 * 1024) {
    const late = legacyWebEcho(input, legacyOutput.trim());
    if (late) return late;
  }
  const action = record(input.action) ? input.action : {};
  if (action.type === "openPage" || action.type === "findInPage") {
    return { action: action.type, queries: [], page: webHit(action.url),
      pattern: typeof action.pattern === "string" ? action.pattern.trim() : undefined };
  }
  const queries = Array.isArray(action.queries) ? action.queries.slice(0, 64)
    .flatMap(q => typeof q === "string" && q.trim() ? [q.trim()] : []) : [];
  const fallback = [action.query, input.query].find((q): q is string => typeof q === "string" && !!q.trim());
  return { action: action.type === "other" ? "other" : "search",
    queries: queries.length ? [...new Set(queries)] : fallback ? [fallback.trim()] : [] };
}

// Older Wrappers echo the action instead of returning links. Only handle a
// complete echo; diagnostics or unrelated program output must remain visible.
function legacyWebEcho(input: Input, text: string): CodexWeb | undefined {
  const { query, action } = input;
  if (query != null && typeof query !== "string") return;
  const echo: string[] = [];
  if (record(action)) {
    if (action.type != null && (typeof action.type !== "string"
      || !["search", "openPage", "findInPage", "other"].includes(action.type))) return;
    for (const [key, value] of Object.entries(action)) {
      if (key === "queries" && Array.isArray(value)) {
        if (value.length > 64 || !value.every(v => typeof v === "string")) return;
      } else if (!["query", "type", "url", "pattern", "queries"].includes(key)
        || (value != null && typeof value !== "string")) return;
      echo.push(key + ": " + (Array.isArray(value) ? value.join("\n") : value ?? ""));
    }
  }
  const source = action == null ? "" : "{" + echo.join(", ") + "}";
  if (text === "{query: " + (query ?? "") + ", action: " + source + "}") return codexWebInfo(input);
  if (query || action != null) return;
  // A late completion from a pre-update Wrapper had no matching tool input.
  const match = /^\{query: [^{}\r\n]*, action: \{type: search, query: [^{}\r\n]*, queries: ([^{}]+)\}\}$/u.exec(text);
  if (match) return codexWebInfo({ action: { queries: match[1].split("\n") } });
}

function codexWebResult(input: Input, text: string): SearchResult | null {
  if (text.length > 64 * 1024) return null;
  const hits = text ? webHits(text, input.query) : null;
  const info = !text || hits ? codexWebInfo(input) : legacyWebEcho(input, text);
  if (!info) return null;
  const links = [...new Map(hits?.links.map(link => [link.url, link])).values()];
  if (info.page && !links.some(link => link.url === info.page?.url)) links.unshift(info.page);
  if (!links.length && !info.queries.length && !info.pattern) return null;
  return { kind: "codex-web", ...info, links, note: hits?.note || (!links.length && info.pattern) || "" };
}

/** Interpret a shell result only when its single native action supports
 * the whole output. Mixed pipelines, failures and truncation stay verbatim. */
export function codexSearchResult(tool: string, category: string | undefined, input: Input, text: string) {
  if (category === "command") {
    const actions = input.actions;
    if (!Array.isArray(actions) || actions.length !== 1 || !record(actions[0])) return null;
    const action = actions[0];
    if (action.type === "search") return compactSearchResult("Grep", { pattern: action.query }, text);
    if (action.type === "listFiles") return compactSearchResult("Glob", {}, text);
    return null;
  }
  if (category === "web_search") return codexWebResult(input, text);
  return compactSearchResult(tool === "tool_search" ? "ToolSearch" : tool, input, text);
}

export function geminiSearchResult(tool: string, input: Input, text: string) {
  const query = input.Query ?? input.query ?? input.pattern;
  if (tool === "fetch" || tool === "search_web") return compactSearchResult("WebSearch", { query }, text);
  if (tool === "find_by_name" || tool === "list_dir") return compactSearchResult("Glob", {}, text);
  if (tool === "search" || tool === "grep_search") return compactSearchResult("Grep", { pattern: query }, text);
  return null;
}

// The tool identity, not the query (or a match inside a source file),
// decides the format. Only replace the ordinary output if all rows fit.
export function compactSearchResult(tool: string, input: Input, text: string): SearchResult | null {
  if (!text || text.length > 64 * 1024) return null;
  if (tool === "ToolSearch") {
    const names = toolReferences(text);
    return names ? { kind: "tools", names } : null;
  }
  if (tool === "WebSearch") return webHits(text, input.query);
  if (tool !== "Glob" && tool !== "Grep") return null;
  const rows = text.split(/\r?\n/, 129);
  if (rows.length > 128) return null;
  if (tool === "Glob") {
    const path = /^(?:[A-Za-z]:)?[^<>:"|?*\p{Cc}{}[\]]+$/u;
    return rows.every(row => path.test(row) && !/[\\/]$/.test(row)
      && (/[\\/]/.test(row) || /\.\w+$/.test(row))) ? { kind: "files", paths: rows } : null;
  }
  if (input.output_mode != null && input.output_mode !== "content") return null;
  const files: { path: string; hits: CodeHit[] }[] = [];
  for (const row of rows) {
    const hit = /^((?:[A-Za-z]:)?[^:\r\n]+):([1-9]\d*):(.*)$/.exec(row);
    if (!hit) return null;
    const [, path, line, content] = hit;
    if (files.at(-1)?.path !== path) files.push({ path, hits: [] });
    files.at(-1)!.hits.push({ line, text: content });
  }
  return { kind: "code", files, query: typeof input.pattern === "string" ? input.pattern : "" };
}

function webHits(text: string, query: unknown): WebMatches | null {
  const heading = typeof query === "string" ? 'Web search results for query: "' + query + '"' : "";
  const body = heading && text.startsWith(heading) ? text.slice(heading.length).trimStart() : text;
  const prefixed = /^Links:\s*(\[.*\])(?:\r?\n([\s\S]*))?$/.exec(body);
  try {
    const rows: unknown = JSON.parse(prefixed?.[1] ?? body);
    if (!Array.isArray(rows) || !rows.length || rows.length > 64) return null;
    const links: WebHit[] = [];
    for (const row of rows) {
      if (!record(row) || Object.keys(row).length !== 2 || typeof row.title !== "string"
          || !row.title.trim() || typeof row.url !== "string" || !/^https?:\/\/[^\s]+$/i.test(row.url)) return null;
      const link = webHit(row.url, row.title);
      if (!link) return null;
      links.push(link);
    }
    return { kind: "web", links, note: prefixed?.[2]?.trim() ?? "" };
  } catch { return null; }
}

/** Unwrap known transport envelopes only. Arbitrary program JSON stays data. */
function unwrap(value: unknown, depth = 0): string | null {
  if (depth > 6) return null;
  if (Array.isArray(value)) {
    if (!value.length || value.length > 64) return null;
    const texts = value.map((item) => unwrap(item, depth + 1));
    return texts.every((text) => text !== null) ? texts.join("\n\n") : null;
  }
  if (!record(value)) return null;
  if (value.status === "fulfilled" && "value" in value) {
    return unwrap(value.value, depth + 1);
  }
  if (value.status === "rejected" && "reason" in value) {
    return `工具执行失败\n${typeof value.reason === "string"
      ? value.reason : JSON.stringify(value.reason, null, 2)}`;
  }
  if (value.type === "text" && typeof value.text === "string") {
    return unwrapString(value.text, depth + 1);
  }
  if (Array.isArray(value.content) && value.content.length > 0
      && value.content.every((item) => record(item) && item.type === "text")) {
    const text = unwrap(value.content, depth + 1);
    return text === null ? null : value.isError === true ? `工具执行失败\n${text}` : text;
  }
  if (typeof value.output === "string" && (
    typeof value.chunk_id === "string" || typeof value.wall_time_seconds === "number"
    || typeof value.exit_code === "number" || typeof value.session_id === "number"
  )) {
    const text = unwrapString(value.output, depth + 1);
    const failed = typeof value.exit_code === "number" && value.exit_code !== 0;
    return failed ? `${text}\n退出码：${value.exit_code}`.trim()
      : text || (value.session_id != null ? "命令仍在运行，等待输出。" : "命令执行完成，没有文本输出。");
  }
  return null;
}

function unwrapString(text: string, depth: number): string {
  if (depth > 6) return text;
  try { return unwrap(JSON.parse(text), depth + 1) ?? text; }
  catch { return text; }
}

export function readableToolOutput(output: string): { text: string; unwrapped: boolean } {
  // Large native outputs already have transport bounds; do not repeatedly
  // allocate/reparse a multi-megabyte result while streaming.
  if (output.length > 512 * 1024) return { text: output, unwrapped: false };
  try {
    const parsed: unknown = JSON.parse(output);
    const text = unwrap(parsed);
    return text === null
      ? { text: JSON.stringify(parsed, null, 2), unwrapped: false }
      : { text, unwrapped: true };
  } catch {
    const lines = output.trim().split("\n");
    if (lines.length > 1 && lines.length <= 64) {
      try {
        const text = unwrap(lines.map((line) => JSON.parse(line)));
        if (text !== null) return { text, unwrapped: true };
      } catch { /* Ordinary terminal output stays byte-for-byte readable. */ }
    }
    return { text: output, unwrapped: false };
  }
}
