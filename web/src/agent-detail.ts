import type { Block, ProcessBlock, TextBlock, ToolBlock } from "./domain/conversation";
import type { AgentDetail, ServerEvent } from "./protocol";

import { browserResourceMode, WEB_RESOURCE_PROFILES } from "./resource-profiles.ts";

interface AgentPage {
  revision: string;
  events: ServerEvent[];
  bytes: number;
  older: string | null;
  newer: string | null;
  live?: boolean;
}

export interface AgentDetailRun {
  runId: string;
  title: string;
  parentRunId: string | null;
  status: AgentDetail["status"];
  events: ServerEvent[];
  blocks: Block[];
  loading: boolean;
  error: string | null;
  requestId: string | null;
  detailRevision: string | null;
  throughSeq: number;
  hasMore: boolean;
  oldestCursor: string | null;
  hasNewer: boolean;
  newerCursor: string | null;
  viewingOlder?: boolean;
  pages?: AgentPage[];
  direction?: "older" | "newer" | "latest";
  pendingCursor?: string | null;
  pendingRevision?: string | null;
  pendingDirection?: "older" | "newer" | "latest";
  missedLive?: boolean;
}

export interface AgentDetailPanelState {
  sid: string;
  revision: string;
  stack: string[];
  runs: Record<string, AgentDetailRun>;
}

export function emptyAgentRun(runId: string, title = "协作代理"): AgentDetailRun {
  return {
    runId, title, parentRunId: null, status: "unknown", events: [], blocks: [],
    loading: true, error: null, requestId: null, detailRevision: null,
    throughSeq: 0, hasMore: false, oldestCursor: null,
    hasNewer: false, newerCursor: null,
  };
}

function terminal(status: ProcessBlock["status"]): boolean {
  return ["succeeded", "failed", "declined", "cancelled", "interrupted"]
    .includes(status);
}

/** Materialize an Agent-only event stream without creating a conversation turn. */
export function projectAgentEvents(events: readonly ServerEvent[]): Block[] {
  const blocks: Block[] = [];
  const texts = new Map<string, TextBlock>();
  const tools = new Map<string, ToolBlock>();
  const processes = new Map<string, ProcessBlock>();
  let lastStep: number | undefined;
  for (const event of events) {
    if (event.type === "assistant_msg_start") {
      let block = texts.get(event.message_id);
      if (!block) {
        block = { kind: "text", message_id: event.message_id, text: "",
          channel: event.channel, done: false };
        texts.set(event.message_id, block);
        blocks.push(block);
      } else if (event.channel) block.channel = event.channel;
      continue;
    }
    if (event.type === "delta") {
      let block = texts.get(event.message_id);
      if (!block) {
        block = { kind: "text", message_id: event.message_id, text: "",
          channel: event.channel, done: false };
        texts.set(event.message_id, block);
        blocks.push(block);
      }
      block.text = event.replace ? event.text : block.text + event.text;
      if (event.channel) block.channel = event.channel;
      continue;
    }
    if (event.type === "assistant_msg_end") {
      const block = texts.get(event.message_id);
      if (block) {
        block.done = true;
        if (event.channel) block.channel = event.channel;
      }
      continue;
    }
    if (event.type === "tool_use") {
      let block = tools.get(event.tool_use_id);
      if (!block) {
        block = { kind: "tool", message_id: event.message_id,
          tool_use_id: event.tool_use_id, tool: event.tool, input: event.input,
          category: event.category, title: event.title,
          parent_id: event.parent_id, server: event.server, done: false };
        // Nested detail events may carry projection metadata. Older wrappers
        // omit it and continue to use the timeline's local step counter.
        if ("agent_step" in event && typeof event.agent_step === "number"
            && Number.isSafeInteger(event.agent_step) && event.agent_step > 0) {
          lastStep = block.agentStep = event.agent_step;
        } else if (lastStep !== undefined) {
          // Live Claude tools follow the absolute position of the retained tail.
          block.agentStep = ++lastStep;
        }
        tools.set(event.tool_use_id, block);
        blocks.push(block);
      }
      continue;
    }
    if (event.type === "tool_delta") {
      const block = tools.get(event.tool_use_id);
      if (!block) continue;
      if (event.stream === "progress" || event.stream === "summary") {
        block.progress = (block.progress ?? "") + event.delta;
      } else if (event.stream === "diff") {
        block.diff = (block.diff ?? "") + event.delta;
      } else {
        block.output = (block.output ?? "") + event.delta;
      }
      continue;
    }
    if (event.type === "tool_result") {
      const block = tools.get(event.tool_use_id);
      if (!block) continue;
      block.result = { content: event.content, is_error: event.is_error,
        truncated: event.truncated, status: event.status,
        summary: event.summary, diff: event.diff,
        exit_code: event.exit_code, duration_ms: event.duration_ms };
      block.output = block.output ?? event.content;
      block.diff = block.diff ?? event.diff ?? undefined;
      block.done = true;
      continue;
    }
    if (event.type === "process") {
      let block = processes.get(event.item_id);
      if (!block) {
        block = { kind: "process", item_id: event.item_id,
          processKind: event.kind, phase: event.phase, status: event.status,
          turn_id: event.turn_id, parent_id: event.parent_id,
          title: event.title, done: false };
        processes.set(event.item_id, block);
        blocks.push(block);
      }
      block.processKind = event.kind;
      block.phase = event.phase;
      block.status = event.status;
      block.title = event.title || block.title;
      block.turn_id = event.turn_id ?? block.turn_id;
      block.parent_id = event.parent_id ?? block.parent_id;
      for (const key of ["summary", "detail", "input", "output", "diff",
        "progress", "server", "tool", "command", "cwd", "exit_code",
        "duration_ms", "truncated", "background"] as const) {
        if (event[key] != null) Object.assign(block, { [key]: event[key] });
      }
      if (event.append_to && event.delta) {
        const key = event.append_to === "progress" ? "progress" : event.append_to;
        const current = block[key] as string | null | undefined;
        Object.assign(block, { [key]: (current ?? "") + event.delta });
      }
      block.done = event.phase === "end" || terminal(event.status);
      continue;
    }
    if (event.type === "turn_plan") {
      const block = processes.get(event.item_id);
      if (block) {
        block.explanation = event.explanation;
        block.plan = event.plan;
      }
      continue;
    }
    if (event.type === "turn_diff") {
      const block = processes.get(event.item_id);
      if (block) {
        block.diff = event.diff;
        block.truncated = event.truncated;
      }
    }
  }
  return blocks;
}

