import type { Block, TextBlock } from "./domain/conversation";

export interface GeminiProcessGroup {
  kind: "process";
  /** The preceding visible reply is the boundary even when history adds earlier tools. */
  id: string;
  blocks: Block[];
}

type GeminiNarrativeRow = { kind: "answer"; block: TextBlock } | GeminiProcessGroup;

function orderedBlocks(blocks: readonly Block[]): readonly Block[] {
  const ranked: Array<{ block: Block; order: number; before: Block[] }> = [];
  let pending: Block[] = [];
  for (const block of blocks) {
    const order = block.sourceOrder;
    if (order == null || !Number.isSafeInteger(order) || order < 0) {
      pending.push(block);
      continue;
    }
    // Live-only work keeps its position relative to the next known item.
    // Newly streamed work beyond the history snapshot stays at the end.
    ranked.push({ block, order, before: pending });
    pending = [];
  }
  if (ranked.length === 0) return blocks;
  ranked.sort((left, right) => left.order - right.order);
  return [...ranked.flatMap(({ block, before }) => [...before, block]), ...pending];
}

/** ACP coalesces successive message chunks until a thought or new tool starts.
 * A summary may retain all those messages as "final" but omit the intervening
 * steps. Only change their presentation, never the shared replay blocks. */
export function compactGeminiNarrative(
  blocks: Block[], answers: TextBlock[], hasDeferredProcess = false,
): { blocks: Block[]; answers: TextBlock[] } {
  const ordered = orderedBlocks(blocks);
  const ids = new Set(answers.map(answer => answer.message_id));
  let hasProcess = hasDeferredProcess;
  let candidate: string | undefined;
  for (const block of ordered) {
    if (block.kind === "text" && ids.has(block.message_id)) {
      candidate = block.message_id;
    } else if (block.kind === "tool"
        || (block.kind === "text" && block.text && (block.channel === "thinking" || block.channel === "commentary"))
        || (block.kind === "process" && !block.background && block.processKind !== "plan")) {
      // Tools retain their original position even if a result later marks
      // them as background. An independent background receipt isn't a step.
      hasProcess = true;
      candidate = undefined;
    }
  }
  if (!hasProcess) return { blocks, answers };
  return {
    blocks: ordered.map(block => block.kind === "text" && ids.has(block.message_id)
      && block.message_id !== candidate ? { ...block, channel: "commentary" } : block),
    answers: answers.filter(answer => answer.message_id === candidate),
  };
}

/** In classic mode Gemini's ACP message chunks are user-facing. A new process belongs after
 * the reply that preceded it. Results update their existing block by ID. */
export function geminiNarrative(
  blocks: readonly Block[], answers: readonly TextBlock[], process: readonly Block[],
): GeminiNarrativeRow[] {
  const visibleAnswers = new Map(answers.map(block => [block.message_id, block]));
  const visibleProcess = new Set(process);
  const rows: GeminiNarrativeRow[] = [];
  let groupId = "head";
  let group: GeminiProcessGroup | undefined;
  for (const block of orderedBlocks(blocks)) {
    const answer = block.kind === "text" ? visibleAnswers.get(block.message_id) : undefined;
    if (answer) {
      rows.push({ kind: "answer", block: answer });
      groupId = `after:${answer.stream_message_id ?? answer.message_id}`;
      group = undefined;
    } else if (visibleProcess.has(block)) {
      if (!group) {
        group = { kind: "process", id: groupId, blocks: [] };
        rows.push(group);
      }
      group.blocks.push(block);
    }
  }
  return rows;
}
