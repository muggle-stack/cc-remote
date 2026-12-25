import type { Engine } from "./protocol";
import type { Block, ProcessBlock, TextBlock, Turn } from "./domain/conversation";
import { isSyntheticReturnReceipt } from "./agent-returns.ts";

export function isCodexTaskReceipt(block: Block): block is ProcessBlock {
  return block.kind === "process" && block.processKind === "task"
    && block.server === "cc_remote_tasks" && block.tool === "task_result" && block.phase === "end";
}

export function generatedImageIdentity(block: ProcessBlock): string {
  const ref = block.input?.history_image as { image_id?: unknown } | undefined;
  return typeof ref?.image_id === "string" ? ref.image_id : block.item_id;
}

/** Show distinct output images, not duplicate live/history views of the same
 * content. Every native activity stays in the timeline; only the gallery is
 * deduplicated. Prefer its live snapshot handle while available. */
export function generatedOutputImages(blocks: readonly Block[]): ProcessBlock[] {
  const images = new Map<string, ProcessBlock>();
  for (const block of blocks) {
    if (block.kind !== "process" || block.tool !== "image_generation"
        || block.status !== "succeeded" || block.phase !== "end" || !block.done) continue;
    const identity = generatedImageIdentity(block);
    const previous = images.get(identity);
    if (!previous || typeof block.input?.preview_id === "string") images.set(identity, block);
  }
  return [...images.values()].slice(-8);
}

/** Resolve runtime activity onto exactly one displayed narrative row. Session
 * state alone is deliberately insufficient: aliases can collide in migrated
 * caches, and a stale owner must not animate an unrelated historical turn. */
export function exactActiveTurnId(
  turns: readonly Pick<Turn, "id" | "clientMsgId" | "historyTurnId">[],
  ownerTurnId: string | null | undefined,
  active: boolean,
): string | null {
  const candidates = activeTurnCandidateIds(turns, ownerTurnId, active);
  return candidates.length === 1 ? candidates[0] : null;
}

/** Return only rows which exactly alias the active native/browser owner. An
 * empty result means inactive, absent from this projection, or unowned;
 * multiple results are the one ambiguity ChatView may resolve to a latest row. */
export function activeTurnCandidateIds(
  turns: readonly Pick<Turn, "id" | "clientMsgId" | "historyTurnId">[],
  ownerTurnId: string | null | undefined,
  active: boolean,
): string[] {
  if (!active || !ownerTurnId) return [];
  return turns.flatMap((turn) => [
    turn.id, turn.clientMsgId, turn.historyTurnId,
  ].includes(ownerTurnId) ? [turn.id] : []);
}

/** A newly submitted browser turn is an explicit, already-painted owner. It
 * must win over the prior native owner retained for late-event correlation;
 * otherwise the working spark briefly jumps back to the completed row until
 * the engine acknowledges and binds the new turn. */
export function displayActiveTurnOwnerId(
  liveOwnerTurnId: string | null | undefined,
  acceptancePending: string | null | undefined,
): string | null {
  return acceptancePending ?? liveOwnerTurnId ?? null;
}

export function processBlocks(blocks: Block[], includeQuestion?: (id: string) => boolean): Block[] {
  const dedicatedAgents = new Set(blocks.flatMap((block) => (
    block.kind === "process" && block.processKind === "agent" && block.parent_id
      ? [block.parent_id] : []
  )));
  return blocks.filter((block) => {
    if (isSyntheticReturnReceipt(block)) return false;
    if (block.kind === "process" && block.tool === "model_refusal_fallback") return false;
    if (block.kind === "text") {
      // Native async notices can carry phase=final_answer while the task keeps
      // running. Only structured questions need a separate response card.
      return block.text.length > 0
        && (block.delivery === "async" ? !block.questions?.length || includeQuestion?.(block.message_id)
          : block.channel === "thinking" || block.channel === "commentary");
    }
    // Keep ToolUse in reducer state for result correlation and older peers,
    // while presenting the dedicated live agent lifecycle only once.
    if (block.kind === "tool"
        && (block.category === "agent"
          || ["agent", "task"].includes(block.tool.toLowerCase()))) {
      return !dedicatedAgents.has(block.tool_use_id);
    }
    return true;
  });
}

