import type { ProcessBlock, TextBlock, ToolBlock } from "./domain/conversation";
import type { Engine, ProcessStatus } from "./protocol";
import { isToolFailure, presentTool } from "./tool-presentation";
import { displayCommand } from "./tool-command";
import { codexWebInfo } from "./tool-details";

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

export function isActivityTodo(tool: ToolBlock) {
  return tool.tool === "todo_write" || tool.tool === "TodoWrite";
}

function isTaskStop(tool: ToolBlock) {
  return tool.tool === "job_kill" || tool.tool === "TaskStop" || tool.tool === "KillShell";
}

// Skip only simple shell setup in the preview. Leave quoting, substitutions
// and compound commands alone, and always retain the original in the detail.
function commandPreview(raw: unknown) {
  const full = displayCommand(raw);
  const preview = full.trimStart().slice(0, 2048)
    .replace(/^set -euo pipefail[ \t]*[;\n]\s*/, "")
    .replace(/^export(?:[ \t]+[A-Za-z_]\w*=[\w./:@+-]+)+[ \t]*[;\n]\s*/, "");
  return firstLine(preview) || firstLine(full);
}

// Codex emits semantic actions for some shell commands. Keep the complete
// command in the disclosure, even when the summary is a path or query.
function codexAction(tool: ToolBlock) {
  if (tool.category === "web_search") {
    const info = codexWebInfo(tool.input, tool.result?.content);
    const title = info.action === "openPage" ? "查看网页" : info.action === "findInPage" ? "页内查找"
      : info.action === "other" ? "浏览网页" : "搜索网页";
    return { title, icon: "globe", summary: firstLine(info.pattern || info.page?.host || info.queries[0] || tool.input.query) };
  }
  if (tool.category !== "command" && tool.tool !== "exec_command") return;
  const { actions, description, command, cmd } = tool.input;
  const first = Array.isArray(actions) ? actions[0] : undefined;
  const path = firstLine(first?.path) || firstLine(first?.name);
  if (tool.tool === "readFile" || first?.type === "read") {
    return { title: "读取文件", icon: "read", summary: path.split(/[\\/]/).at(-1) || "" };
  }
  if (tool.tool === "listFiles" || first?.type === "listFiles") {
    return { title: "列出文件", icon: "folder", summary: path };
  }
  if (tool.tool === "search" || first?.type === "search") {
    return { title: "搜索代码", icon: "research", summary: firstLine(first?.query) || firstLine(tool.input.query) };
  }
  return { title: "终端", icon: "term", summary: firstLine(description) || commandPreview(command ?? cmd) };
}

// ACP uses the tool kind as its name. The detailed fields retain the
// provider's casing, and file_paths can contain more than one location.
export function geminiToolInput(input: ToolBlock["input"]): ToolBlock["input"] {
  return {
    ...input,
    file_path: input.file_path ?? (Array.isArray(input.file_paths) && input.file_paths.length
      ? undefined : input.Path ?? input.AbsolutePath ?? input.TargetFile),
    command: input.CommandLine ?? input.command ?? input.cmd,
    cwd: input.Cwd ?? input.cwd,
    query: input.Query ?? input.query ?? input.pattern,
    include: input.SearchPath ?? input.include,
    url: input.Url ?? input.URL ?? input.url,
    description: input.Prompt ?? input.description ?? input.Role ?? input.toolSummary,
  };
}

function geminiAction(tool: ToolBlock): DshToolPresentation | undefined {
  const input = geminiToolInput(tool.input);
  const path = input.file_path ?? (Array.isArray(input.file_paths) ? input.file_paths[0] : input.path);
  const file = typeof path === "string" ? firstLine(path.split(/[\\/]/).at(-1)) : "";
  const summary = firstLine(input.toolSummary) || firstLine(input.description);
  const title = tool.title !== tool.tool ? firstLine(tool.title) : "";
  const query = firstLine(input.query);
  switch (tool.tool) {
    case "execute": case "run_command": {
      const command = typeof input.command === "string" ? input.command : displayCommand(input.command);
      return { icon: "term", title: "终端", command,
        summary: summary || (title === "run_command" ? "" : title) || commandPreview(command) };
    }
    case "read": case "view_file":
      return { icon: "read", title: "读取文件", summary: file || summary || title };
    case "edit": case "write_to_file": case "replace_file_content":
      return { icon: "code", title: "修改文件", summary: file || summary || title };
    case "list_dir": case "find_by_name":
      return { icon: "folder", title: "查找文件", summary: query || file || summary || title };
    case "search": case "grep_search":
      return { icon: "research", title: "搜索内容", summary: query || summary || title };
    case "fetch": case "search_web":
      return { icon: "globe", title: input.url ? "读取网页" : "搜索网页",
        summary: firstLine(input.url) || query || summary || title };
    case "invoke_subagent":
      return { icon: "spark", title: "派发子代理", summary: firstLine(input.Role) || summary };
    case "schedule":
      return { icon: "clock", title: "定时任务", summary };
    case "think":
      return { icon: "analysis", title: "分析", summary: summary || title };
  }
}

