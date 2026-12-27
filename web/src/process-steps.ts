import type { ToolBlock } from "./domain/conversation";
import type { Engine } from "./protocol";
import { geminiToolInput, toolAction, type TimelineRow } from "./dsh-activity";
import { displayCommand, parseSimpleCommand } from "./tool-command";

function commandLabel(command: string, description: string) {
  const simple = parseSimpleCommand(command);
  if (!simple) return;
  const { verb, args, words } = simple;
  if (verb.startsWith("python")) return { icon: "term", title: verb, summary: description };
  if (verb === "git status") return { icon: "term", title: "查看工作区状态", summary: "git" };
  if (verb === "grep" || verb === "rg") {
    // Flags such as "-n -C 5" aren't search terms. Unknown options fall
    // back to the supplied description instead of guessing their operands.
    const rest = args.replace(/^(?:(?:-[ABCm]\s*\d+|-[inHhFrRwsvxlEoPe]+|--(?:hidden|fixed-strings|ignore-case)|--)\s+)+/, "");
    const query = /^(?:"([^"]+)"|'([^']+)'|([^\s-][^\s;&|]*))/.exec(rest);
    const pattern = query?.[1] ?? query?.[2] ?? query?.[3];
    // Long alternations belong in the command detail, not the row title.
    const prefix = pattern?.split(/\\?\|/, 1)[0] || pattern;
    const term = prefix && pattern && prefix.length < pattern.length ? prefix + "…" : prefix;
    const subject = /\b[A-Z]{2,}[-.][A-Za-z0-9-]+\b/.exec(description)?.[0];
    const source = subject && /\bsource\b/i.test(description);
    return { icon: "research", title: source ? "搜索源码" : "搜索代码",
      summary: (source && subject) || term || description, hint: term ? verb + " · " + term : verb };
  }
  if (verb === "find") {
    const name = /\s-(?:i?name)\s+["']?([\w*?.-]+)/.exec(args)?.[1];
    return { icon: "folder", title: "查找文件", summary: name || description };
  }
  if (verb === "curl") {
    const url = /https?:\/\/[^\s"';&|]+/.exec(args)?.[0];
    if (url) return { icon: "globe", title: "请求网页", summary: webTarget(url) };
    return;
  }
  if (verb !== "sed" && verb !== "cat") return;
  const file = /(?:^|\/)([\w.-]+\.[a-zA-Z0-9]+)$/.exec(words.find(word => !word.startsWith("-") && word.includes(".")) ?? "");
  if (file) {
    return { icon: "read", title: "读取", summary: file[1] };
  }
}

function webTarget(value: string) {
  try {
    const url = new URL(value);
    if (url.hostname === "raw.githubusercontent.com") {
      const parts = url.pathname.split("/").filter(Boolean);
      if (parts.length > 3) return parts.at(-1) + " · " + parts.slice(2, parts[2] === "release" ? 4 : 3).join("/");
    }
    return url.hostname || value;
  } catch { return value; }
}

export function compactToolLabel(tool: ToolBlock, engine: Engine) {
  const input = engine === "antigravity" ? geminiToolInput(tool.input) : tool.input;
  if ((tool.tool === "WebFetch" || tool.tool === "web_fetch") && typeof input.url === "string") {
    return { icon: "globe", title: input.url.startsWith("https://raw.githubusercontent.com/") ? "查看源码" : "读取网页", summary: webTarget(input.url) };
  }
  if (tool.category !== "command" && !["bash", "shell", "execute", "exec_command"].includes(tool.tool.toLowerCase())) return;
  if (engine === "codex" && Array.isArray(input.actions) && input.actions.length) return;
  const cmd = displayCommand(input.command ?? input.cmd);
  const description = typeof input.description === "string" ? input.description.slice(0, 240) : "";
  return commandLabel(cmd, description);
}

export interface ProcessStep {
  kind: "step";
  key: string;
  tools: ToolBlock[];
  thought?: Extract<TimelineRow, {kind: "item"}>;
  number: number;
  heading?: { label: string; icon: string };
}

export function stepSummary(tools: ToolBlock[], engine: Engine) {
  const reads = tools.filter(tool => tool.tool.toLowerCase() === "read");
  const commands = tools.filter(tool => tool.tool.toLowerCase() === "bash").length;
  if (reads.length && tools.length > 1 && reads.length + commands === tools.length) {
    const distinct = new Set(reads.map(tool => tool.input.file_path ?? tool.input.path));
    if (!commands && distinct.size === reads.length && [...distinct].every(path => typeof path === "string" && path)) {
      return { label: `读取 ${reads.length} 个文件`, icon: "read" };
    }
    const suffix = commands ? `，运行 ${commands} 条命令` : "";
    return { label: `读取文件 ${reads.length} 次${suffix}`, icon: "read" };
  }
  const actions = new Set<string>();
  let icon = "";
  for (const tool of tools) {
    const short = compactToolLabel(tool, engine);
    const action = short ? { icon: short.icon, action: short.title === "读取" ? "读取文件" : short.title }
      : toolAction(tool, engine);
    icon ||= action.icon;
    actions.add(action.icon === "globe" && short ? "浏览网页" : action.action);
  }
  const names = [...actions];
  if (names.length > 2 && commands === tools.length) {
    return { label: `运行 ${commands} 条命令`, icon: "term" };
  }
  if (actions.has("浏览网页") && names.every(name => ["浏览网页", "搜索源码", "搜索代码", "查找工具"].includes(name))) {
    return { label: actions.has("搜索源码") || actions.has("搜索代码") ? "浏览网页并搜索代码"
      : actions.has("查找工具") ? "查找工具并浏览网页" : "浏览网页", icon: "globe" };
  }
  if (names.length === 2 && actions.has("读取文件") && actions.has("搜索代码")) {
    return { label: "读取文件并搜索代码", icon: "read" };
  }
  let label = names.slice(0, 3).join(names.length === 2 ? "并" : "、") + (names.length > 3 ? "等" : "");
  if (names.length === 1 && tools.length > 1) {
    label = label === "运行命令" ? `运行 ${tools.length} 条命令` : `${label} ${tools.length} 次`;
  }
  return { label, icon };
}

const GROUP_STEPS = 5;
// Split Claude blocks have separate transcript UUIDs. A short run directly
// after a thought can share a display row, never a result or an identity.
function sameStep(first: ToolBlock, next: ToolBlock, thought: boolean) {
  if (first.parent_id !== next.parent_id) return false;
  if (first.message_id && first.message_id === next.message_id) return true;
  if (!thought || first.activityTs == null || next.activityTs == null) return false;
  const gap = next.activityTs - first.activityTs;
  return gap >= 0 && gap <= 2000;
}

/** The outer row already ends at commentary, questions and lifecycle events. */
export function processSteps(rows: TimelineRow[], engine: Engine, offset: number) {
  const out: (ProcessStep | Extract<TimelineRow, {kind: "item"}>)[] = [];
  let count = offset;
  let group: ProcessStep[] = [];
  const groups: ProcessStep[][] = [];
  // PTC calls can interleave or span thinking rows. Scope ownership to this
  // activity; keep orphaned calls readable when a parent is on another page.
  const byId = new Map<string, ProcessStep>();
  function finishGroup() {
    if (group.length > 1) groups.push(group);
    group = [];
  }
  for (const row of rows) {
    if (row.kind === "item") {
      if (row.block.kind !== "text" || row.block.channel !== "thinking") finishGroup();
      out.push(row);
      continue;
    }
    for (const tool of row.tools) {
      const owner = engine === "dsh" && tool.parent_id && byId.get(tool.parent_id);
      const prev = out.at(-1);
      if (owner) {
        owner.tools.push(tool);
        byId.set(tool.tool_use_id, owner);
        continue;
      }
      if (engine === "claude" && prev?.kind === "step" && prev.tools.length < GROUP_STEPS
          && sameStep(prev.tools.at(-1)!, tool, !!prev.thought)) {
        prev.tools.push(tool);
        continue;
      }
      if (group.length === GROUP_STEPS) finishGroup();
      const thought = tool === row.tools[0] && prev?.kind === "item" && prev.block.kind === "text"
        && prev.block.channel === "thinking" && prev.block.done ? prev : undefined;
      if (thought) out.pop();
      count++;
      const step: ProcessStep = { kind: "step", key: tool.tool_use_id,
        number: tool.agentStep ?? count, tools: [tool], thought };
      if (engine === "dsh") byId.set(tool.tool_use_id, step);
      group.push(step);
      out.push(step);
    }
  }
  finishGroup();
  // Interleaved children may have joined a group after its last numbered step.
  for (const steps of groups) steps[0].heading = stepSummary(steps.flatMap(step => step.tools), engine);
  return { rows: out, count };
}
