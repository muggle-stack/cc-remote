import type { ProcessBlock, TextBlock, ToolBlock } from "./domain/conversation";
import type { ProcessStatus } from "./protocol";
import { isToolFailure, presentTool } from "./tool-presentation";
import { displayCommand } from "./tool-command";

export function isDshContext(block: ProcessBlock) {
  return block.server === "dsh" && block.tool === "context_injection" && block.processKind === "hook";
}

// A native signature can arrive across several streaming frames.
export function dshThinkingText(raw: string) {
  const text = raw.trimStart();
  if (!text.startsWith("<")) return raw;
  const opening = "<signature>";
  if (opening.startsWith(text)) return "";
  if (!text.startsWith(opening)) return raw;
  const closing = "</signature>";
  const end = text.indexOf(closing, opening.length);
  return end < 0 ? "" : text.slice(end + closing.length).trimStart();
}

function firstLine(value: unknown) {
  if (typeof value !== "string") return "";
  return value.trimStart().slice(0, 240).split(/\r?\n/, 1)[0].trimEnd();
}

export function dshThinkingPreview(text: string, done: boolean) {
  // While streaming, wait for a complete line instead of changing the
  // disclosure on every token. Finished rows use the opening line.
  let preview = done ? firstLine(text) : "";
  if (!done) {
    for (const match of text.matchAll(/(?:^|\n[ \t]*\r?\n)([^\r\n]+)(?=\r?\n)/g)) {
      if (match[1].trim()) preview = firstLine(match[1]);
    }
  }
  return preview.replaceAll("**", "").replace(/^#{1,6}\s+/, "");
}

export interface DshTodo {
  text: string;
  status: "pending" | "in_progress" | "completed";
}

function todoList(raw: unknown): DshTodo[] | undefined {
  if (!Array.isArray(raw)) return;
  const todos: DshTodo[] = [];
  for (const item of raw) {
    const text = item?.content ?? item?.text;
    const status = item?.status;
    if (typeof text !== "string" || !text.trim()
        || !["pending", "in_progress", "completed"].includes(status)) return;
    todos.push({ text, status });
  }
  return todos;
}

interface DshToolPresentation {
  icon: string;
  title: string;
  summary: string;
  command?: string;
  todos?: DshTodo[];
}

export function dshToolPresentation(tool: ToolBlock, base = presentTool(tool), expanded = false): DshToolPresentation {
  const { input } = tool;
  if (tool.tool === "todo_write") {
    // Use this call's snapshot, never the current turn's latest plan.
    const todos = todoList(input.todos);
    const current = !expanded && todos?.find(item => item.status === "in_progress");
    const progress = todos?.length ? `${todos.filter(item => item.status === "completed").length}/${todos.length} 已完成` : "";
    return { icon: "plan", title: "更新待办", todos,
      summary: current ? `${progress} · ${firstLine(current.text)}` : progress || (todos ? "清空清单" : "") };
  }
  if (base.group === "命令") {
    const raw = input.command ?? input.cmd;
    const command = typeof raw === "string" ? raw : displayCommand(raw);
    return { icon: "term", title: tool.tool === "bash" ? "Bash" : "运行命令", command,
      summary: firstLine(input.description) || firstLine(tool.title) || firstLine(command) };
  }
  if (base.group.endsWith("文件") || base.group === "文件变更") {
    const file = base.subtitle.split(/[\\/]/).at(-1);
    if (file) return { icon: base.icon, title: base.group === "文件变更" ? "修改" : base.group.replace(/文件$/, "") || "文件",
      summary: file };
  }
  if (tool.tool === "read_image") {
    return { icon: "read", title: "读取图片", summary: base.subtitle.split(/[\\/]/).at(-1) || "" };
  }
  if (tool.tool === "web_search") {
    const query = Array.isArray(input.queries) ? input.queries[0] : input.query;
    return { icon: "globe", title: "搜索网页", summary: firstLine(query) || base.subtitle };
  }
  if (tool.tool === "web_fetch") return { icon: "globe", title: "读取网页", summary: firstLine(input.url) };
  if (tool.tool === "job_kill") return { icon: "term", title: "停止后台任务", summary: firstLine(input.reason) };
  if (base.group === "搜索") return { icon: base.icon, title: "搜索",
    summary: firstLine(input.pattern) || firstLine(input.query) || base.subtitle };
  return { icon: base.icon, title: base.title, summary: base.subtitle };
}

export type TimelineRow =
  | { kind: "item"; block: TextBlock | ProcessBlock }
  | { kind: "tools"; tools: ToolBlock[] };

interface DshActivity {
  kind: "activity";
  key: string;
  rows: TimelineRow[];
}

// Commentary stays in source order. Agent cards, plans, tasks and other
// lifecycle events have their own controls and always break an activity.
export function groupDshActivity(rows: TimelineRow[]): (TimelineRow | DshActivity)[] {
  const groups: (TimelineRow | DshActivity)[] = [];
  for (const row of rows) {
    let key: string;
    if (row.kind === "tools") key = `tool:${row.tools[0].tool_use_id}`;
    else if (row.block.kind === "text" && row.block.channel === "thinking") {
      if (!dshThinkingText(row.block.text).trim()) continue;
      key = `thought:${row.block.message_id}`;
    }
    else if (row.block.kind === "process" && isDshContext(row.block)) key = `context:${row.block.item_id}`;
    else {
      groups.push(row);
      continue;
    }
    const last = groups.at(-1);
    if (last?.kind === "activity") last.rows.push(row);
    else groups.push({ kind: "activity", key, rows: [row] });
  }
  return groups;
}

export function dshToolRoots(tools: ToolBlock[]) {
  if (!tools.some(tool => tool.parent_id)) return tools;
  const ids = new Set(tools.map(tool => tool.tool_use_id));
  const roots = tools.filter(tool => !tool.parent_id || !ids.has(tool.parent_id));
  // Keep malformed all-cyclic history readable without recursing into it.
  return roots.length ? roots : tools;
}

function toolAction(tool: ToolBlock) {
  if (tool.tool === "todo_write") return { action: "更新计划", icon: "plan" };
  if (tool.tool === "read_image") return { action: "读取图片", icon: "read" };
  if (tool.tool === "web_fetch") return { action: "读取网页", icon: "globe" };
  if (tool.tool === "job_kill") return { action: "停止后台任务", icon: "term" };
  const { group, icon } = presentTool(tool);
  if (group === "命令") return { action: "运行命令", icon: "term" };
  if (group === "搜索") return { action: "搜索代码", icon };
  if (group === "MCP") return { action: "调用 MCP 工具", icon };
  if (group === "网页搜索") return { action: "搜索网页", icon: "globe" };
  if (group === "文件变更") return { action: "修改文件", icon };
  if (group.endsWith("文件")) return { action: group, icon };
  return { action: `调用 ${group}`, icon };
}

export function dshToolStatus(tool: ToolBlock, active: boolean): ProcessStatus | undefined {
  const status = tool.result?.status;
  if (status === "cancelled" || status === "interrupted" || status === "declined") return status;
  if (isToolFailure(tool)) return "failed";
  if (!tool.done && active) return "running";
  return status === "unknown" ? status : undefined;
}

export function dshActivitySummary(rows: TimelineRow[], active: boolean) {
  const actions = new Map<string, string>();
  let running: (ReturnType<typeof toolAction> & { detail: string }) | undefined;
  let thinking = false;
  let hasThought = false;
  let outcome: ProcessStatus | undefined;
  for (const row of rows) {
    if (row.kind === "item") {
      if (row.block.kind === "text") {
        hasThought = true;
        thinking ||= active && !row.block.done;
      }
      continue;
    }
    for (const tool of row.tools) {
      const status = dshToolStatus(tool, active);
      if (status && status !== "running" && outcome !== "failed") outcome = status;
    }
    for (const tool of dshToolRoots(row.tools)) {
      const entry = toolAction(tool);
      actions.set(entry.action, entry.icon);
      if (active && !tool.done) {
        const text = firstLine(tool.input.description) || firstLine(tool.title);
        running = { ...entry, detail: text && text !== entry.action ? ` · ${text.slice(0, 120)}` : "" };
      }
    }
  }
  const labels = [...actions.keys()];
  const summary = labels.length > 3 ? `${labels.slice(0, 3).join("、")}等`
    : labels.join(labels.length === 2 ? "并" : "、");
  const label = running ? `正在${running.action}${running.detail}` : thinking ? "正在思考"
    : !summary ? hasThought ? "已完成分析" : "上下文注入" : outcome ? summary : `已${summary}`;
  return { label, icon: running?.icon ?? actions.values().next().value ?? (hasThought ? "analysis" : "download"),
    busy: !!running || thinking, outcome };
}
