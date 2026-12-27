import type { Engine } from "./protocol";
import type { ResponseProcessSummary } from "./protocol";
import type { Block, ProcessBlock, TextBlock, Turn } from "./domain/conversation";
import { finalTextBlocks, isCodexTaskReceipt } from "./process-blocks.ts";
import { isReturnReceipt, isSyntheticReturnReceipt, returnedAgents, hasParentContinuation, returnAnchorIds } from "./agent-returns.ts";

export interface AssistantContinuation {
  id: string;
  /** Presentation identity survives native UUID binding and summary decoration. */
  renderKey: string;
  blocks: Block[];
  answers: TextBlock[];
  returns: ProcessBlock[];
  startedTs?: number;
  doneTs?: number;
  processSummary?: ResponseProcessSummary;
}

interface ContinuationKeyEntry {
  key: string;
  aliases: Set<string>;
}

function continuationAliases(segment: AssistantContinuation): Set<string> {
  const aliases = new Set<string>();
  if (segment.processSummary) aliases.add(`response:${segment.processSummary.id}`);
  // Summary pages retain the answer; detail pages prepend the process. Both
  // identities must alias the already-painted response, including UUID binding.
  for (const block of [segment.blocks[0], ...segment.answers]) {
    if (!block) continue;
    if (block.kind === "text") {
      aliases.add(`text:${block.message_id}`);
      if (block.stream_message_id) aliases.add(`text:${block.stream_message_id}`);
    } else if (block.kind === "tool") aliases.add(`tool:${block.tool_use_id}`);
    else aliases.add(`process:${block.item_id}`);
  }
  return aliases;
}

/** View-local presentation identity, separate from native response ownership.
 * Retain only the current window and each turn's latest alias projection. */
export class ContinuationRenderKeys {
  private scope: string | null = null;
  private turns = new Map<string, ContinuationKeyEntry[]>();

  update(scope: string, turns: readonly Pick<Turn, "id">[]): void {
    if (this.scope !== scope) {
      this.scope = scope;
      this.turns.clear();
    }
    const retained = new Set(turns.map(turn => turn.id));
    for (const id of this.turns.keys()) if (!retained.has(id)) this.turns.delete(id);
  }

  apply(turnId: string, segments: AssistantContinuation[]): void {
    const previous = this.turns.get(turnId) ?? [];
    const aliases = segments.map(continuationAliases);
    const matches = aliases.map(ids => previous.filter(entry =>
      [...ids].some(id => entry.aliases.has(id))));
    const next = segments.map((segment, index) => {
      const matched = matches[index];
      // Only an unambiguous one-to-one response match may inherit disclosure
      // state. A split/merge must not transfer another response's open state.
      const retained = matched.length === 1
        && matches.filter(candidates => candidates.includes(matched[0])).length === 1
        ? matched[0] : undefined;
      const key = retained?.key ?? (segment.processSummary
        ? `response:${segment.processSummary.id}` : segment.renderKey);
      segment.renderKey = key;
      return { key, aliases: aliases[index] };
    });
    this.turns.set(turnId, next);
  }
}

/** Attribute the enclosing terminal to one response, not every continuation.
 * Earlier provider errors remain visible in the original answer text. */
export function continuationTerminalOwner(
  turn: Turn, continuations: AssistantContinuation[],
): AssistantContinuation | undefined {
  if (!turn.done) return undefined;
  const exact = turn.forkPointId && continuations.find((segment) => segment.blocks.some((block) =>
    block.kind === "text" && (block.message_id === turn.forkPointId
      || block.stream_message_id === turn.forkPointId)));
  if (exact) return exact;
  // Live stream aliases can differ from the assembled terminal UUID. Native
  // source clocks still fence an error before a later continuation starts.
  for (let index = continuations.length - 1; index >= 0; index -= 1) {
    const segment = continuations[index];
    if (segment.startedTs != null && turn.doneTs != null
        && segment.startedTs <= turn.doneTs) return segment;
  }
  return undefined;
}

/** Native receipt order for Codex, background main-agent output for Claude.
 * Source order and native message IDs keep live, replay and detail identical. */
