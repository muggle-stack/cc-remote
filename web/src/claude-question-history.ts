import type { Block, ToolBlock, Turn } from "./domain/conversation";
import type { presentAsyncQuestionReplies } from "./async-question-presentation.ts";
import type { AssistantContinuation } from "./assistant-continuations";
import type { ClaudeQuestionSummary } from "./protocol";

export function questionTime(stamp?: number) {
  if (!stamp) return "";
  const date = new Date(stamp);
  const time = date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false });
  if (date.toDateString() === new Date().toDateString()) return time;
  return date.getMonth() + 1 + "/" + date.getDate() + " " + time;
}

export interface QuestionRecord {
  key: string;
  toolId: string;
  question: string;
  options: { label: string; description?: string }[];
  answers: string[];
  status?: string;
  startedTs?: number;
}

const askTools = new Set(["mcp__cc-remote-ask__ask_user", "mcp__cc_remote_ask__ask_user", "AskUserQuestion"]);

function object(value: unknown): Record<string, unknown> | undefined {
  return value != null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined;
}

function textList(value: unknown): string[] {
  return (Array.isArray(value) ? value : [value]).filter((s): s is string => typeof s === "string" && !!s.trim());
}

function parseOptions(value: unknown): QuestionRecord["options"] {
  if (!Array.isArray(value)) return [];
  return value.flatMap(option => {
    const data = object(option);
    const label = typeof option === "string" ? option : data?.label;
    const detail = data?.description ?? data?.ds ?? data?.detail;
    return typeof label === "string" ? [{ label, description: typeof detail === "string" ? detail : undefined }] : [];
  });
}

// A batch result echoes the question. Never assign a partial or reordered
// response by position. Historic native Claude calls may only have prose.
function answerMap(call: ClaudeQuestionSummary, values?: unknown) {
  const map = new Map<string, string[]>();
  const raw = call.reply?.trim();
  if (call.failed) return map;
  if (call.kind === "single") {
    if (raw) map.set(call.questions[0], [raw + (call.truncated ? "…" : "")]);
    return map;
  }
  if (values == null && raw && !call.truncated && raw.startsWith("{")) {
    try { values = object(JSON.parse(raw))?.answers ?? values; } catch { /* partial tool result */ }
  }
  if (Array.isArray(values)) {
    for (const pair of values) {
      const row = object(pair);
      if (typeof row?.question === "string") map.set(row.question, textList(row.answer));
    }
  } else if (object(values)) {
    for (const [q, a] of Object.entries(object(values)!)) map.set(q, textList(a));
  } else if (call.kind === "native" && raw?.startsWith("User has answered your questions: ") && !call.truncated) {
    for (const q of call.questions) {
      const start = '"' + q + '"="';
      const index = raw.indexOf(start);
      if (index < 0) continue;
      // Quotation marks can occur inside an answer. Only another known
      // question or the end of the native receipt terminates the value.
      const from = index + start.length;
      const boundaries = call.questions.map(next => raw.indexOf('", "' + next + '"="', from))
        .filter(pos => pos >= 0);
      const end = boundaries.length ? Math.min(...boundaries) : raw.lastIndexOf('"');
      if (end > from && (boundaries.length || end === raw.length - 1 || raw[end + 1] === ".")) {
        map.set(q, [raw.slice(from, end)]);
      }
    }
  }
  return map;
}

function records(call: ClaudeQuestionSummary, done: boolean, inputs?: Record<string, unknown>[], values?: unknown): QuestionRecord[] {
  const msg = call.reply?.trim();
  const status = msg === "(用户未回答，已超时)" ? "已超时"
    : msg === "(用户未回答，问题已取消)" ? "已取消"
    : msg === "(no answer)" ? "未回答"
    : call.failed || msg?.startsWith("ask_user rejected:") ? "提问未完成" : undefined;
  const replies = status ? new Map<string, string[]>() : answerMap(call, values);
  return call.questions.map((question, i) => {
    const answers = status ? [] : call.answers?.[i] ?? replies.get(question) ?? [];
    return {
      key: call.toolUseId + "/" + i, toolId: call.toolUseId, question, answers,
      startedTs: call.startedTs ?? undefined, options: parseOptions(inputs?.[i]?.options),
      status: status ?? (answers.length ? undefined : call.truncated ? "回答已截断"
        : msg ? "未能识别回答" : done ? "未记录回答" : "等待回答"),
    };
  });
}