export function isCodexPresentationNoise(block: Block): boolean {
  if (block.kind === "text" && block.channel === "thinking") return true;
  if (block.kind !== "process") return false;
  if (block.processKind === "reasoning") return typeof block.summary !== "string" || !block.summary.trim();
  if (block.processKind !== "hook") return false;
  // Successful/pending hooks are plumbing around useful tool activity. Keep
  // only actionable hook failures in Codex's public process projection.
  return !["failed", "declined", "cancelled", "interrupted"].includes(
    block.status,
  );
}

/** The timeline, process clock and history merge must agree about a
 * summary-only turn, including the empty shell before its first delta. */
export function isPresentableProcessBlock(block: Block): boolean {
  if (isSyntheticReturnReceipt(block)) return false;
  if (block.kind === "text") return block.channel === "commentary" && block.text.length > 0;
  return !isCodexPresentationNoise(block);
}

const BROWSER_COMPLETE_PREFIX = "::browser-complete{title=";
const BROWSER_COMPLETE_TITLE = /^("(?:[^"\\\r\n]|\\[^\r\n])*")\}$/u;
const BROWSER_COMPLETE_TITLE_FRAGMENT = /^"(?:[^"\\\r\n]|\\[^\r\n])*(?:\\|"\}?)?$/u;

function presentBrowserCompletion(block: TextBlock): TextBlock | ProcessBlock | null {
  const { text, done } = block;
  if (!done && BROWSER_COMPLETE_PREFIX.startsWith(text)) return null;
  if (!text.startsWith(BROWSER_COMPLETE_PREFIX)) return block;

  const payload = text.slice(BROWSER_COMPLETE_PREFIX.length).trimEnd();
  // A matching prefix can still turn into prose if more text follows it.
  if (!done) return BROWSER_COMPLETE_TITLE_FRAGMENT.test(payload) ? null : block;
  const literal = BROWSER_COMPLETE_TITLE.exec(payload)?.[1];
  if (!literal) return block;

  let title: string;
  try {
    title = JSON.parse(literal).trim();
  } catch {
    return block;
  }
  return {
    kind: "process", item_id: `browser-complete:${block.message_id}`,
    processKind: "server_tool", phase: "end", status: "succeeded", done: true,
    title: title ? `浏览器 · ${title}` : "浏览器操作已完成",
    background: block.background, liveOrder: block.liveOrder,
    startedTs: block.startedTs, terminalTs: block.doneTs,
  };
}

export function presentableProcessBlocks(
  blocks: Block[],
  engine: Engine,
  includeQuestion?: (id: string) => boolean,
): Block[] {
  const items = processBlocks(blocks, includeQuestion);
  if (engine !== "codex") return items;
  const visible: Block[] = [];
  for (const block of items) {
    if (isCodexPresentationNoise(block)) continue;
    if (block.kind === "process" && block.processKind === "reasoning") {
      // Render only the public summary via the existing thinking UI. Never
      // forward private thinking blocks or generic process detail/output.
      visible.push({
        kind: "text", channel: "thinking", message_id: block.item_id,
        text: block.summary!, done: block.done, background: block.background,
        startedTs: block.startedTs, doneTs: block.terminalTs,
      });
      continue;
    }
    const row = block.kind === "text" && block.channel === "commentary"
      ? presentBrowserCompletion(block) : block;
    if (row) visible.push(row);
  }
  return visible;
}

export function finalTextBlocks(blocks: Block[]): TextBlock[] {
  return blocks.filter((block): block is TextBlock => block.kind === "text"
    && block.text.length > 0
    && (block.delivery === "async" ? !!block.questions?.length
      : block.channel == null || block.channel === "final" || block.channel === "unknown"));
}

/** A main answer can finish before a background task or agent reports its
 * final lifecycle event. Keep the process shell live for those late updates
 * instead of presenting a running child as an already-completed turn. */
export function hasActiveProcess(blocks: Block[]): boolean {
  return blocks.some((block) =>
    (block.kind === "tool" || block.kind === "process") && !block.done);
}