export function assistantContinuations(blocks: Block[], answers: TextBlock[], engine: Engine = "claude",
  turn?: Turn) {
  const original: Block[] = [];
  const continuations: AssistantContinuation[] = [];
  const codex = engine === "codex";
  const responseProcesses = turn?.responseProcesses;
  // A standalone toolOutput can start an autonomous turn, or be consumed by
  // the current user turn. In-flight history may lack its final forkPointId.
  const userTurn = codex && turn && (turn.prompt || turn.imageRefs?.length || turn.images?.length
    || turn.files?.length || turn.detailReasons?.includes("image_deferred")
    || turn.detailReasons?.includes("prompt_truncated"));
  let foregroundId = turn?.liveTaskId ?? turn?.forkPointId ?? turn?.codexTurnId;
  const visibleAnswers = new Map(answers.map((block) => [block.message_id, block]));
  let current: AssistantContinuation | undefined;
  let answered = false;
  let receiptTurn: string | undefined;
  for (const block of blocks) {
    if (isSyntheticReturnReceipt(block)) continue;
    let begins: boolean;
    if (codex) {
      const receipt = isCodexTaskReceipt(block);
      if (!current && !answered) {
        if (block.kind === "text" && visibleAnswers.has(block.message_id)
            && block.delivery !== "async") answered = true;
        // A legacy summary may learn its native turn id only after expansion.
        // Keep the same disclosure unless there is an actual id conflict.
        // Compaction may finish on a different fork. An in-turn receipt
        // can still name the exact original Goal row (or its history alias).
        const inTurn = receipt && block.input?.task_origin === "in_turn";
        if (receipt && (userTurn || inTurn)
            && (!block.turn_id || !foregroundId || block.turn_id === foregroundId
              || (inTurn && (block.turn_id === turn?.id || block.turn_id === turn?.historyTurnId)))) {
          foregroundId ??= block.turn_id ?? undefined;
          original.push(block);
          continue;
        }
      }
      // Tools and progress between receipts are still part of the same
      // response. A visible answer or a new native turn is a real boundary.
      begins = receipt && (!current || current.answers.length > 0
        || !!(receiptTurn && block.turn_id && receiptTurn !== block.turn_id));
      if (receipt && (begins || !receiptTurn)) receiptTurn = block.turn_id ?? undefined;
      if (!current && !receipt) {
        original.push(block);
        continue;
      }
    } else {
      const child = block.kind === "process"
        && (block.processKind === "agent" || block.processKind === "task");
      const bookkeeping = block.kind === "process" && ![
        "command", "file_change", "mcp", "web_search", "server_tool", "reasoning",
      ].includes(block.processKind);
      if (block.background !== true || child
          || (bookkeeping && (!current || answered))
          || (block.kind === "text" && block.delivery === "async")) {
        original.push(block);
        continue;
      }
      begins = !current || answered;
      if (begins) answered = false;
    }
    if (begins || !current) {
      current = {
        id: block.kind === "text" ? block.message_id
          : block.kind === "tool" ? block.tool_use_id : block.item_id,
        renderKey: block.kind === "text" ? `text:${block.stream_message_id ?? block.message_id}`
          : block.kind === "tool" ? `tool:${block.tool_use_id}` : `process:${block.item_id}`,
        blocks: [], answers: [], returns: [], startedTs: block.startedTs,
      };
      continuations.push(current);
    }
    current.blocks.push(block);
    const doneTs = block.kind === "process" ? block.terminalTs : block.doneTs;
    if (doneTs != null) current.doneTs = Math.max(current.doneTs ?? 0, doneTs);
    if (block.kind === "text" && (codex || finalTextBlocks([block]).length > 0)) {
      if (!codex) answered = true;
      const answer = visibleAnswers.get(block.message_id);
      if (answer) {
        current.answers.push(answer);
        visibleAnswers.delete(block.message_id);
      }
    }
  }
  // Decorate existing native continuations only. Receipt arrival cannot change
  // their IDs, ordering, clocks, process blocks or disclosure state. In-flight
  // foreground output consumes the receipt without adding a visible boundary.
  const firstParentBlocks = new Map<Block, AssistantContinuation>();
  for (const segment of continuations) {
    let first = true;
    for (const block of segment.blocks) {
      if (codex && isCodexTaskReceipt(block)) first = true;
      if (first && hasParentContinuation([block])) {
        firstParentBlocks.set(block, segment);
        first = false;
      }
    }
  }
  let pending: Block[] = [];
  for (const block of blocks) {
    if (isReturnReceipt(block) && !(block.kind === "process" && block.returnAnchorId)) pending.push(block);
    if (hasParentContinuation([block])) {
      const segment = firstParentBlocks.get(block);
      if (segment && pending.length) segment.returns = returnedAgents([...segment.returns, ...pending]);
      pending = [];
    }
  }
  const anchoredSegments = new Map(continuations.flatMap(segment => segment.blocks.flatMap(
    block => returnAnchorIds(block).map(id => [id, segment] as const))));
  for (const receipt of blocks) {
    if (!isReturnReceipt(receipt) || receipt.kind !== "process" || !receipt.returnAnchorId) continue;
    const segment = anchoredSegments.get(receipt.returnAnchorId);
    if (segment) segment.returns = returnedAgents([...segment.returns, receipt]);
  }
  if (engine === "claude" && responseProcesses) {
    for (const segment of continuations) {
      const summary = responseProcesses.find(row => row.background && (
        row.id === segment.id || segment.answers.some(answer => answer.message_id === row.answerId)));
      if (!summary) continue;
      segment.processSummary = summary;
      segment.id = summary.id;
      segment.startedTs = summary.startedTs ?? segment.startedTs;
      segment.doneTs = summary.doneTs ?? segment.doneTs;
    }
  }
  return {
    original,
    answers: [...visibleAnswers.values()],
    continuations,
  };
}