function privateQuestion(value: Record<string, unknown>) {
  return value.secret || value.isSecret || value.is_secret;
}

// A Codex request uses stable question ids. The reply may contain only a
// subset, and two questions in the same request may have identical titles.
function codexAnswers(inputs: Record<string, unknown>[], values: unknown, reply?: string) {
  if (!values && reply?.trimStart().startsWith("{")) {
    try { values = object(JSON.parse(reply))?.answers; } catch { return; }
  }
  const byId = object(values);
  if (!byId) return;
  const rows = inputs.map(q => {
    if (typeof q.id !== "string" || !Object.hasOwn(byId, q.id)) return [];
    const answer = byId[q.id];
    return textList(object(answer)?.answers ?? answer);
  });
  return rows.some(row => row.length) ? rows : undefined;
}

function toolQuestions(tool: ToolBlock, settled: boolean): QuestionRecord[] {
  const native = tool.tool === "request_user_input" && !tool.server && tool.category !== "mcp";
  const ownServer = tool.server === "cc_remote_ask" || tool.server === "cc-remote-ask";
  const mcp = tool.tool === "ask_user" && tool.category === "mcp" && ownServer;
  if ((tool.server && !ownServer) || (!askTools.has(tool.tool) && !native && !mcp) || tool.parent_id || !tool.input
      || privateQuestion(tool.input)) return [];
  const batch = tool.input.questions !== undefined;
  const inputs = batch ? tool.input.questions : [tool.input];
  if ((native && !batch) || !Array.isArray(inputs) || !inputs.length || inputs.length > 4
      || inputs.some(q => !object(q) || privateQuestion(q) || typeof q.question !== "string" || !q.question.trim())) return [];
  if (native && (inputs.some(q => typeof q.id !== "string" || !q.id)
      || new Set(inputs.map(q => q.id)).size !== inputs.length)) return [];
  const reply = tool.result?.content;
  const failed = tool.result?.is_error || ["failed", "interrupted", "declined", "cancelled"].includes(tool.result?.status ?? "");
  return records({
    toolUseId: tool.tool_use_id,
    questions: inputs.map(q => q.question),
    kind: native || tool.tool === "AskUserQuestion" ? "native" : batch ? "batch" : "single",
    startedTs: tool.startedTs, reply, failed,
    answers: native && !failed && !tool.result?.truncated ? codexAnswers(inputs, tool.input.answers, reply) : undefined,
    truncated: !!tool.result?.truncated,
  }, tool.done || settled, inputs, native ? {} : tool.tool === "AskUserQuestion" ? tool.input.answers : undefined);
}

export type AsyncReceipts = ReturnType<typeof presentAsyncQuestionReplies>;

// Async questions are native message metadata, not tool calls. Reuse the
// dialog's ownership and exact reply matching. Never index free-form prose.
export function asyncQuestionRows(turn: Turn, receipts: AsyncReceipts, blocks: readonly Block[] = turn.blocks) {
  const calls = new Map<string, QuestionRecord[]>();
  for (const block of blocks) {
    if (block.kind !== "text" || block.delivery !== "async" || !block.questions?.length
        || receipts.questionOwners.get(block.message_id) !== turn.id) continue;
    const toolId = "async/" + block.message_id;
    const answers = receipts.recordedAnswers.get(block.message_id);
    calls.set(toolId, block.questions.map((q, i) => {
      const answer = answers?.get(i);
      return { key: toolId + "/" + i, toolId, question: q.title, options: parseOptions(q.options),
        answers: answer ? [answer] : [], startedTs: block.startedTs ?? turn.ts,
        status: answer ? undefined : turn.done ? "未记录回答" : "等待回答" };
    }));
  }
  return calls;
}