export function dshToolPresentation(tool: ToolBlock, base = presentTool(tool), expanded = false, engine?: Engine): DshToolPresentation {
  if (engine === "antigravity") {
    const action = geminiAction(tool);
    if (action) return action;
  }
  if (engine === "codex") {
    const action = codexAction(tool);
    if (action) {
      const raw = tool.input.command ?? tool.input.cmd;
      const command = tool.category === "web_search" ? undefined : typeof raw === "string" ? raw : displayCommand(raw);
      return { ...action, command, summary: action.summary || firstLine(command) };
    }
  }
  const { input } = tool;
  if (isActivityTodo(tool)) {
    // Use this call's snapshot, never the current turn's latest plan.
    const todos = todoList(input.todos);
    const current = !expanded && todos?.find(item => item.status === "in_progress");
    const progress = todos?.length ? `${todos.filter(item => item.status === "completed").length}/${todos.length} 已完成` : "";
    return { icon: "plan", title: "更新待办", todos,
      summary: current ? `${progress} · ${firstLine(current.text)}` : progress || (todos ? "清空清单" : "") };
  }
  if (isTaskStop(tool)) return { icon: "term", title: "停止后台任务", summary: firstLine(input.reason) };
  if (base.group === "命令") {
    const raw = input.command ?? input.cmd;
    const command = typeof raw === "string" ? raw : displayCommand(raw);
    const title = firstLine(tool.title);
    return { icon: "term", title: tool.tool.toLowerCase() === "bash" ? "Bash" : "运行命令", command,
      summary: firstLine(input.description) || (tool.tool === "Bash" ? title.replace(/^运行 · /, "") : title) || firstLine(command) };
  }
  if (base.group.endsWith("文件") || base.group === "文件变更") {
    const file = base.subtitle.split(/[\\/]/).at(-1);
    if (file) return { icon: base.icon, title: base.group === "文件变更" ? "修改" : base.group.replace(/文件$/, "") || "文件",
      summary: file };
  }
  if (tool.tool === "read_image") {
    return { icon: "read", title: "读取图片", summary: base.subtitle.split(/[\\/]/).at(-1) || "" };
  }
  if (tool.tool === "web_search" || tool.tool === "WebSearch") {
    const query = Array.isArray(input.queries) ? input.queries[0] : input.query;
    return { icon: "globe", title: "搜索网页", summary: firstLine(query) || base.subtitle };
  }
  if (tool.tool === "web_fetch" || tool.tool === "WebFetch") return { icon: "globe", title: "读取网页", summary: firstLine(input.url) };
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

// A rollout can contain both a successful exec wrapper and its native
// web.search extension. Only fold a bare forwarding script whose entire
// query list is present in the adjacent search. Keep mixed scripts visible.
function forwardsWebSearch(tool: ToolBlock, next?: ToolBlock) {
  if (tool.tool !== "shell" || tool.category !== "command" || next?.category !== "web_search"
    || !next.tool_use_id.startsWith("exec-") || !tool.done || !next.done
    || tool.result?.status !== "succeeded" || next.result?.status !== "succeeded"
    || tool.result.truncated || next.result.truncated || isToolFailure(tool) || isToolFailure(next)
    || tool.parent_id !== next.parent_id || !next.result.content) return false;
  const raw = tool.input.command;
  if (typeof raw !== "string" || raw.length > 16384) return false;
  const script = /^const (\w+)\s*=\s*await tools\.web__run\((\{[^;\r\n]+\})\);\s*text\(JSON\.stringify\(\1\)(?:\.slice\(0,\s*\d+\))?\);?$/.exec(raw.trim());
  if (!script || /tools\.|\$\{|[()]/.test(script[2])) return false;
  const { queries } = codexWebInfo(next.input);
  const terms = [...script[2].matchAll(/\bq\s*:\s*(["'`])(.*?)\1/g)].map(match => match[2]);
  return queries.length > 0 && queries.length === terms.length && queries.every((q, i) => terms[i] === q);
}

// Commentary stays in source order. Agent cards, plans, tasks and other
// lifecycle events have their own controls and always break an activity.
export function groupDshActivity(rows: TimelineRow[], engine: Engine = "dsh"): (TimelineRow | DshActivity)[] {
  const groups: (TimelineRow | DshActivity)[] = [];
  for (let row of rows) {
    let key: string;
    if (engine === "codex" && row.kind === "tools" && row.tools.length > 1) {
      const tools = row.tools.filter((tool, i, all) => !forwardsWebSearch(tool, all[i + 1]));
      if (tools.length !== row.tools.length) row = { kind: "tools", tools };
    }
    if (row.kind === "tools") key = `tool:${row.tools[0].tool_use_id}`;
    else if (row.block.kind === "text" && row.block.channel === "thinking") {
      const text = engine === "dsh" ? dshThinkingText(row.block.text) : row.block.text;
      if (!text.trim()) continue;
      key = `thought:${row.block.message_id}`;
    }
    else if (engine === "dsh" && row.block.kind === "process" && isDshContext(row.block)) key = `context:${row.block.item_id}`;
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

export function dshToolRoots(tools: ToolBlock[], engine: Engine = "dsh") {
  // Only DSH uses parent_id for PTC enclosure. Claude links to agent runs.
  if (engine !== "dsh" || !tools.some(tool => tool.parent_id)) return tools;
  const ids = new Set(tools.map(tool => tool.tool_use_id));
  const roots = tools.filter(tool => !tool.parent_id || !ids.has(tool.parent_id));
  // Keep malformed all-cyclic history readable without recursing into it.
  return roots.length ? roots : tools;
}

export function toolSearchQuery(input: ToolBlock["input"], matches?: number) {
  const query = firstLine(input.query);
  if (!query.startsWith("select:")) return query;
  if (matches) return `${matches} 个结果`;
  return query.slice(7).split(",").map(name => name.trim().replace(/^mcp__.+?__/, "")).join("、");
}

function toolAction(tool: ToolBlock, engine: Engine) {
  if (engine === "codex" || engine === "antigravity") {
    const action = engine === "codex" ? codexAction(tool) : geminiAction(tool);
    if (action) return { action: action.title === "终端" ? "运行命令" : action.title, icon: action.icon };
  }
  if ((engine !== "dsh" && tool.tool === "ToolSearch") || (engine === "codex" && tool.tool === "tool_search")) return { action: "查找工具", icon: "search" };
  if (engine !== "dsh" && tool.tool === "Glob") return { action: "查找文件", icon: "folder" };
  if (isActivityTodo(tool)) return { action: "更新计划", icon: "plan" };
  if (tool.tool === "WebSearch") return { action: "搜索网页", icon: "globe" };
  if (tool.tool === "read_image") return { action: "读取图片", icon: "read" };
  if (tool.tool === "web_fetch" || tool.tool === "WebFetch") return { action: "读取网页", icon: "globe" };
  if (isTaskStop(tool)) return { action: engine === "dsh" ? "请求停止后台任务" : "停止后台任务", icon: "term" };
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

export function dshActivitySummary(rows: TimelineRow[], active: boolean, engine: Engine = "dsh", task?: ProcessBlock) {
  const actions = new Map<string, string>();
  let running: (ReturnType<typeof toolAction> & { detail: string }) | undefined;
  let thinking = false;
  let thoughtCount = 0;
  let webSearches = 0;
  let outcome: ProcessStatus | undefined;
  for (const row of rows) {
    if (row.kind === "item") {
      if (row.block.kind === "text" && row.block.channel === "thinking") {
        thoughtCount++;
        thinking ||= active && !row.block.done;
      }
      continue;
    }
    for (const tool of row.tools) {
      const status = dshToolStatus(tool, active);
      if (status && status !== "running" && outcome !== "failed") outcome = status;
    }
    for (const tool of dshToolRoots(row.tools, engine)) {
      const entry = toolAction(tool, engine);
      if (engine === "codex" && tool.category === "web_search" && entry.action === "搜索网页") webSearches++;
      actions.set(entry.action, entry.icon);
      if (active && !tool.done) {
        // Claude supplies titles such as "读取 · /workspace/src/file.ts".
        // Use the compact detail and avoid repeating the verb or full path.
        const text = engine !== "dsh"
          ? tool.tool === "ToolSearch" || tool.tool === "tool_search" ? toolSearchQuery(tool.input)
            : firstLine(tool.input.description) || dshToolPresentation(tool, undefined, false, engine).summary
          : firstLine(tool.input.description) || firstLine(tool.title);
        const repeated = task?.parent_id === tool.tool_use_id && task.command
          && task.command === tool.input.command && task.title.trim() === text;
        running = { ...entry, detail: !repeated && text && text !== entry.action ? ` · ${text.slice(0, 120)}` : "" };
      }
    }
  }
  const labels = [...actions.keys()];
  if (labels.length === 1 && webSearches > 1) labels[0] += ` · ${webSearches} 次`;
  const summary = labels.length > 3 ? `${labels.slice(0, 3).join("、")}等`
    : labels.join(labels.length === 2 ? "并" : "、");
  const label = running ? `正在${running.action}${running.detail}` : thinking ? "正在思考"
    : !summary ? thoughtCount ? "已完成分析" : "上下文注入" : outcome ? summary : `已${summary}`;
  // A new Claude summary can stream after several finished tool calls.
  // In that case the leading icon belongs to the current step.
  const icon = running?.icon ?? (thinking && (engine === "claude" || engine === "antigravity") ? "analysis" : actions.values().next().value)
    ?? (thoughtCount ? "analysis" : "download");
  return { label, icon, busy: !!running || thinking, outcome, thoughtCount };
}
