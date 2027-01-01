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

function joinFragments(parts: TextBlock[]): TextBlock {
  return { ...parts[0], text: parts.map(part => part.text).join(""), done: parts[parts.length - 1].done };
}

/** ACP coalesces successive message chunks until a thought or new tool starts.
 * A summary may retain all those messages as "final" but omit the intervening
 * steps. Only change their presentation, never the shared replay blocks. */
export function geminiReplyLayout(
  blocks: Block[], answers: TextBlock[], compact: boolean, hasDeferredProcess = false,
): { blocks: Block[]; answers: TextBlock[] } {
  if (!compact && (answers.length < 2 || !blocks.some(isCheckpoint))) return { blocks, answers };
  const ordered = orderedBlocks(blocks);
  const byId = new Map(answers.map(answer => [answer.message_id, answer]));
  let hasProcess = hasDeferredProcess;
  const reply: TextBlock[] = [];
  // Classic mode displays every reply. Keep its first ID in place for both
  // the timeline and copy, even when a tool starts before the next reply.
  const finishReply = () => {
    if (!compact && reply.length > 1) {
      byId.set(reply[0].message_id, joinFragments(reply));
      for (let i = 1; i < reply.length; i++) byId.delete(reply[i].message_id);
    }
    reply.length = 0;
  };
  let checkpoints: number | undefined;
  for (const block of ordered) {
    // A usage notification may trail the answer. Older Wrappers also
    // assigned a fresh message ID to the text immediately after it.
    if (isCheckpoint(block)) {
      hasProcess = true;
      if (checkpoints != null) checkpoints++;
      continue;
    }
    const answer = block.kind === "text" && byId.get(block.message_id);
    if (answer) {
      // A gap in a history summary can hide a real tool or thought.
      const prior = reply.at(-1);
      const joins = prior && checkpoints && !prior.background && !answer.background
        && !prior.delivery && !answer.delivery && (prior.sourceOrder == null
          ? answer.sourceOrder == null
          : answer.sourceOrder === prior.sourceOrder + checkpoints + 1);
      if (!joins) finishReply();
      reply.push(answer);
    } else if (block.kind === "tool"
        || (block.kind === "text" && block.text && (block.channel === "thinking" || block.channel === "commentary"))
        || (block.kind === "process" && !block.background && block.processKind !== "plan")) {
      // Tools retain their original position even if a result later marks
      // them as background. An independent background receipt isn't a step.
      hasProcess = true;
      finishReply();
    }
    checkpoints = answer ? 0 : undefined;
  }
  if (!hasProcess) return { blocks, answers };
  if (!compact) {
    finishReply();
    return { blocks, answers: byId.size === answers.length ? answers : [...byId.values()] };
  }
  for (const part of reply) byId.delete(part.message_id);
  return {
    blocks: ordered.map(block => block.kind === "text" && byId.has(block.message_id)
      ? { ...block, channel: "commentary" } : block),
    answers: reply.length < 2 ? reply : [joinFragments(reply)],
  };
}

function isCheckpoint(block: Block) {
  return block.kind === "process" && block.processKind === "compaction" && !block.background;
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