// The same tool can exist in an archive receipt, live replay and a partial
// detail page. Prefer original options, but never lose an already known reply.
export function claudeQuestions(blocks: readonly Block[], summaries: Turn["claudeQuestions"], done: boolean) {
  const byId = new Map<string, QuestionRecord[]>();
  for (const summary of summaries ?? []) byId.set(summary.toolUseId, records(summary, done));
  for (const block of blocks) {
    if (block.kind !== "tool") continue;
    const entries = toolQuestions(block, done);
    if (!entries.length) continue;
    const previous = byId.get(block.tool_use_id);
    entries.forEach((q, i) => {
      const old = previous?.[i];
      if (!old) return;
      q.startedTs ??= old.startedTs;
      const sameQuestion = old.question === q.question
        || (old.question.endsWith("…") && Array.from(q.question).slice(0, 1023).join("") + "…" === old.question);
      const missing = !block.result || q.status === "回答已截断" || q.status === "未能识别回答";
      if (sameQuestion && missing && !q.answers.length && old.status !== "等待回答") {
        q.answers = old.answers;
        q.status = old.status;
      }
    });
    byId.set(block.tool_use_id, entries);
  }
  return byId;
}

// The native turn can contain several replies. Assign each call exactly once,
// even when the current page only holds the final texts of those replies.
export function questionsByResponse(
  turn: Turn, original: readonly Block[], continuations: readonly AssistantContinuation[],
) {
  const groups = new Map<AssistantContinuation | undefined, ClaudeQuestionSummary[]>();
  const owners = new Map<string, AssistantContinuation | undefined>();
  for (const part of continuations) {
    for (const id of part.processSummary?.questionToolIds ?? []) owners.set(id, part);
  }
  // A materialized call always owns its own receipt, including live responses
  // that do not have a closed summary yet.
  for (const block of original) {
    if (block.kind === "tool") owners.set(block.tool_use_id, undefined);
  }
  for (const part of continuations) {
    for (const block of part.blocks) {
      if (block.kind === "tool") owners.set(block.tool_use_id, part);
    }
  }
  const legacy = !turn.responseProcesses?.some(row => row.questionToolIds?.length);
  for (const question of turn.claudeQuestions ?? []) {
    let owner = owners.get(question.toolUseId);
    const ts = question.startedTs;
    // v105 summaries have clocks but no ownership. Only use an unambiguous
    // closed time interval until the actual tool arrives.
    if (legacy && !owners.has(question.toolUseId) && ts != null) {
      const matches = turn.responseProcesses?.filter(row => row.startedTs != null && row.doneTs != null
        && row.startedTs <= ts && ts <= row.doneTs);
      if (matches?.length === 1 && matches[0].background) {
        owner = continuations.find(part => part.processSummary?.id === matches[0].id);
      }
    }
    const group = groups.get(owner);
    if (group) group.push(question);
    else groups.set(owner, [question]);
  }
  return groups;
}

export interface QuestionLink extends QuestionRecord { turnId: string }

// Streaming replaces the active turn frequently. Do not parse unchanged
// historic tool payloads on each delta, or keep evicted turns alive.
const questionCache = new WeakMap<Turn, QuestionLink[]>();

export function sessionQuestions(turns: readonly Turn[], receipts?: AsyncReceipts): QuestionLink[] {
  const list: QuestionLink[] = [];
  for (let i = turns.length - 1; i >= 0; i--) {
    const turn = turns[i];
    let links = questionCache.get(turn);
    if (!links) {
      // Detail pages and the live spill may hold the only copy of a tool
      // on older Wrappers. The tool id deduplicates overlaps with the tail.
      const blocks = turn.detailProjection?.blocks.length || turn.liveSpillBlocks?.length
        ? [...turn.detailProjection?.blocks ?? [], ...turn.liveSpillBlocks ?? [], ...turn.blocks]
        : turn.blocks;
      const calls = claudeQuestions(blocks, turn.claudeQuestions, turn.done);
      // Latest call first. Keep the order of questions in one batch.
      links = [...calls.values()].reverse().flat().map(entry => ({
        ...entry, turnId: turn.id, startedTs: entry.startedTs ?? turn.ts,
      }));
      questionCache.set(turn, links);
    }
    if (receipts) {
      const messages = asyncQuestionRows(turn, receipts);
      if (messages.size) {
        const entries = [...messages.values()].reverse().flat().map(q => ({ ...q, turnId: turn.id }));
        list.push(...entries.concat(links).sort((a, b) => (b.startedTs ?? 0) - (a.startedTs ?? 0)));
        continue;
      }
    }
    for (const link of links) list.push(link);
  }
  return list;
}