function payloadBytes(events: ServerEvent[]) {
  return new TextEncoder().encode(JSON.stringify(events)).byteLength;
}

// Each edge owns its cursor and its source revision. Never cut a tool pair or
// advance a cursor past a discarded *incoming* page, even on a memory downgrade.
export function agentWindow(run: AgentDetailRun, pages = run.pages,
  budget = WEB_RESOURCE_PROFILES[browserResourceMode()]): AgentDetailRun {
  if (!pages?.length) return run;
  const older = (run.pendingDirection ?? run.direction) === "older";
  let missedLive = run.missedLive;
  let bytes = pages.reduce((n, p) => n + p.bytes, 0);
  while (pages.length > 1 && (pages.length > budget.agentPages || bytes > budget.agentBytes)) {
    const removed = pages[older ? pages.length - 1 : 0];
    if (removed.live) missedLive = true;
    bytes -= removed.bytes;
    pages = older ? pages.slice(0, -1) : pages.slice(1);
  }
  if (pages === run.pages) return run;
  const first = pages[0], last = pages[pages.length - 1];
  const events = pages.length === 1 ? first.events : pages.flatMap(page => page.events);
  return { ...run, pages, missedLive, events, blocks: projectAgentEvents(events),
    hasMore: !!first.older, oldestCursor: first.older,
    hasNewer: !!last.newer, newerCursor: last.newer };
}

export function agentPageRevision(run: AgentDetailRun, cursor: string) {
  const edge = cursor === run.newerCursor ? run.pages?.at(-1) : run.pages?.[0];
  return edge?.revision ?? run.detailRevision;
}

export function acceptAgentDetail(
  current: AgentDetailRun,
  message: AgentDetail,
): AgentDetailRun {
  const pages = current.pages ?? [];
  if (message.live) {
    const level = { ...current, title: message.title, status: message.status,
      parentRunId: message.parent_run_id ?? current.parentRunId,
      detailRevision: message.detail_revision };
    if (message.through_seq <= current.throughSeq) return level;
    // Do not join a live event to an evicted suffix. A fresh snapshot is the
    // only safe way to resume following after stepping out of the live tail.
    if (current.hasNewer || current.missedLive) return { ...level, missedLive: true };
    const last = pages.at(-1);
    const bytes = (last?.bytes ?? 0) + payloadBytes(message.events);
    if (bytes > Math.max(8 << 20, WEB_RESOURCE_PROFILES[browserResourceMode()].agentBytes)
        || (last?.events.length ?? 0) + message.events.length > 4000) {
      return { ...level, missedLive: true };
    }
    const tail = { revision: last?.revision ?? message.detail_revision, bytes, live: true, older: last?.older ?? null,
      newer: null, events: [...(last?.events ?? []), ...message.events] };
    return agentWindow({ ...level, throughSeq: message.through_seq }, [...pages.slice(0, -1), tail]);
  }
  if (message.error || message.authoritative === false) {
    return { ...current, loading: false, requestId: null,
      error: message.error || "协作代理详情暂时不可用，请重试" };
  }
  const cursor = message.before ?? null;
  if (current.pendingDirection && (cursor !== current.pendingCursor
      || (cursor && !cursor.startsWith("native:") && current.pendingRevision
        && current.pendingRevision !== message.detail_revision))) {
    return { ...current, loading: false, requestId: null, error: "协作代理记录已更新，请重新读取最新过程" };
  }
  const direction = current.pendingDirection ?? (cursor == null ? "latest"
    : cursor === current.newerCursor ? "newer" : "older");
  const page: AgentPage = { revision: message.detail_revision,
    events: message.events, bytes: payloadBytes(message.events),
    older: message.has_more ? message.oldest_cursor ?? null : null,
    newer: message.has_newer ? message.newer_cursor ?? null : null };
  const next: AgentDetailRun = { ...current, direction, loading: false, error: null, requestId: null,
    pendingCursor: null, pendingRevision: null, pendingDirection: undefined,
    viewingOlder: direction === "older" || !!page.newer };
  // An older page must not acknowledge any live batches still in flight.
  if (direction === "older") return agentWindow(next, [page, ...pages]);
  if (direction === "newer") return agentWindow(next, [...pages, page]);
  return agentWindow({ ...next, title: message.title, missedLive: false,
    parentRunId: message.parent_run_id ?? null, status: message.status,
    detailRevision: message.detail_revision,
    throughSeq: Math.max(current.throughSeq, message.through_seq) }, [page]);
}
