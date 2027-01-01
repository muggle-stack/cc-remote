import {
  blockIdentity,
  UNKNOWN_TERMINAL_ERROR,
  type Block,
  type ProcessBlock,
  type TextBlock,
  type ToolBlock,
  type Turn,
  type TurnDetailProjection,
} from "./domain/conversation.ts";
import { reconcileProvenCompactionOrphans } from "./compaction-orphans.ts";
import { generatedImageIdentity, generatedOutputImages, isCodexTaskReceipt, isPresentableProcessBlock } from "./process-blocks.ts";
import { codexTransportInterruption } from "./problem-presentation.ts";
import { anchorClaudeReturnReceipts, compactReturnReceipt, isSyntheticReturnReceipt, restoreReturnReceipts, taskOrigin } from "./agent-returns.ts";
export { reconcileProvenCompactionOrphans } from "./compaction-orphans.ts";

function combineText(first: string, second: string): string {
  if (!first) return second;
  if (!second || first.includes(second)) return first;
  if (second.includes(first)) return second;
  const max = Math.min(first.length, second.length);
  for (let overlap = max; overlap > 0; overlap--) {
    if (first.slice(-overlap) === second.slice(0, overlap)) {
      return first + second.slice(overlap);
    }
  }
  return first + second;
}

function textChannel(block: TextBlock): string {
  return block.channel ?? "final";
}

function canCompatibilityMatchText(block: TextBlock): boolean {
  // An empty live item may be a tool envelope, or a new assistant message
  // whose first delta has not arrived. Neither is evidence that an older
  // source message belongs to it, even if that is the only unmatched text.
  // Exact message identity is matched above this compatibility path.
  return block.text.length > 0;
}

function textAffinity(first: string, second: string): number {
  if (first === second) return Number.MAX_SAFE_INTEGER;
  if (first.includes(second) || second.includes(first)) {
    return Math.min(first.length, second.length);
  }
  const max = Math.min(first.length, second.length);
  for (let overlap = max; overlap > 0; overlap -= 1) {
    if (first.slice(-overlap) === second.slice(0, overlap)
        || second.slice(-overlap) === first.slice(0, overlap)) return overlap;
  }
  return 0;
}

function isFinalTextBlock(
  block: Block,
): block is TextBlock & { channel: "final" } {
  return block.kind === "text" && block.channel === "final";
}

type ProcessDetailState = NonNullable<Turn["processDetailState"]>;
type TurnDetailReason = NonNullable<Turn["detailReasons"]>[number];

function isLoadedDetailBlock(block: Block): boolean {
  return !isFinalTextBlock(block)
    && !isSyntheticReturnReceipt(block)
    && !(block.kind === "process" && block.processKind === "plan");
}

function statedProcessDetailState(turn: Turn): ProcessDetailState {
  if (turn.processDetailState) return turn.processDetailState;
  return (turn.detailEventCount ?? 0) > 0 ? "unknown" : "none";
}

function hasDeferredTurnDetail(turn: Turn): boolean {
  return statedProcessDetailState(turn) !== "none"
    || (turn.detailReasons?.length ?? 0) > 0
    || (turn.detailEventCount ?? 0) > 0;
}

function isExactClosedSegment(summary: Turn, detail: Turn): boolean {
  return summary.done
    && sharesExactTurnAlias(summary, detail);
}

/** Merge only same-revision process evidence. A concrete browser/detail
 * projection refines an opaque native summary, while an opaque refresh can
 * never erase an exact conclusion already learned for that revision. */
function mergedProcessDetailState(
  history: Turn,
  live: Turn,
  blocks: readonly Block[],
  repairEmptySteer = false,
): ProcessDetailState {
  if (blocks.some(isPresentableProcessBlock)) return "present";
  const historyState = statedProcessDetailState(history);
  const liveState = statedProcessDetailState(live);
  // Codex navigation may count an empty reasoning item as a process. Once a
  // complete closed read proved this exact answer has no process, repeating
  // that summary must not turn the empty projection into a failed disclosure.
  const page = live.detailProjection;
  if (historyState === "present" && history.detailEventCount === 1
      && live.processDetailState === "none" && live.detailLoaded
      && page?.liveSnapshot === false && page.segments.length > 0
      && !page.hasMore && !page.hasNewer && !page.capped
      && !page.blocks.some(isPresentableProcessBlock)
      && !live.liveSpillBlocks?.some(isPresentableProcessBlock)
      && history.done && live.done && sharesExactTurnAlias(history, live)
      && history.blocks.some(answer => isFinalTextBlock(answer) && answer.done
        && live.blocks.some(block => isFinalTextBlock(block) && block.done
          && answer.message_id === block.message_id && answer.text === block.text))) return "none";
  // Exact source emptiness can retire a metadata-only live/cache claim. An
  // accepted steer used to inherit its predecessor's process clock before the
  // native input arrived. Keep real retained process and unread detail pages;
  // neither an opaque summary nor a bounded empty page proves their absence.
  if (repairEmptySteer && history.processDetailState === "none"
      && !live.detailHasMore && !live.detailHasNewer
      && !live.detailProjection?.hasMore && !live.detailProjection?.hasNewer
      && !live.detailProjection?.blocks.some(isPresentableProcessBlock)
      && !live.liveSpillBlocks?.some(isPresentableProcessBlock)) return "none";
  // Visible process is immutable within one history revision. A later opaque
  // or final-only page may replace the currently retained block window, but it
  // cannot prove that a process observed on another page never existed.
  if (historyState === "present" || liveState === "present") return "present";
  if (historyState !== "unknown") return historyState;
  if (liveState !== "unknown") return liveState;
  return "unknown";
}

function mergedDetailReasons(
  history: Turn,
  live: Turn,
  processState: ProcessDetailState,
): TurnDetailReason[] {
  const reasons = new Set<TurnDetailReason>([
    ...(history.detailReasons ?? []),
    ...(live.detailReasons ?? []),
  ]);
  if (processState === "present") reasons.add("process");
  else if (processState === "none") reasons.delete("process");
  return [...reasons];
}

function earliestTimestamp(
  first: number | undefined,
  second: number | undefined,
): number | undefined {
  if (first == null) return second;
  if (second == null) return first;
  return Math.min(first, second);
}

function latestTimestamp(
  first: number | undefined,
  second: number | undefined,
): number | undefined {
  if (first == null) return second;
  if (second == null) return first;
  return Math.max(first, second);
}

function exceedsProcessBoundary(turn: Turn, stamp: number): boolean {
  if (turn.doneTs == null || stamp <= turn.doneTs) return false;
  // Older Codex wrappers stamped a steer fence with the native turn's start.
  // Keep a complete source interval, never an unpaired reconstruction stamp.
  const syntheticFence = turn.done && turn.doneTs === turn.ts && turn.durationMs == null
    && !turn.forkPointId && !turn.terminalSource && !turn.error && !turn.interrupted
    && turn.processStartedTs != null && turn.processStartedTs >= turn.doneTs
    && turn.processDoneTs != null && turn.processDoneTs - turn.processStartedTs >= 500;
  return !syntheticFence;
}

function trustworthyProcessStartedTs(turn: Turn): number | undefined {
  const started = turn.processStartedTs;
  const done = turn.processDoneTs;
  if (started == null) return undefined;
  if (exceedsProcessBoundary(turn, started)) return undefined;
  // Older projections assigned every hydrated native item the same parser
  // timestamp. Do not let that invalid zero interval combine with a newer
  // source witness and manufacture a duration stretching to refresh time.
  if (done != null && done - started < 500) return undefined;
  return started;
}

function trustworthyProcessDoneTs(turn: Turn): number | undefined {
  const started = turn.processStartedTs;
  const done = turn.processDoneTs;
  if (started == null || done == null || done - started < 500) {
    return undefined;
  }
  if (exceedsProcessBoundary(turn, done)) return undefined;
  return done;
}

function mergedProcessMetadata(
  history: Turn, live: Turn, processDetailState: ProcessDetailState,
) {
  return {
    processDetailState,
    detailReasons: mergedDetailReasons(history, live, processDetailState),
    processStartedTs: processDetailState === "present"
      ? earliestTimestamp(
          trustworthyProcessStartedTs(history), trustworthyProcessStartedTs(live))
      : undefined,
    processDoneTs: processDetailState === "present"
      ? latestTimestamp(
          trustworthyProcessDoneTs(history), trustworthyProcessDoneTs(live))
      : undefined,
  };
}

function processBlockMatches(
  history: Block[],
  live: Block[],
): Map<number, number> {
  const matches = new Map<number, number>();
  const usedHistory = new Set<number>();
  const historyProcessIndexes = history.flatMap((block, index) =>
    block.kind === "process" ? [index] : []);
  const liveProcessIndexes = live.flatMap((block, index) =>
    block.kind === "process" ? [index] : []);

  // Native item ids are authoritative regardless of process kind.
  for (const liveIndex of liveProcessIndexes) {
    const liveBlock = live[liveIndex] as ProcessBlock;
    const historyIndex = historyProcessIndexes.find((index) =>
      !usedHistory.has(index)
      && (history[index] as ProcessBlock).item_id === liveBlock.item_id);
    if (historyIndex == null) continue;
    matches.set(liveIndex, historyIndex);
    usedHistory.add(historyIndex);
  }

  // Rollout and live app-server projections may assign different item ids to
  // the same contextCompaction occurrence. Pair only that authoritative process
  // kind, and pair by occurrence instead of collapsing an entire native task:
  // one long task can compact more than once.
  const historyCompactions = new Map<string, number[]>();
  const liveCompactions = new Map<string, number[]>();
  for (const historyIndex of historyProcessIndexes) {
    if (usedHistory.has(historyIndex)) continue;
    const block = history[historyIndex] as ProcessBlock;
    if (block.processKind !== "compaction" || !block.turn_id) continue;
    const indexes = historyCompactions.get(block.turn_id) ?? [];
    indexes.push(historyIndex);
    historyCompactions.set(block.turn_id, indexes);
  }
  for (const liveIndex of liveProcessIndexes) {
    if (matches.has(liveIndex)) continue;
    const block = live[liveIndex] as ProcessBlock;
    if (block.processKind !== "compaction" || !block.turn_id) continue;
    const indexes = liveCompactions.get(block.turn_id) ?? [];
    indexes.push(liveIndex);
    liveCompactions.set(block.turn_id, indexes);
  }
  for (const [turnId, liveIndexes] of liveCompactions) {
    const historyIndexes = historyCompactions.get(turnId);
    if (!historyIndexes?.length) continue;
    const pairCount = Math.min(historyIndexes.length, liveIndexes.length);
    // Live is normally the current tail of a longer transcript projection.
    // When History has more occurrences, align that live tail to History's
    // tail. If live has more, its unmatched suffix is genuinely newer.
    const historyStart = historyIndexes.length - pairCount;
    for (let offset = 0; offset < pairCount; offset += 1) {
      const liveIndex = liveIndexes[offset];
      const historyIndex = historyIndexes[historyStart + offset];
      matches.set(liveIndex, historyIndex);
      usedHistory.add(historyIndex);
    }
  }
  return matches;
}

// The mode and token readings can arrive independently. Keep a complete
// measurement intact; never manufacture a pair from two different samples.
export function mergeCompactionSummary(first?: string | null, second?: string | null) {
  if (!first || !second || first === second) return first || second;
  const split = (text: string) => {
    const mode = /^(手动压缩|自动压缩)(?: · |$)/.exec(text);
    const usage = text.slice(mode?.[0].length ?? 0);
    const rank = usage.endsWith(" tokens") ? usage.includes(" → ") ? 3 : 2 : usage ? 1 : 0;
    return { mode: mode?.[1], usage, rank };
  };
  const a = split(first), b = split(second);
  return [a.mode || b.mode, b.rank > a.rank ? b.usage : a.usage].filter(Boolean).join(" · ");
}

function mergeBlocks(
  history: Block[],
  live: Block[],
  preserveLiveOpen: boolean,
  preferCompletedHistoryPayload = false,
  allowCompatibilityTextMatch = true,
  completedTextAuthority: "first" | "second" | "combine" = "first",
  settledCanonicalText = false,
): Block[] {
  const out = history.map((block) => ({ ...block }));
  const processMatches = processBlockMatches(history, live);
  // Native message identity is the only safe text overlap proof. Two separate
  // commentary items may intentionally contain identical text; content-based
  // matching silently deletes the later item and corrupts cache/detail/spill.
  const historyTextIndexes = out.flatMap((block, index) =>
    block.kind === "text" ? [index] : []);
  const matchedTextIndexes = new Set<number>();
  const exactTextMatches = new Map<number, number>();
  const reservedExactHistoryIndexes = new Set<number>();
  for (let liveIndex = live.length - 1; liveIndex >= 0; liveIndex -= 1) {
    const block = live[liveIndex];
    if (block.kind !== "text") continue;
    const historyIndex = historyTextIndexes.find((index) =>
      !reservedExactHistoryIndexes.has(index)
      && (out[index] as TextBlock).message_id === block.message_id);
    if (historyIndex == null) continue;
    exactTextMatches.set(liveIndex, historyIndex);
    reservedExactHistoryIndexes.add(historyIndex);
  }
  for (let liveIndex = 0; liveIndex < live.length; liveIndex += 1) {
    const block = live[liveIndex];
    if (block.kind === "process") {
      const historyIndex = processMatches.get(liveIndex);
      const existing = historyIndex == null
        ? undefined : out[historyIndex] as ProcessBlock;
      if (existing) {
        // A source-bound return remains authoritative when an older live/spill
        // copy still carries the title and arrival position from completion.
        const returnSource = isSyntheticReturnReceipt(existing)
          ? existing.returnAnchorId ? existing : block.returnAnchorId ? block : undefined
          : undefined;
        const returnMetadata = returnSource && compactReturnReceipt(returnSource);
        const origin = taskOrigin(existing) ?? taskOrigin(block);
        const sourceOrder = existing.sourceOrder ?? block.sourceOrder;
        // processBlockMatches also pairs compactions by occurrence while
        // their live status still has a temporary ID. Keep the paired slot.
        const pairedOrder = existing.item_id !== block.item_id ? existing.liveOrder : undefined;
        const historyLifecycle = {
          done: existing.done, phase: existing.phase, status: existing.status,
          title: existing.title, progress: existing.progress,
        };
        const keepHistoryPayload = preferCompletedHistoryPayload
          && existing.done && block.done;
        const plan = keepHistoryPayload
          ? existing.plan : block.plan ?? existing.plan;
        // A rollout can add the compaction input to a live reset reading.
        // Never transfer readings based on occurrence order alone.
        const bothCompactions = existing.processKind === "compaction" && block.processKind === "compaction";
        const sameCompaction = bothCompactions && existing.item_id === block.item_id
          && existing.turn_id === block.turn_id;
        const compaction = sameCompaction
          && existing.status === "succeeded" && block.status === "succeeded"
          ? { summary: mergeCompactionSummary(existing.summary, block.summary),
              duration_ms: existing.duration_ms ?? block.duration_ms } : undefined;
        if (!keepHistoryPayload) {
          if (bothCompactions && !sameCompaction) {
            delete existing.summary;
            delete existing.duration_ms;
          }
          Object.assign(existing, block);
        }
        if (origin) existing.input = { ...existing.input, task_origin: origin };
        if (compaction) Object.assign(existing, compaction);
        if (sourceOrder != null) existing.sourceOrder = sourceOrder;
        if (pairedOrder != null) existing.liveOrder = pairedOrder;
        if (returnMetadata) Object.assign(existing, returnMetadata);
        if (plan) existing.plan = plan.map((entry) => ({ ...entry }));
        // A completed transcript is authoritative over stale cache/live state.
        // Only the explicit in-flight-tail merge may reopen a synthetic history
        // boundary while the same live turn is genuinely still running.
        if (!preserveLiveOpen && historyLifecycle.done && !block.done) {
          Object.assign(existing, historyLifecycle);
        }
      } else {
        out.push({ ...block, plan: block.plan?.map((entry) => ({ ...entry })) });
      }
      continue;
    }
    if (block.kind === "tool") {
      const existing = out.find((candidate) => candidate.kind === "tool"
        && candidate.tool_use_id === block.tool_use_id) as ToolBlock | undefined;
      if (existing) {
        const sourceOrder = existing.sourceOrder ?? block.sourceOrder;
        const historyDone = existing.done;
        const historyResult = existing.result;
        const historyTitle = existing.title;
        const historyProgress = existing.progress;
        const keepHistoryPayload = preferCompletedHistoryPayload
          && existing.done && block.done;
        if (!keepHistoryPayload) Object.assign(existing, block);
        if (sourceOrder != null) existing.sourceOrder = sourceOrder;
        if (!preserveLiveOpen && historyDone && !block.done) {
          existing.done = true;
          if (historyResult) existing.result = historyResult;
          existing.title = historyTitle;
          existing.progress = historyProgress;
        }
      }
      else out.push({ ...block });
      continue;
    }
    let existingIndex = exactTextMatches.get(liveIndex);
    // Only complete history/live turn reconciliation owns this compatibility
    // fallback: those two projections already have an authoritative turn alias.
    // Detail/spill/cache windows do not carry overlap provenance, so equal text
    // there is never proof that two native items are the same occurrence.
    if (allowCompatibilityTextMatch && existingIndex == null
        && canCompatibilityMatchText(block)) {
      const candidates = historyTextIndexes.filter((index) => {
        const candidate = out[index] as TextBlock;
        return !matchedTextIndexes.has(index)
          && !reservedExactHistoryIndexes.has(index)
          && textChannel(candidate) === textChannel(block)
          && candidate.delivery === block.delivery
          && canCompatibilityMatchText(candidate);
      });
      let bestScore = 0;
      for (const index of candidates) {
        const score = textAffinity((out[index] as TextBlock).text, block.text);
        if (score > bestScore) {
          bestScore = score;
          existingIndex = index;
        }
      }
    }
    const existing = existingIndex == null
      ? undefined : out[existingIndex] as TextBlock;
    if (existing) {
      matchedTextIndexes.add(existingIndex!);
      const sameNativeMessage = existing.message_id === block.message_id;
      // A completed native item is immutable. For an exact stable message id,
      // the caller selects the source-backed payload: initial History keeps its
      // bounded canonical text, while an already-loaded detail page keeps its
      // complete text across a later summary refresh. This deliberately uses
      // identity and lifecycle only: content heuristics cannot distinguish a
      // replay duplicate from legitimate repeated prose or a truncated summary.
      existing.text = sameNativeMessage && existing.done && block.done
        ? completedTextAuthority === "first"
          ? existing.text
          : completedTextAuthority === "second"
            ? block.text
            : combineText(existing.text, block.text)
        : combineText(existing.text, block.text);
      existing.done = existing.done || block.done;
      if (sameNativeMessage) {
        // The exact native item may already have streamed before a summary
        // refresh. Keep its detached scope and clocks even when an older
        // projection omitted them; equal prose is not scope evidence.
        if (block.background === true) existing.background = true;
        if (block.startedTs != null) existing.startedTs ??= block.startedTs;
        if (block.doneTs != null) existing.doneTs ??= block.doneTs;
      }
      if (block.channel !== "unknown") existing.channel = block.channel;
      if (existing.sourceOrder == null && block.sourceOrder != null) {
        existing.sourceOrder = block.sourceOrder;
      }
      if (block.delivery === "async") {
        existing.delivery = "async";
        if (block.questions?.length) existing.questions = block.questions;
      }
      if (block.liveOrder != null) {
        existing.liveOrder = existing.liveOrder == null
          ? block.liveOrder : Math.min(existing.liveOrder, block.liveOrder);
      }
      // History parsers can regenerate an assistant item id. While this turn
      // is still open, future deltas continue targeting the live app-server id.
      // Keeping the history id here makes the next delta create a second block,
      // which then survives every focus-triggered History reconciliation.
      if (preserveLiveOpen) existing.message_id = block.message_id;
      if (block.stream_message_id) existing.stream_message_id ??= block.stream_message_id;
    } else if (settledCanonicalText && block.done) {
      // A settled Codex source page is authoritative for completed lightweight
      // text items. An older IndexedDB projection can carry a regenerated id,
      // while reconnect replay already carries the exact canonical id. Once
      // that exact sibling is reserved above, an identical completed local
      // block is the stale third projection, not a second native item. History
      // would contain both if both really existed, so this is deliberately
      // unavailable to running, paged, cache-only and Claude merges.
      const canonicalDuplicate = historyTextIndexes.some((index) => {
        if (!reservedExactHistoryIndexes.has(index)) return false;
        const candidate = out[index] as TextBlock;
        return candidate.done
          && textChannel(candidate) === textChannel(block)
          && candidate.delivery === block.delivery
          && candidate.text === block.text;
      });
      if (!canonicalDuplicate) out.push({ ...block });
    } else {
      out.push({ ...block });
    }
  }
  return out;
}

/** Combine a source-backed detail window with the bounded live tail.
 *
 * Detail pages can be fetched while a turn is still running. New stream frames
 * continue updating Turn.blocks, so rendering the projection alone would make
 * those later frames disappear until another history request. Merge by native
 * block identity and discard only the reducer's old presentation-only marker. */
export function mergeDetailWithLiveTail(
  detail: readonly Block[],
  live: readonly Block[],
  preferCompletedDetailPayload = false,
): Block[] {
  const withoutOldOmissionMarker = (block: Block) => !(
    block.kind === "process"
    && (block.item_id === "__cc_remote_earlier_process_omitted__"
      || block.item_id === "__cc_remote_detail_projection_capped__")
  );
  const filteredDetail = detail.filter(withoutOldOmissionMarker);
  const filteredLive = live.filter(withoutOldOmissionMarker);
  const merged = mergeBlocks(
    filteredDetail,
    filteredLive,
    true,
    preferCompletedDetailPayload,
    false,
    preferCompletedDetailPayload ? "first" : "combine",
  );

  // Spill archives and the bounded live row are two slices of one reducer
  // chronology. Compaction repair may rebase both slices together, so their
  // array concatenation is no longer chronological. If every merged block has
  // one finite unique order, use that complete proof for the final render.
  // Any source-only block without liveOrder deliberately keeps the existing
  // detail-first behavior below.
  // Return receipts are summary-only attribution, not execution events. They
  // can arrive without liveOrder after a completed response. Do not let that
  // metadata invalidate an otherwise complete native chronology, or the
  // summary's answer will render before the retained tools which produced it.
  const nativeMerged = merged.filter(block => !isSyntheticReturnReceipt(block));
  const withReceipts = (ordered: Block[]) => restoreReturnReceipts(ordered, merged);
  const mergedOrders = nativeMerged.map((block) => block.liveOrder);
  if (nativeMerged.length > 0
      && mergedOrders.every(
        (order): order is number => Number.isFinite(order),
      )
      && new Set(mergedOrders).size === nativeMerged.length) {
    return withReceipts([...nativeMerged].sort(
      (left, right) => left.liveOrder! - right.liveOrder!));
  }

  // Official Codex full/summary views can omit command/tool items while the
  // browser has already observed the complete interleaved live sequence. When
  // the source page is a subset of that live sequence, its array order is not a
  // chronology authority: using it first moves every missing tool behind the
  // commentary. Keep the source payload merge above, but paint in the complete
  // live order. A genuine source superset (normal paged detail + live tail)
  // retains its source order and simply appends the new tail as before.
  const nativeLive = filteredLive.filter(block => !isSyntheticReturnReceipt(block));
  const nativeDetail = filteredDetail.filter(block => !isSyntheticReturnReceipt(block));
  const liveIds = new Set(nativeLive.map(blockIdentity));
  const liveOrders = nativeLive.map((block) => block.liveOrder);
  if (nativeLive.length > 0
      && liveOrders.every((order): order is number => Number.isFinite(order))
      && new Set(liveOrders).size === nativeLive.length
      && liveIds.size === nativeLive.length
      && new Set(nativeDetail.map(blockIdentity)).size === nativeDetail.length
      && nativeDetail.every((block) => liveIds.has(blockIdentity(block)))) {
    const byId = new Map(nativeMerged.map((block) => [blockIdentity(block), block]));
    const ordered = [...nativeLive]
      .sort((left, right) => left.liveOrder! - right.liveOrder!)
      .flatMap((block) => {
        const key = blockIdentity(block);
        const resolved = byId.get(key);
        if (!resolved) return [];
        byId.delete(key);
        return [resolved];
      });
    return withReceipts([...ordered, ...byId.values()]);
  }
  // A summary retains return links even when the selected detail window starts
  // after them. Reinsert only missing metadata before its shared native anchor;
  // appending it after the answer would silently lose continuation attribution.
  if (!filteredLive.some(isSyntheticReturnReceipt)) {
    return orderCodexTaskReceipts(filteredDetail, filteredLive, merged);
  }
  const detailIds = new Set(filteredDetail.map(blockIdentity));
  return restoreReturnReceipts(merged.filter(block => !isSyntheticReturnReceipt(block)
    || detailIds.has(blockIdentity(block))), filteredLive);
}

type TurnIdentity = Pick<
  Turn,
  "id" | "clientMsgId" | "historyTurnId" | "forkPointId"
>;

function exactTurnAliases(turn: TurnIdentity): Set<string> {
  return new Set([
    turn.id,
    turn.clientMsgId,
    turn.historyTurnId,
  ].filter((value): value is string => !!value));
}

function sharesExactTurnAlias(first: TurnIdentity, second: TurnIdentity): boolean {
  const firstAliases = exactTurnAliases(first);
  return [...exactTurnAliases(second)].some((alias) => firstAliases.has(alias));
}

function nativeTaskIdentity(turn: Turn): string | undefined {
  return turn.liveTaskId ?? turn.forkPointId ?? turn.codexTurnId;
}

function historicalInterruptionError(history: Turn, previous: Turn): string | undefined {
  if (history.error != null) return history.error;
  // Native history knows the outcome, but a daemon replacement's cause exists
  // only on the control link. Keep it only for the exact interrupted task.
  const nativeId = nativeTaskIdentity(history);
  return history.done && history.interrupted
    && nativeId && nativeId === nativeTaskIdentity(previous)
    && codexTransportInterruption(previous.error) ? previous.error : undefined;
}

/** Restore observed control-link causes within the caller's validated history
 * revision/generation, without resurrecting rows or changing native outcomes. */
export function restoreTurnInterruptionCauses(
  summaries: Turn[], previous: readonly Turn[],
): Turn[] {
  const observed = previous.filter(turn => codexTransportInterruption(turn.error));
  if (!observed.length) return summaries;
  return summaries.map(summary => {
    if (!summary.done || !summary.interrupted || summary.error != null) return summary;
    const matches = observed.filter(turn => sharesExactTurnAlias(summary, turn)
      && nativeTaskIdentity(summary) === nativeTaskIdentity(turn));
    if (matches.length !== 1) return summary;
    const error = historicalInterruptionError(summary, matches[0]);
    return error ? { ...summary, error } : summary;
  });
}

function isIdleHistoryRecovery(turn: Turn): boolean {
  return turn.done
    && turn.interrupted === true
    && turn.error === UNKNOWN_TERMINAL_ERROR
    && (turn.terminalSource == null
      || turn.terminalSource === "idle_history_recovery");
}

function isUnownedReplayTurn(turn: Turn): boolean {
  return !turn.prompt
    && !turn.clientMsgId
    && !turn.historyTurnId
    && !turn.checkpointId
    && !turn.images?.length
    && !turn.imageRefs?.length
    && !turn.files?.length
    && turn.blocks.length > 0;
}

function isIdleHistoryRestartOrphan(turn: Turn): boolean {
  return isIdleHistoryRecovery(turn)
    && isUnownedReplayTurn(turn)
    && turn.blocks.every((block) => block.done);
}

function indexedBlockOwners(turns: readonly Turn[]): Map<string, Set<number>> {
  const result = new Map<string, Set<number>>();
  turns.forEach((turn, index) => {
    for (const block of turn.blocks) {
      const key = blockIdentity(block);
      const owners = result.get(key) ?? new Set<number>();
      owners.add(index);
      result.set(key, owners);
    }
  });
  return result;
}

function ownsProcessBlock(owners: Map<string, Set<number>>, index: number) {
  return (block: Block): boolean => {
    const declared = owners.get(blockIdentity(block));
    return !declared || declared.size !== 1 || declared.has(index);
  };
}

function retainOwnedTurnBlocks(turn: Turn, owned: (block: Block) => boolean): Turn {
  return {
    ...turn,
    blocks: turn.blocks.filter(owned),
    liveSpillBlocks: turn.liveSpillBlocks?.filter(owned),
    detailProjection: turn.detailProjection ? {
      ...turn.detailProjection,
      blocks: turn.detailProjection.blocks.filter(owned),
    } : undefined,
  };
}

/** An abandoned Codex stream can have its own message id and even a synthetic
 * end. Only an untruncated, successful source row for this exact user segment
 * can tell us which foreground answers survived. A shared task id alone is
 * ambiguous across steers. Never apply this to a running or cache-only read. */
export function reconcileCodexFinals(source: Turn, observed: Turn): Turn {
  if (!isExactClosedSegment(source, observed) || source.interrupted || source.error
      || source.terminalSource || source.detailReasons?.includes("answer_truncated")) return observed;
  const task = nativeTaskIdentity(source);
  const observedTask = nativeTaskIdentity(observed);
  if (task && observedTask && task !== observedTask) return observed;
  const foreground = (b: Block): b is TextBlock =>
    isFinalTextBlock(b) && b.delivery !== "async" && !b.background;
  const answers = source.blocks.filter(foreground);
  if (!answers.length || answers.some(b => !b.done || !b.text)) return observed;
  const ids = new Set(answers.map(b => b.message_id));
  // A disconnected client may have missed every replacement delta. Without
  // the same native task AND user segment, require a shared completed answer.
  if ((!task || task !== observedTask)
      && !observed.blocks.some(b => foreground(b) && b.done && ids.has(b.message_id))) {
    return observed;
  }
  // Missing the replacement can also mean missing both native end events.
  const keep = (b: Block) => !foreground(b) || ids.has(b.message_id);
  if (observed.blocks.every(keep) && (observed.liveSpillBlocks?.every(keep) ?? true)
      && (observed.detailProjection?.blocks.every(keep) ?? true)) return observed;
  return retainOwnedTurnBlocks(observed, keep);
}

function isSettledReplayTool(block: Block): block is ToolBlock {
  return block.kind === "tool" && !!block.tool_use_id && !block.background
    && block.done && block.result?.is_error === false
    && (block.result.exit_code == null || block.result.exit_code === 0)
    && (block.result.status == null || block.result.status === "succeeded");
}

/** A reconnect can start at tool_use, after the binding and even the
 * assistant envelope. TurnEnd closes the real user row. The separate tool
 * row then gets a synthetic lost-terminal error from idle History. */
function codexToolReplayCandidate(turns: Turn[], source: TurnIdentity) {
  const replay = turns.at(-1);
  if (!replay || turns.length < 2 || !isIdleHistoryRestartOrphan(replay)
      || replay.terminalSource !== "idle_history_recovery" || nativeTaskIdentity(replay)
      || replay.continuation || replay.timedTask || replay.sourceThreadId
      || replay.sessionMessages?.length || replay.fileChanges || replay.tokenUsage
      || replay.detailProjection?.segments.length || replay.liveSpillBlocks?.length || replay.liveBlocksSpilled
      || !replay.blocks.every(isSettledReplayTool)
      || replay.blocks[0].message_id !== replay.id) return;
  const owners = turns.filter(turn => sharesExactTurnAlias(turn, source));
  const [owner] = owners;
  if (owners.length !== 1 || owner === replay || !owner.done || owner.error || owner.interrupted
      || !nativeTaskIdentity(owner)
      || !(owner.prompt || owner.images?.length || owner.imageRefs?.length || owner.files?.length)
      || !owner.blocks.some(b => isFinalTextBlock(b) && b.done && b.text.trim()
        && b.delivery !== "async" && !b.background)) {
    return;
  }
  const calls = replay.blocks;
  const ids = new Set(calls.map(b => b.tool_use_id));
  if (ids.size !== calls.length || replay.detailProjection?.blocks.some(
    b => !isSettledReplayTool(b) || !ids.has(b.tool_use_id))) return;
  for (const other of turns) {
    if (other === replay || other === owner) continue;
    if (exactTurnAliases(other).has(replay.id) || [other.blocks, other.liveSpillBlocks,
      other.detailProjection?.blocks].some(blocks =>
      blocks?.some(b => b.kind === "tool" && ids.has(b.tool_use_id)))) return;
  }
  return { owner, calls, ids, replay };
}

/** Keep unverified data in the runtime, but don't paint a synthetic failure
 * during the automatic read. On mismatch or read failure it stays visible. */
export function pendingCodexToolReplay(turns: Turn[], newestId: string | null): string | undefined {
  const candidate = newestId && codexToolReplayCandidate(turns, { id: newestId });
  if (!candidate) return;
  const { owner, replay } = candidate;
  if (!owner.detailError && (owner.detailRestorePending || (owner.detailLoading
      && owner.detailAutoLoad === false && owner.detailRetryDirection === "initial"))) return replay.id;
}

/** A summary normally omits tool ids. Ask for just the canonical newest
 * detail page and retain the suffix until every call has a unique owner.
 * The live envelope id can differ from the one in the native transcript. */
export function reconcileCodexToolReplay(
  turns: Turn[], source: Turn, requestDetail = false,
): Turn[] {
  const candidate = codexToolReplayCandidate(turns, source);
  if (!candidate || source.error || source.interrupted) return turns;
  const { owner, calls, ids } = candidate;
  if (nativeTaskIdentity(source) && nativeTaskIdentity(source) !== nativeTaskIdentity(owner)) return turns;
  const projection = owner.detailProjection;
  const installed = !!projection?.segments.length && !projection.liveSnapshot;
  if (requestDetail && installed) {
    // Rendered blocks can include a provisional live tail. Require both
    // halves of each call in the retained native pages themselves.
    const uses = new Set<string>(), results = new Set<string>();
    for (const segment of projection.segments) {
      for (const event of segment.events) {
        if (event.type !== "tool_use" && event.type !== "tool_result") continue;
        if (!ids.has(event.tool_use_id)) continue;
        const seen = event.type === "tool_use" ? uses : results;
        if (seen.has(event.tool_use_id) || event.background
            || (event.type === "tool_result" && event.is_error)) return turns;
        seen.add(event.tool_use_id);
      }
    }
    if (uses.size !== ids.size || results.size !== ids.size) return turns;
  }
  const blocks = requestDetail && installed ? projection.blocks : source.blocks;
  const tools = new Map<string, ToolBlock>();
  for (const block of blocks) {
    if (block.kind !== "tool" || !ids.has(block.tool_use_id)) continue;
    if (tools.has(block.tool_use_id) || !isSettledReplayTool(block)) return turns;
    tools.set(block.tool_use_id, block);
  }
  if (tools.size !== ids.size) {
    if (!requestDetail || installed || !hasDeferredTurnDetail(source)
        || owner.detailLoading || owner.detailRestorePending || owner.detailLoaded
        || owner.detailError || owner.detailResetPending) return turns;
    return turns.map(turn => turn === owner ? { ...turn, detailRestorePending: true } : turn);
  }
  for (const block of calls) {
    const original = tools.get(block.tool_use_id)!;
    if (original.tool !== block.tool || (original.parent_id ?? null) !== (block.parent_id ?? null)
        || (original.result?.duration_ms != null && block.result?.duration_ms != null
          && original.result.duration_ms !== block.result.duration_ms)) return turns;
  }
  return turns.slice(0, -1);
}

function isCodexModerationMarker(block: Block, task: string): boolean {
  return block.kind === "process" && block.processKind === "safety"
    && block.turn_id === task && block.item_id === `moderation:${task}`;
}

/** A Codex moderation snapshot can be the first frame left in the replay
 * ring. Until the user binding arrives, its task id is a local row key, not
 * a GetTurnDetail cursor. A real steer or autonomous turn has its own anchor. */
function isCodexModerationReplay(turn: Turn): boolean {
  return isUnownedReplayTurn(turn) && !nativeTaskIdentity(turn)
    && !turn.done && !turn.error && !turn.interrupted && !turn.continuation
    && !turn.timedTask && !turn.sourceThreadId && !turn.sessionMessages?.length
    && !turn.fileChanges && !turn.detailProjection && !turn.liveSpillBlocks?.length
    && turn.blocks.some(block => isCodexModerationMarker(block, turn.id));
}

/** A short summary may omit the entire cached prefix. Retry the proof against
 * each accepted detail window, never against a union of unrelated live rows. */
export function reconcileCodexModerationReplay(
  turns: Turn[], source: Turn, activeOwnerId?: string | null,
): Turn[] {
  if (turns.length < 2) return turns;
  const owners = turns.filter(turn => sharesExactTurnAlias(turn, source));
  if (owners.length !== 1) return turns;
  const [owner] = owners;
  const task = nativeTaskIdentity(owner);
  if (!task || task === activeOwnerId || task === owner.id
      || !(owner.prompt || owner.images?.length || owner.imageRefs?.length || owner.files?.length)
      || (nativeTaskIdentity(source) && nativeTaskIdentity(source) !== task)) return turns;
  const replays = turns.filter(turn => turn.id === task);
  if (replays.length !== 1 || !isCodexModerationReplay(replays[0])) return turns;
  const [replay] = replays;

  // A native task may span several steers. Require a unique source item for
  // every block except the live-only moderation marker. Missing, conflicting
  // or partial evidence must leave the original row intact.
  const markerId = `process:moderation:${task}`;
  const keys = new Set(replay.blocks.map(blockIdentity));
  if (keys.size < 2 || keys.size !== replay.blocks.length) return turns;
  const proof = new Map(source.blocks.map(block => [blockIdentity(block), block]));
  if (proof.size !== source.blocks.length) return turns;
  for (const block of replay.blocks) {
    const key = blockIdentity(block);
    if (block.background || isFinalTextBlock(block)
        || (block.kind === "text" && (block.delivery || block.questions?.length))
        || (block.kind === "process" && block.turn_id && block.turn_id !== task)) return turns;
    if (key === markerId) continue;
    const original = proof.get(key);
    if (!original || original.background || isFinalTextBlock(original)
        || (original.kind === "text" && (original.delivery || original.questions?.length))
        || (original.kind === "process" && original.turn_id && original.turn_id !== task)
        || (block.done && !original.done)) return turns;
    if (block.kind === "tool") {
      if (original.kind !== "tool" || original.tool !== block.tool) return turns;
      // IndexedDB clips output to its remaining byte budget. Only structured
      // status, never a comparison of clipped text, can disprove the match.
      if (block.result && original.result?.is_error !== block.result.is_error) return turns;
      if (block.result?.exit_code != null && original.result?.exit_code != null
          && block.result.exit_code !== original.result.exit_code) return turns;
    }
  }
  for (const other of turns) {
    if (other === replay || other === owner) continue;
    if (exactTurnAliases(other).has(task) || [other.blocks, other.liveSpillBlocks,
      other.detailProjection?.blocks].some(blocks =>
      blocks?.some(block => keys.has(blockIdentity(block))))) return turns;
  }

  // Keep the live-only marker before its first proven source item. The normal
  // detail installer rebases the live chronology around that shared anchor.
  const marker = replay.blocks.find(block => blockIdentity(block) === markerId)!;
  const present = new Set([...owner.blocks, ...(owner.liveSpillBlocks ?? []),
    ...(owner.detailProjection?.blocks ?? [])].map(blockIdentity));
  let retained = owner;
  if (!present.has(markerId)) {
    const anchor = source.blocks.find(block => keys.has(blockIdentity(block))
      && blockIdentity(block) !== markerId)!;
    const anchorId = blockIdentity(anchor);
    const blocks = [...owner.blocks];
    const index = blocks.findIndex(block => blockIdentity(block) === anchorId);
    blocks.splice(Math.max(0, index), 0, { ...marker, liveOrder: undefined },
      ...(present.has(anchorId) ? [] : [cloneDetailBlock(anchor)]));
    retained = { ...owner, blocks };
  }
  return turns.filter(turn => turn !== replay).map(turn => turn === owner ? retained : turn);
}

/** Repair an already duplicated instant paint without promoting cached
 * content to server detail. A lone replay has no valid cursor of its own. */
export function restoreCodexReplayCache(turns: Turn[]): Turn[] {
  let restored = turns;
  for (const replay of turns) {
    if (!isCodexModerationReplay(replay)) continue;
    const owners = restored.filter(turn => nativeTaskIdentity(turn) === replay.id
      && (turn.historyTurnId || turn.clientMsgId));
    if (owners.length === 1) restored = reconcileCodexModerationReplay(restored, owners[0]);
    if (restored.includes(replay)) {
      restored = restored.map(turn => turn === replay ? {
        ...turn, detailEventCount: undefined, detailLoaded: undefined, detailRestorePending: false,
      } : turn);
    }
  }
  return restored;
}

/** A live snapshot can predate every tool in a subsequently closed Codex
 * segment. Keep the rendered blocks, but let opening the disclosure read
 * the settled page. The count is only a freshness hint for a live snapshot:
 * a closed read, a paged projection or a capped window must never loop. */
export function revalidateClosedDetail(turn: Turn): Turn {
  const projection = turn.detailProjection;
  if (!turn.done || !projection?.liveSnapshot || !turn.detailLoaded
      || turn.detailLoading || turn.processDetailState !== "present"
      || turn.detailHasMore || turn.detailHasNewer || projection?.capped
      || projection?.hasMore || projection?.hasNewer) return turn;
  const seen = new Set<string>();
  for (const blocks of [turn.blocks, projection?.blocks, turn.liveSpillBlocks]) {
    for (const block of blocks ?? []) {
      if (isPresentableProcessBlock(block)) seen.add(blockIdentity(block));
    }
  }
  if (seen.size >= Math.max(1, turn.detailEventCount ?? 0)) return turn;
  return { ...turn, detailLoaded: false };
}

/** A task-scoped live replay can land after a steer. Only a completed tool
 * in the predecessor's source page can prove that the open row's provisional
 * copy is redundant. Never discard an independently sourced page or a result
 * with different output. */
export function reconcileSteeredToolReplay(turns: Turn[], detail: Turn): Turn[] {
  const task = nativeTaskIdentity(detail);
  if (!task) return turns;
  const active = turns.filter(turn => !turn.done && nativeTaskIdentity(turn) === task);
  if (active.length !== 1) return turns;
  const [current] = active;
  const owner = turns.findIndex(turn => sharesExactTurnAlias(turn, detail));
  if (owner < 0 || owner >= turns.indexOf(current)) return turns;
  const settled = new Map(detail.blocks.flatMap(block =>
    block.kind === "tool" && block.done && block.result && !block.background
      ? [[block.tool_use_id, block] as const] : []));
  if (!settled.size) return turns;
  for (const block of current.detailProjection?.blocks ?? []) {
    if (block.kind === "tool") settled.delete(block.tool_use_id);
  }
  const keep = (block: Block) => {
    if (block.kind !== "tool" || !block.done || block.background) return true;
    const source = settled.get(block.tool_use_id);
    const result = block.result;
    if (!result || !source?.result) return true;
    return source.message_id !== block.message_id || source.tool !== block.tool
      || source.output !== block.output || source.diff !== block.diff
      || (Object.keys(result) as (keyof typeof result)[]).some(key =>
        result[key] !== source.result?.[key]);
  };
  const blocks = current.blocks.filter(keep);
  const liveSpillBlocks = current.liveSpillBlocks?.filter(keep);
  if (blocks.length === current.blocks.length
      && liveSpillBlocks?.length === current.liveSpillBlocks?.length) return turns;
  return turns.map(turn => turn === current ? { ...turn, blocks, liveSpillBlocks } : turn);
}

/** Weave two partial timelines around exact shared identities. Source-only
 * entries keep their source order; observed-only entries stay before their
 * next shared anchor instead of being appended after the entire summary. */
function anchoredOrder<T>(
  source: T[], observed: T[], identity: (item: T) => string,
): T[] {
  const sourceIds = new Set(source.map(identity));
  const observedIds = observed.map(identity);
  if (sourceIds.size !== source.length
      || new Set(observedIds).size !== observed.length) return source;
  const positions = new Map(observedIds.map((id, index) => [id, index]));
  let previous = -1;
  for (const item of source) {
    const position = positions.get(identity(item));
    if (position == null) continue;
    // Conflicting timelines cannot establish a common order.
    if (position <= previous) return source;
    previous = position;
  }
  if (previous < 0) return source;
  const ordered: T[] = [];
  let cursor = 0;
  for (const item of source) {
    const position = positions.get(identity(item));
    if (position != null) {
      while (cursor < position) {
        if (!sourceIds.has(observedIds[cursor])) ordered.push(observed[cursor]);
        cursor += 1;
      }
      cursor = position + 1;
    }
    ordered.push(item);
  }
  ordered.push(...observed.slice(cursor).filter(item => !sourceIds.has(identity(item))));
  return ordered;
}

/** Retain exact summary order around a Codex task receipt even when a legacy
 * archive omitted the receipt or restored detail only contains the process. */
function orderCodexTaskReceipts(source: Block[], observed: Block[], merged: Block[]): Block[] {
  if (!source.length || !observed.length
      || (!source.some(isCodexTaskReceipt) && !observed.some(isCodexTaskReceipt))) return merged;
  const ordered = anchoredOrder(source, observed, blockIdentity);
  const payloads = new Map(merged.map(block => [blockIdentity(block), block]));
  if (ordered.length !== merged.length || payloads.size !== merged.length) return merged;
  const aligned = ordered.map(block => payloads.get(blockIdentity(block)));
  return aligned.every(block => block != null) ? aligned : merged;
}

function compactionTurnAliases(turn: Turn): Set<string> {
  return new Set(turn.blocks.flatMap((block) =>
    block.kind === "process"
      && block.processKind === "compaction"
      && block.turn_id
      ? [block.turn_id]
      : []));
}

function manualCompactionKeys(turn: Turn): Set<string> {
  if (!/^\/compact(?:\s|$)/.test(turn.prompt)) return new Set();
  return new Set(turn.blocks.flatMap((block) => {
    // The receipt survives summary pagination, which defers the process block.
    // Its id is derived from the native boundary UUID on both live/history.
    if (block.kind === "text"
        && /^compact-result-[a-f0-9]{24}$/.test(block.message_id)) {
      return [`receipt:${block.message_id}`];
    }
    return block.kind === "process" && block.processKind === "compaction"
      && block.status === "succeeded" && block.phase === "end"
      ? [`boundary:${block.item_id}`] : [];
  }));
}

function sharesManualCompaction(history: Turn, live: Turn): boolean {
  const keys = manualCompactionKeys(history);
  return keys.size > 0 && [...manualCompactionKeys(live)].some(key => keys.has(key));
}

function sharesCompactionTurnAlias(history: Turn, live: Turn): boolean {
  // Official Codex history keeps the visible user-message id as the row id and
  // exposes the enclosing native task as forkPointId. A live compaction marker
  // carries that native task id before the user-message binding can arrive.
  // This native alias is safe only for compaction: ordinary process rows from
  // multiple steered segments intentionally share one enclosing task id.
  // The prompt guard is equally important: compaction and two steered prompts
  // may all share that task id, but they are still distinct visible rows.
  if (history.prompt !== live.prompt) return false;
  const historyAliases = new Set([
    ...exactTurnAliases(history),
    ...compactionTurnAliases(history),
    history.forkPointId,
  ].filter((value): value is string => !!value));
  const liveAliases = new Set([
    ...exactTurnAliases(live),
    ...compactionTurnAliases(live),
    live.forkPointId,
  ].filter((value): value is string => !!value));
  return [...compactionTurnAliases(live)].some(
    (alias) => historyAliases.has(alias),
  ) || [...compactionTurnAliases(history)].some(
    (alias) => liveAliases.has(alias),
  );
}

/** A bounded Claude page can start inside a completed response after compact.
 * The first tool UUID then doubles as the apparent row id. Only reuse an
 * unambiguous user checkpoint ending at that exact native terminal. */
export function restoreClaudeHeadOwner(page: Turn[], known: readonly Turn[]): Turn[] {
  const first = page[0];
  if (!first?.done || first.doneTs == null || first.id !== first.forkPointId
      || first.clientMsgId || first.checkpointId || first.historyTurnId || first.prompt || first.continuation
      || first.images?.length || first.imageRefs?.length || first.files?.length
      || first.detailReasons?.includes("image_deferred")
      || first.detailReasons?.includes("prompt_truncated")) return page;
  const candidates = known.filter(turn => turn.forkPointId === first.id);
  const owner = candidates[0];
  if (candidates.length !== 1 || !owner.done || owner.doneTs !== first.doneTs
      || !owner.checkpointId || owner.checkpointId === first.id
      || owner.checkpointId !== (owner.historyTurnId ?? owner.id)
      || page.some(turn => sharesExactTurnAlias(turn, owner))) return page;
  // Keep the complete summary, including its original image/detail lookup,
  // before alias matching and ordering or the rail will see a new question.
  return [owner, ...page.slice(1)];
}

function sameTurnIdentity(history: Turn, live: Turn): boolean {
  if (sharesExactTurnAlias(history, live)) return true;
  // Claude may not echo the manual command's native user UUID live. A proven
  // completed boundary still identifies that exact execution, never its prose.
  if (sharesManualCompaction(history, live)) return true;
  // Codex may emit contextCompaction before the clean user/message binding.
  // The process event then carries the only native identity available to the
  // optimistic row. Treat that one authoritative marker as a turn alias, but
  // never generalize ordinary process turn ids: multiple steered narrative
  // segments legitimately share one native task id.
  if (sharesCompactionTurnAlias(history, live)) return true;
  // Automatic/goal continuations have no user message. Live uses the app-server
  // turn id as its empty anchor, while rollout history may use the first
  // assistant item id; TurnEnd still supplies the same authoritative branch id.
  if (history.forkPointId && live.forkPointId
      && history.forkPointId === live.forkPointId) return true;
  return history.forkPointId === live.id || live.forkPointId === history.id;
}

function sameTurn(history: Turn, live: Turn): boolean {
  return sameTurnIdentity(history, live);
}

function sameLegacyCachedTurn(summary: Turn, cached: Turn): boolean {
  if (sameTurnIdentity(summary, cached)) return true;
  if (!summary.prompt || summary.prompt !== cached.prompt) return false;
  // CACHE_VER migrations may predate clientMsgId/historyTurnId. Keep this
  // compatibility only while restoring a one-to-one completed cache row;
  // ordinary history/live reconciliation must never infer identity from text.
  if (summary.ts == null || cached.ts == null) return false;
  return Math.abs(summary.ts - cached.ts) <= 3000;
}

export function historyContainsTurn(history: Turn[], live: Turn): boolean {
  return history.some((turn) => sameTurn(turn, live));
}

function cloneDetailBlock(block: Block): Block {
  if (block.kind === "process") {
    return {
      ...block,
      input: block.input ? { ...block.input } : block.input,
      plan: block.plan?.map((entry) => ({ ...entry })),
    };
  }
  if (block.kind === "tool") {
    return {
      ...block,
      input: { ...block.input },
      result: block.result ? { ...block.result } : block.result,
    };
  }
  return { ...block };
}

/** A completed authoritative summary is the terminal fence for provisional
 * detail restored from IndexedDB.  The cache may have been written between a
 * child start and its final update; replaying that open bit after refresh makes
 * an hour-old answer show a permanently animated "处理中" spark. */
export type CachedDetailAuthority = "provisional" | "running" | "idle";

function cloneSettledCachedDetailBlock(
  block: Block,
  summary: Turn,
  preserveOpenPlans: boolean,
): Block {
  const cloned = cloneDetailBlock(block);
  if (cloned.kind === "text") {
    cloned.done = true;
  } else if (cloned.kind === "process" && !cloned.done
      && !(preserveOpenPlans && cloned.processKind === "plan")) {
    cloned.done = true;
    if (!cloned.status || cloned.status === "running") {
      cloned.status = summary.interrupted
        ? "interrupted" : summary.error ? "failed" : "succeeded";
    }
  } else if (cloned.kind === "tool" && !cloned.done) {
    cloned.done = true;
    cloned.result ??= {
      content: cloned.output ?? "",
      is_error: !!summary.interrupted || !!summary.error,
      status: summary.interrupted
        ? "interrupted" : summary.error ? "failed" : "succeeded",
    };
  }
  return cloned;
}

/** Repair the one pre-v36 cache shape which treated every task correlation as
 * a clickable Agent. A real Agent process is parented by an Agent/Task tool;
 * an explicitly observed non-Agent parent is therefore safe to demote. When
 * the parent shell was evicted, retain the block unchanged and let canonical
 * TurnDetail replace it instead of guessing. */
function repairCachedAgentClassification(blocks: readonly Block[]): Block[] {
  const parentTools = new Map<string, ToolBlock>();
  for (const block of blocks) {
    if (block.kind === "tool") parentTools.set(block.tool_use_id, block);
  }
  return blocks.map((block) => {
    if (block.kind !== "process" || block.processKind !== "agent"
        || !block.parent_id) return block;
    const parent = parentTools.get(block.parent_id);
    if (!parent) return block;
    const tool = parent.tool.toLowerCase();
    if (parent.category === "agent" || tool === "agent" || tool === "task") {
      return block;
    }
    return {
      ...block,
      processKind: "task",
      title: block.title === "协作代理" ? "后台任务" : block.title,
      background: true,
    };
  });
}

/** Paint only heavyweight blocks from a same-revision/generation browser
 * cache over an authoritative summary row.
 *
 * The summary remains authoritative for prompt/final/lifecycle. Cached process
 * is deliberately marked provisional and owns no source segments; the next
 * accepted TurnDetail page replaces it rather than merging stale events into
 * the transcript projection.
 */
function installCachedDetailRestore(
  summary: Turn,
  cached: Turn,
  authority: CachedDetailAuthority,
  activeOwnerId: string | null,
): Turn {
  if (!summary.done || !cached.done || summary.detailLoaded
      || summary.detailProjection
      || statedProcessDetailState(summary) === "none") return summary;
  const source = cached.detailProjection?.blocks ?? cached.blocks;
  // Claude continuation answers are also process boundaries. Removing every
  // answer from a cached ordered projection groups all later thinking/tools
  // into its first continuation. Reuse only exact, currently authoritative
  // summary answers in those slots; never revive cached answer payloads.
  const responseAnswers = summary.responseProcesses?.some(row => row.background)
    ? new Map(summary.blocks.filter(isFinalTextBlock).map(block => [block.message_id, block]))
    : new Map<string, TextBlock>();
  // A session-wide running bit is not turn ownership. The next task may have
  // started before its UserMsg/TurnBinding while a same-revision cache row from
  // the completed predecessor is still arriving. Preserve a cached open Plan
  // only when both sides of this exact restore name the current live owner.
  const preserveOpenPlans = authority === "provisional"
    || (authority === "running" && !!activeOwnerId
      && exactTurnAliases(summary).has(activeOwnerId)
      && exactTurnAliases(cached).has(activeOwnerId));
  const blocks = repairCachedAgentClassification(
    source.flatMap((block): Block[] => {
      if (isSyntheticReturnReceipt(block)) return [];
      if (!isFinalTextBlock(block)) return [block];
      const answer = responseAnswers.get(block.message_id);
      return answer ? [{ ...answer }] : [];
    }),
  ).map((block) => cloneSettledCachedDetailBlock(
    block, summary, preserveOpenPlans));
  if (blocks.length === 0) return summary;
  const processDetailState = mergedProcessDetailState(
    summary, cached, blocks);
  return {
    ...summary,
    ...mergedProcessMetadata(summary, cached, processDetailState),
    detailLoaded: false,
    detailLoading: false,
    detailError: undefined,
    detailRetryBefore: undefined,
    detailRetryDirection: undefined,
    detailProjection: {
      // Empty segments distinguish instant-paint cache from authoritative
      // cursor pages. installTurnDetailProjectionPage then replaces this
      // visible block list with the first accepted server page.
      segments: [],
      blocks,
      capped: cached.detailProjection?.capped ?? false,
      hasMore: false,
      oldestCursor: null,
      hasNewer: false,
      newerCursor: null,
    },
    detailHasMore: false,
    detailOldestCursor: null,
    detailHasNewer: false,
    detailNewerCursor: null,
    detailAutoLoad: false,
    // Cache paint is already useful and remains explicitly provisional. Do not
    // turn entering a completed session into a background detail fetch or an
    // automatic disclosure; the user's first click requests the canonical page.
    detailRestorePending: false,
    detailRestoreIncomplete: false,
    detailRestoreOpen: false,
  };
}

/** Keep heavyweight process which this browser painted from the live stream
 * visible across the first authoritative summary after completion/interrupt.
 *
 * This path is intentionally stricter than cache migration: only exact native
 * identity aliases match, and the summary remains authoritative for prompt,
 * final text, lifecycle, and ordering. The caller scopes observedTurns to one
 * accepted history revision/generation, so rollback cannot resurrect a row.
 */
export function restoreObservedLiveTurnDetails(
  summaries: Turn[],
  observedTurns: readonly Turn[],
): Turn[] {
  const observedMatches = new Array<number>(summaries.length).fill(-1);
  const usedObserved = new Set<number>();
  const itemOwners = indexedBlockOwners(summaries);
  const reserveMatches = (
    predicate: (summary: Turn, observed: Turn) => boolean,
  ) => {
    // A steered Codex task owns several visible user segments which all share
    // one forkPointId. Reserve exact per-segment identities across the complete
    // suffix before that native-task compatibility alias can claim any row.
    // Match newest-to-newest so a legacy projection without exact user ids
    // still preserves the narrative segment order.
    for (let summaryIndex = summaries.length - 1; summaryIndex >= 0;
      summaryIndex -= 1) {
      if (observedMatches[summaryIndex] >= 0) continue;
      for (let observedIndex = observedTurns.length - 1;
        observedIndex >= 0; observedIndex -= 1) {
        if (usedObserved.has(observedIndex)
            || !predicate(summaries[summaryIndex], observedTurns[observedIndex])) {
          continue;
        }
        observedMatches[summaryIndex] = observedIndex;
        usedObserved.add(observedIndex);
        break;
      }
    }
  };
  reserveMatches(sharesExactTurnAlias);
  reserveMatches(sameTurnIdentity);

  const restored = [...summaries];
  for (let summaryIndex = restored.length - 1; summaryIndex >= 0;
    summaryIndex -= 1) {
    const summary = restored[summaryIndex];
    const observedIndex = observedMatches[summaryIndex];
    if (observedIndex < 0) continue;
    const observed = observedTurns[observedIndex];
    if (!summary.done || !observed.done || summary.detailLoaded
        || summary.detailProjection) continue;
    const sourceWithArchive = mergeDetailWithLiveTail(
      observed.detailProjection?.blocks ?? [],
      observed.liveSpillBlocks ?? [],
      true,
    );
    const source = mergeDetailWithLiveTail(
      sourceWithArchive,
      observed.blocks,
      true,
    );
    const owned = ownsProcessBlock(itemOwners, summaryIndex);
    const blocks = source.filter((block) => owned(block)
        && !isFinalTextBlock(block)
        && !isSyntheticReturnReceipt(block)
        && (block.kind !== "text" || block.text.length > 0))
      .map(cloneDetailBlock);
    if (blocks.length === 0) continue;
    const processDetailState = mergedProcessDetailState(
      summary, observed, blocks);
    restored[summaryIndex] = {
      ...summary,
      ...mergedProcessMetadata(summary, observed, processDetailState),
      detailLoaded: false,
      detailLoading: false,
      detailError: undefined,
      detailProjection: {
        segments: [],
        blocks,
        capped: observed.detailProjection?.capped ?? false,
        hasMore: false,
        oldestCursor: null,
        hasNewer: false,
        newerCursor: null,
      },
      detailHasMore: false,
      detailOldestCursor: null,
      detailHasNewer: false,
      detailNewerCursor: null,
      detailAutoLoad: false,
      detailRestorePending: false,
      detailRestoreIncomplete: false,
      detailRestoreOpen: false,
    };
  }
  return restored;
}

/** Reconcile cached process with canonical summary identities without
 * resurrecting a completed row which authoritative History removed. The
 * authority describes the enclosing native task, not the summary row's own
 * completed bit: a neutral steer row may be done while its Plan remains live. */
export function restoreCachedTurnDetails(
  summaries: Turn[],
  cachedTurns: readonly Turn[],
  authority: CachedDetailAuthority,
  activeOwnerId: string | null = null,
): Turn[] {
  const matches = new Array<number>(summaries.length).fill(-1);
  const usedCached = new Set<number>();

  const reserveMatches = (
    predicate: (summary: Turn, cached: Turn) => boolean,
  ) => {
    for (let summaryIndex = summaries.length - 1; summaryIndex >= 0;
      summaryIndex -= 1) {
      if (matches[summaryIndex] >= 0) continue;
      for (let cachedIndex = cachedTurns.length - 1;
        cachedIndex >= 0; cachedIndex -= 1) {
        if (usedCached.has(cachedIndex)
            || !predicate(summaries[summaryIndex], cachedTurns[cachedIndex])) {
          continue;
        }
        matches[summaryIndex] = cachedIndex;
        usedCached.add(cachedIndex);
        break;
      }
    }
  };
  // A steered native task gives every visible segment the same forkPointId.
  // Reserve exact user/client identities for the full suffix before using that
  // broad compatibility alias, otherwise one segment can consume another's
  // cached process and make the original tools appear to vanish.
  reserveMatches(sharesExactTurnAlias);
  reserveMatches(sameTurnIdentity);

  // Older optimistic caches may legitimately have a different id. Keep that
  // compatibility one-to-one and choose the closest timestamp so repeated
  // prompts cannot all reuse the first eligible cache row.
  for (let summaryIndex = 0; summaryIndex < summaries.length; summaryIndex += 1) {
    if (matches[summaryIndex] >= 0) continue;
    const summary = summaries[summaryIndex];
    let bestIndex = -1;
    let bestDistance = Number.POSITIVE_INFINITY;
    for (let cachedIndex = 0; cachedIndex < cachedTurns.length;
      cachedIndex += 1) {
      if (usedCached.has(cachedIndex)) continue;
      const candidate = cachedTurns[cachedIndex];
      if (!sameLegacyCachedTurn(summary, candidate)) continue;
      const distance = Math.abs((summary.ts ?? 0) - (candidate.ts ?? 0));
      if (distance >= bestDistance) continue;
      bestIndex = cachedIndex;
      bestDistance = distance;
    }
    if (bestIndex < 0) continue;
    matches[summaryIndex] = bestIndex;
    usedCached.add(bestIndex);
  }

  const restored = [...summaries];
  for (let summaryIndex = restored.length - 1; summaryIndex >= 0;
    summaryIndex -= 1) {
    const cachedIndex = matches[summaryIndex];
    if (cachedIndex < 0) continue;
    const summary = restored[summaryIndex];
    const installed = installCachedDetailRestore(
      summary, cachedTurns[cachedIndex], authority, activeOwnerId);
    const error = historicalInterruptionError(summary, cachedTurns[cachedIndex]);
    restored[summaryIndex] = error === installed.error
      ? installed : { ...installed, error };
  }
  return restored;
}

function successfulClaudeContinuation(success: Turn, failed: Turn): boolean {
  return !!success.checkpointId && success.done && !success.error && !success.interrupted
    && sharesExactTurnAlias(success, failed)
    && !!(failed.error || failed.interrupted)
    && success.doneTs != null && failed.doneTs != null && success.doneTs >= failed.doneTs
    && success.blocks.some((block) => block.kind === "text" && block.done
      && block.background === true && block.channel === "final"
      && block.message_id === success.forkPointId);
}

function mergeTurn(
  history: Turn,
  live: Turn,
  preserveLiveOpen = false,
  completedTextAuthority: "first" | "second" | "combine" = "first",
  settledCanonicalText = false,
  preserveCompleteLiveOrder = false,
  repairEmptySteer = false,
): Turn {
  if (settledCanonicalText) live = reconcileCodexFinals(history, live);
  const historyImageRefs = history.imageRefs?.length
    ? history.imageRefs : undefined;
  // A matched transcript row keeps its native lookup identity even when the
  // visible row adopts an optimistic browser id. Detail and image reads both
  // target that history id; tying it only to imageRefs makes an attachment-free
  // alias lose GetTurnDetail authority after the merge.
  // Older clients could cache a Claude tool UUID as the lookup id of a
  // photo. A fresh native user checkpoint repairs that exact stale alias.
  const staleFork = history.checkpointId === history.id && history.forkPointId
    && history.forkPointId !== history.id && live.historyTurnId === history.forkPointId;
  const historyTurnId = history.historyTurnId
    ?? (history.id !== live.id ? history.id : staleFork ? undefined : live.historyTurnId);
  const detailProjection = live.detailProjection ?? history.detailProjection;
  const terminalSource = live.terminalSource ?? history.terminalSource;
  // A repaired source page (or an exact live Result retained across an older
  // page) may settle a later Claude response in the same human row. Old failed
  // cache state must not overwrite that terminal. Never infer success from
  // mere text, a task receipt, an open snapshot, or an older response.
  const recovered = successfulClaudeContinuation(history, live) ? history
    : successfulClaudeContinuation(live, history) ? live : undefined;
  // preserveLiveOpen only says that a live projection overlaps the newest
  // source row. It is not authority to erase a real interrupted/failed source
  // terminal. Compact continuation is proven later from the wrapper's exact
  // native-id fence and may then reopen that terminal deliberately.
  const liveOwnsLifecycle = preserveLiveOpen
    && history.interrupted !== true
    && history.error == null;
  const mergedBlocks = mergeBlocks(
    anchorClaudeReturnReceipts(history.blocks),
    live.blocks,
    preserveLiveOpen,
    false,
    true,
    completedTextAuthority,
    settledCanonicalText,
  );
  // A compact head may omit an intermediate receipt. Keep it before the
  // matching answer so a closed turn never paints a phantom continuation.
  const blocks = history.done && live.done
    ? orderCodexTaskReceipts(history.blocks, live.blocks, mergedBlocks) : mergedBlocks;
  const processDetailState = mergedProcessDetailState(
    history, live, blocks, repairEmptySteer);
  const processMetadata = mergedProcessMetadata(
    history, live, processDetailState);
  // A Plan is durable session-level progress and ChatView may lift it into the
  // composer-adjacent progress strip.  It therefore cannot prove that this
  // turn's heavyweight process projection is still resident: treating a lone
  // Plan as loaded detail leaves no inline process after that lift and hides
  // the server-advertised collapsed "已处理" affordance. Synthetic return
  // receipts are summary attribution and likewise prove no loaded detail.
  const hasLoadedDetailPayload = blocks.some(isLoadedDetailBlock);
  // Restored cache/live process blocks can paint immediately, but do not
  // count as an accepted detail page until a source segment is installed.
  const hasDetailProjection = !!detailProjection?.segments.length;
  // A completed background reply is still one ordered response. A lightweight
  // summary retains its final answer but omits the preceding tools/reasoning;
  // appending that retained live detail after the answer invents another empty
  // continuation. Keep the witnessed order after completion and cache refresh,
  // under the same exact-identity/complete-order checks as an active live tail.
  const detachedAnswer = history.blocks.some(block =>
    isFinalTextBlock(block) && block.background === true);
  if (preserveCompleteLiveOrder || detachedAnswer) {
    // Summary-only return metadata cannot participate in, or invalidate, the
    // native ordering proof. Reattach it around the resolved native anchors.
    const source = history.blocks.filter(block => !isSyntheticReturnReceipt(block));
    const observedBlocks = live.blocks.filter(block => !isSyntheticReturnReceipt(block));
    const nativeBlocks = blocks.filter(block => !isSyntheticReturnReceipt(block));
    const historyIds = source.map(blockIdentity);
    const liveOrders = observedBlocks.map((block) => block.liveOrder);
    const liveIds = new Set(observedBlocks.map(blockIdentity));
    const mergedIds = nativeBlocks.map(blockIdentity);
    if (liveOrders.every((order): order is number => Number.isFinite(order))
        && new Set(liveOrders).size === observedBlocks.length
        && liveIds.size === observedBlocks.length
        && new Set(historyIds).size === historyIds.length
        && new Set(mergedIds).size === mergedIds.length) {
      const byId = new Map(nativeBlocks.map((block) => [blockIdentity(block), block]));
      const observed = [...observedBlocks]
        .sort((left, right) => left.liveOrder! - right.liveOrder!);
      const ordered = anchoredOrder(source, observed, blockIdentity);
      // Compatibility matching may replace ids. Reorder only an exact union;
      // never discard unmatched payload or infer anchors from matching text.
      if (ordered.length === nativeBlocks.length
          && ordered.every(block => byId.has(blockIdentity(block)))) {
        blocks.splice(0, blocks.length,
          ...restoreReturnReceipts(
            ordered.map(block => byId.get(blockIdentity(block))!), blocks));
      }
    }
  }
  return {
    ...history,
    id: live.id,
    clientMsgId: history.clientMsgId ?? live.clientMsgId,
    timedTask: history.timedTask ?? live.timedTask,
    sourceThreadId: history.sourceThreadId ?? live.sourceThreadId,
    sessionMessages: history.sessionMessages ?? live.sessionMessages,
    claudeQuestions: history.claudeQuestions ?? live.claudeQuestions,
    historyTurnId,
    forkPointId: recovered?.forkPointId ?? history.forkPointId ?? live.forkPointId,
    forkAvailable: history.forkAvailable ?? live.forkAvailable,
    checkpointId: history.checkpointId ?? live.checkpointId,
    continuation: history.continuation ?? live.continuation,
    responseProcesses: history.responseProcesses ?? live.responseProcesses,
    prompt: history.prompt || live.prompt,
    blocks,
    // A transcript has no ResultMessage, so its EOF is represented by a
    // synthetic TurnEnd.  While this same live tail is still running, that
    // marker is only a snapshot boundary and must not close the turn early.
    done: liveOwnsLifecycle ? live.done : history.done || live.done,
    interrupted: recovered ? undefined : liveOwnsLifecycle
      ? live.interrupted : history.interrupted || live.interrupted,
    error: recovered ? undefined : live.error ?? history.error,
    ...(terminalSource ? { terminalSource: recovered ? undefined : terminalSource } : {}),
    progress: liveOwnsLifecycle ? live.progress : undefined,
    // A summary page replaces optimistic inline image bodies with canonical,
    // payload-free references. Retaining both makes ChatView lay out the same
    // attachment twice and leaves a large placeholder below the visible image.
    images: historyImageRefs ? undefined : live.images ?? history.images,
    imageRefs: historyImageRefs ?? live.imageRefs ?? history.imageRefs,
    files: live.files ?? history.files,
    fileChanges: liveOwnsLifecycle ? live.fileChanges ?? history.fileChanges : history.fileChanges ?? live.fileChanges,
    fileChangesTurnId: liveOwnsLifecycle
      ? live.fileChangesTurnId ?? history.fileChangesTurnId
      : history.fileChangesTurnId ?? live.fileChangesTurnId,
    ts: Math.min(history.ts ?? Number.MAX_SAFE_INTEGER,
      live.ts ?? Number.MAX_SAFE_INTEGER) === Number.MAX_SAFE_INTEGER
      ? undefined
      : Math.min(history.ts ?? Number.MAX_SAFE_INTEGER,
          live.ts ?? Number.MAX_SAFE_INTEGER),
    doneTs: liveOwnsLifecycle
      ? live.doneTs
      : Math.max(history.doneTs ?? 0, live.doneTs ?? 0) || undefined,
    dshTurn: history.dshTurn ?? live.dshTurn,
    durationMs: recovered ? recovered.durationMs
      : history.durationMs === 0 && (live.durationMs ?? 0) > 0
        ? live.durationMs
        : history.durationMs ?? live.durationMs,
    ...processMetadata,
    ...(processDetailState === "none" && history.processDetailState === "present"
      ? { detailEventCount: 0 } : {}),
    // Detail is a monotonic, revision-bound local projection. A later summary
    // may legitimately contain no heavyweight blocks; it must not erase pages
    // which the user already expanded in this same revision.
    detailProjection,
    // A summary which still advertises deferred events cannot inherit a stale
    // `detailLoaded=true` bit after the corresponding browser projection was
    // evicted or invalidated.  That contradictory state hides the collapsed
    // process affordance entirely (the final answer remains, but "已处理"
    // disappears).  Keep loaded monotonic only while there is an actual detail
    // projection or visible turn-detail payload to justify it. A standalone
    // Plan is intentionally not such payload because it renders outside the
    // turn timeline.
    detailLoaded: !!(hasDetailProjection
      || (live.detailLoaded || history.detailLoaded)
        && (hasLoadedDetailPayload || !hasDeferredTurnDetail(history))),
    detailLoading: live.detailLoading ?? history.detailLoading,
    detailRequestedLive: live.detailRequestedLive ?? history.detailRequestedLive,
    detailError: processDetailState === "none" && processMetadata.detailReasons.length === 0
      ? undefined : live.detailError ?? history.detailError,
    detailResetPending:
      live.detailResetPending ?? history.detailResetPending,
    detailHasMore: detailProjection
      ? detailProjection.hasMore
      : live.detailHasMore ?? history.detailHasMore,
    detailOldestCursor: detailProjection
      ? detailProjection.oldestCursor
      : live.detailOldestCursor ?? history.detailOldestCursor,
    detailHasNewer: detailProjection
      ? detailProjection.hasNewer
      : live.detailHasNewer ?? history.detailHasNewer,
    detailNewerCursor: detailProjection
      ? detailProjection.newerCursor
      : live.detailNewerCursor ?? history.detailNewerCursor,
    detailAutoLoad: live.detailAutoLoad ?? history.detailAutoLoad,
    liveBlocksSpilled:
      live.liveBlocksSpilled ?? history.liveBlocksSpilled,
    liveSpilledBlockCount: Math.max(
      live.liveSpilledBlockCount ?? 0,
      history.liveSpilledBlockCount ?? 0,
    ) || undefined,
    liveSpillBlocks: live.liveSpillBlocks ?? history.liveSpillBlocks,
    liveSpillRefreshCount: Math.max(
      live.liveSpillRefreshCount ?? 0,
      history.liveSpillRefreshCount ?? 0,
    ) || undefined,
  };
}

/** Reconcile overlapping browse/cache pages by native user identity. Keep the
 * last copy's display id and lifecycle; older copies can supply the native
 * lookup id and already-expanded detail. Browse keeps the last copy's position
 * and page ownership; partial cache writes keep the established first slot.
 * Null slots preserve page boundaries without changing live runtime state.
 * A navigation archive has no page boundaries. Weave local-only rows before
 * their next shared row, using the same unambiguous aliases as deduplication.
 *
 * A client alias is usable only when it names one native row across the whole
 * window. Task/fork ids, matching prose and timestamps are never row identity:
 * multiple steered prompts may legitimately share all three. */
export function mergeHistoryPageCopies(
  turns: readonly Turn[],
  position: "first" | "last" | { archiveSize: number } = "last",
  { preserveCodexReceiptOrder = false }: { preserveCodexReceiptOrder?: boolean } = {},
): (Turn | null)[] {
  const canonicalId = (turn: Turn) => turn.historyTurnId || turn.id;
  const aliases = new Map<string, Set<string>>();
  const nativeIds = new Set<string>();
  for (const turn of turns) {
    const nativeId = canonicalId(turn);
    if (turn.historyTurnId || (turn.clientMsgId && turn.clientMsgId !== turn.id)) {
      nativeIds.add(nativeId);
    }
    for (const alias of [turn.clientMsgId, turn.historyTurnId ? turn.id : undefined]) {
      if (!alias || alias === nativeId) continue;
      const targets = aliases.get(alias) ?? new Set<string>();
      targets.add(nativeId);
      aliases.set(alias, targets);
    }
  }

  const result: (Turn | null)[] = [...turns];
  const indexes = new Map<string, number>();
  const observed: number[] = [];
  turns.forEach((turn, index) => {
    let key = canonicalId(turn);
    if (!turn.historyTurnId && !nativeIds.has(key)) {
      const targets = aliases.get(key);
      if (targets?.size === 1) key = targets.values().next().value!;
    }
    const previousIndex = indexes.get(key);
    const retainedIndex = position === "last" ? index : previousIndex ?? index;
    if (typeof position === "object" && index >= position.archiveSize) observed.push(retainedIndex);
    indexes.set(key, retainedIndex);
    if (previousIndex == null) return;
    const previous = result[previousIndex]!;
    const merged = mergeTurn(previous, turn, !turn.done, "second");
    if (preserveCodexReceiptOrder && turn.done) {
      merged.blocks = orderCodexTaskReceipts(previous.blocks, turn.blocks, merged.blocks);
    }
    result[previousIndex] = null;
    result[index] = null;
    result[retainedIndex] = {
      ...merged,
      historyTurnId: key !== turn.id ? key : turn.historyTurnId,
      // A newly loaded archive supplies content, not the disclosure intent
      // of the current view during a detail refresh.
      detailRestoreOpen: turn.detailRestoreOpen ?? previous.detailRestoreOpen,
      detailEventCount: Math.max(
        previous.detailEventCount ?? 0, turn.detailEventCount ?? 0),
      // These are display-only copies. An older completed page cannot settle
      // a newer open row, nor reopen a newer terminal or restore its old error.
      done: turn.done,
      interrupted: turn.interrupted,
      error: turn.error,
      progress: turn.progress,
      terminalSource: turn.terminalSource,
      doneTs: turn.done ? merged.doneTs : turn.doneTs,
      ts: turn.ts ?? previous.ts,
    };
  });
  if (typeof position === "object" && observed.some(i => i >= position.archiveSize)) {
    const archive = [...indexes.values()].filter(i => i < position.archiveSize);
    const ordered = anchoredOrder(archive, observed, i => String(i));
    // Disjoint, repeated or contradictory anchors cannot establish order.
    // Keep the original archive plus every unmatched row in that case.
    if (ordered.length === indexes.size) return ordered.map(i => result[i]);
  }
  return result;
}

function restoreAuthoritativeLifecycle(merged: Turn, history: Turn, live: Turn): Turn {
  const restored = {
    ...merged,
    done: history.done,
    interrupted: history.interrupted,
    error: historicalInterruptionError(history, live),
    progress: history.progress,
    doneTs: history.doneTs,
    durationMs: history.durationMs,
  };
  if (history.terminalSource) restored.terminalSource = history.terminalSource;
  else delete restored.terminalSource;
  return restored;
}

function restoreUnownedHistoryIdentity(
  merged: Turn,
  history: Turn,
  live: Turn,
): Turn {
  // A browser-owned optimistic row carries clientMsgId and deliberately keeps
  // its stable React id after the native History id materializes. A prompt-less
  // generation orphan has no such owner. Older bundles may already have copied
  // History's prompt and historyTurnId onto that synthetic id, so an idle Codex
  // page must canonicalize it again or the polluted id survives every refresh.
  if (live.id === history.id || live.clientMsgId
      || live.historyTurnId !== history.id) return merged;
  const restored = { ...merged, id: history.id };
  if (history.historyTurnId) restored.historyTurnId = history.historyTurnId;
  else delete restored.historyTurnId;
  return restored;
}

/** Merge previously-loaded heavyweight detail into a newer summary without
 * allowing stale detail lifecycle fields to reopen a steered/completed turn. */
export function mergeAuthoritativeTurnDetail(
  summary: Turn,
  detail: Turn,
  canonicalTurns?: readonly Turn[],
  preferCanonicalFinals = false,
): Turn {
  // The summary owns lifecycle and ordering, but an already-loaded detail page
  // owns the complete payload for an exact native message. In particular, a
  // later summary refresh must not replace a >256 KiB final answer with the
  // bounded "expand for full content" prefix again.
  // The already-merged row may carry an optimistic native-task alias. Use the
  // source page to identify a closed steer and to keep another segment's exact
  // items from being copied back out of previously expanded detail.
  const index = canonicalTurns?.findIndex((turn) =>
    sharesExactTurnAlias(turn, summary)) ?? -1;
  const canonical = index >= 0 ? canonicalTurns![index] : summary;
  if (index >= 0) {
    if (preferCanonicalFinals) detail = reconcileCodexFinals(canonical, detail);
    detail = retainOwnedTurnBlocks(detail,
      ownsProcessBlock(indexedBlockOwners(canonicalTurns!), index));
  }
  const merged = mergeTurn(summary, detail, false, "second", false, false,
    isExactClosedSegment(canonical, detail));
  // An in-flight detail read can retain a short final-message prefix and then
  // be marked done by the live terminal. A later complete canonical summary
  // owns that exact final body. Only explicitly shortened summaries keep the
  // older expanded body; process pages still retain their own payloads.
  if (preferCanonicalFinals && index >= 0 && canonical.done
      && !canonical.detailReasons?.includes("answer_truncated")) {
    const finals = new Map(canonical.blocks.filter(isFinalTextBlock)
      .filter(block => block.done).map(block => [block.message_id, block]));
    merged.blocks = merged.blocks.map(block => {
      const final = block.kind === "text" && finals.get(block.message_id);
      return final ? { ...block, text: final.text } : block;
    });
  }
  return {
    ...merged,
    id: summary.id,
    ts: summary.ts ?? detail.ts,
    done: summary.done,
    doneTs: summary.doneTs,
    durationMs: summary.durationMs,
    interrupted: summary.interrupted,
    error: summary.error,
    progress: summary.progress,
    detailEventCount: summary.detailEventCount,
    // A saved loaded bit is not a source page. After process eviction, a
    // summary's return links (or an empty provisional projection) cannot
    // override mergeTurn's missing-detail check on each subsequent refresh.
    detailLoaded: statedProcessDetailState(merged) === "none"
      ? detail.detailLoaded ?? true : merged.detailLoaded,
    detailLoading: false,
    detailError: undefined,
    detailRetryBefore: undefined,
    detailRetryDirection: undefined,
    detailResetPending: false,
    detailProjection: detail.detailProjection ?? summary.detailProjection,
    detailHasMore: detail.detailProjection
      ? detail.detailProjection.hasMore
      : detail.detailHasMore ?? summary.detailHasMore,
    detailOldestCursor: detail.detailProjection
      ? detail.detailProjection.oldestCursor
      : detail.detailOldestCursor ?? summary.detailOldestCursor,
    detailHasNewer: detail.detailProjection
      ? detail.detailProjection.hasNewer
      : detail.detailHasNewer ?? summary.detailHasNewer,
    detailNewerCursor: detail.detailProjection
      ? detail.detailProjection.newerCursor
      : detail.detailNewerCursor ?? summary.detailNewerCursor,
    detailAutoLoad: detail.detailAutoLoad ?? summary.detailAutoLoad,
    detailRestorePending: false,
    detailRestoreOpen:
      detail.detailRestoreOpen ?? summary.detailRestoreOpen,
    detailRestoreIncomplete:
      detail.detailRestoreIncomplete ?? summary.detailRestoreIncomplete,
  };
}

function alignDetailChronology(
  summary: Turn, detail: Turn, projection: TurnDetailProjection | undefined,
): { summary: Turn; detail: Turn; projection: TurnDetailProjection | undefined } {
  const unchanged = { summary, detail, projection };
  const source = detail.blocks.filter(block => !isSyntheticReturnReceipt(block));
  const sourceOrders = source.map(block => block.liveOrder);
  if (source.length === 0
      || !sourceOrders.every((order): order is number => Number.isFinite(order))
      || new Set(sourceOrders).size !== source.length) return unchanged;

  const observed = mergeDetailWithLiveTail(
    mergeDetailWithLiveTail(summary.detailProjection?.blocks ?? [],
      summary.liveSpillBlocks ?? []), summary.blocks);
  const nativeObserved = observed.filter(block => !isSyntheticReturnReceipt(block));
  if (nativeObserved.length === 0) return unchanged;
  // Detail and live counters describe different sequences (hooks and replay
  // windows need not match). Never compare their numbers across projections.
  // Weave around exact shared IDs first, then rebase all retained slices onto
  // that one timeline before merging payloads or extracting final answers.
  const sourceIds = new Set(source.map(blockIdentity));
  if (sourceIds.size !== source.length
      || new Set(nativeObserved.map(blockIdentity)).size !== nativeObserved.length
      || !nativeObserved.some(block => sourceIds.has(blockIdentity(block)))) return unchanged;
  // Source order also repairs a previously misordered live/cache projection.
  // Only live-only items are inserted before their next shared native anchor;
  // conflicting observed positions never reorder source-backed responses.
  const beforeAnchor = new Map<string, Block[]>();
  let pending: Block[] = [];
  for (const block of nativeObserved) {
    const id = blockIdentity(block);
    if (sourceIds.has(id)) {
      beforeAnchor.set(id, pending);
      pending = [];
    } else pending.push(block);
  }
  const ordered = [...source]
    .sort((left, right) => left.liveOrder! - right.liveOrder!)
    .flatMap(block => [...(beforeAnchor.get(blockIdentity(block)) ?? []), block]);
  ordered.push(...pending);
  const timeline = restoreReturnReceipts(ordered, [...detail.blocks, ...observed]);
  const orders = new Map(timeline.map((block, index) => [blockIdentity(block), index]));
  const rebase = (blocks: Block[]) => blocks.map(block => ({
    ...block, liveOrder: orders.get(blockIdentity(block)),
  }));
  return {
    summary: { ...summary, blocks: rebase(summary.blocks),
      liveSpillBlocks: summary.liveSpillBlocks && rebase(summary.liveSpillBlocks),
      nextLiveBlockOrder: timeline.length },
    detail: { ...detail, blocks: rebase(detail.blocks) },
    projection: projection ? { ...projection, blocks: rebase(projection.blocks) } : undefined,
  };
}

/** Install one bounded intra-turn detail page.
 *
 * Pages are source-disjoint and may be visited in either direction, so the
 * visible process window is replaced instead of accumulated. Keep the summary's
 * final answer and generated output images outside that window when a page
 * does not contain them. */
export function installAuthoritativeTurnDetailPage(
  summary: Turn,
  detail: Turn,
  page: {
    hasMore: boolean;
    oldestCursor?: string | null;
    hasNewer: boolean;
    newerCursor?: string | null;
  },
  projection?: TurnDetailProjection,
  preserveLiveTail = false,
): Turn {
  ({ summary, detail, projection } = alignDetailChronology(summary, detail, projection));
  const summaryFinals = summary.blocks.filter(isFinalTextBlock);
  const pageFinals = detail.blocks.filter(isFinalTextBlock);

  const alignFinalSegment = (
    summarySegment: TextBlock[],
    pageSegment: TextBlock[],
  ): TextBlock[] => {
    if (pageSegment.length === 0) return summarySegment;
    // Without an exact id inside this source-ordered segment, older caches may
    // have regenerated assistant ids. Align from the end: a one-to-one alias
    // replaces instead of duplicating, while an unvisited summary prefix stays
    // visible and page-only leading finals remain in source order.
    if (pageSegment.length >= summarySegment.length) return pageSegment;
    return [
      ...summarySegment.slice(0, summarySegment.length - pageSegment.length),
      ...pageSegment,
    ];
  };

  const summaryIndexById = new Map(
    summaryFinals.map((block, index) => [block.message_id, index] as const),
  );
  const anchors: Array<{ summaryIndex: number; pageIndex: number }> = [];
  let nextSummaryIndex = 0;
  pageFinals.forEach((block, pageIndex) => {
    const summaryIndex = summaryIndexById.get(block.message_id);
    if (summaryIndex == null || summaryIndex < nextSummaryIndex) return;
    anchors.push({ summaryIndex, pageIndex });
    nextSummaryIndex = summaryIndex + 1;
  });

  const canonicalFinals: TextBlock[] = [];
  let summaryStart = 0;
  let pageStart = 0;
  for (const anchor of anchors) {
    canonicalFinals.push(...alignFinalSegment(
      summaryFinals.slice(summaryStart, anchor.summaryIndex),
      pageFinals.slice(pageStart, anchor.pageIndex),
    ));
    // The detail page is authoritative for an exact native message id.
    canonicalFinals.push(pageFinals[anchor.pageIndex]);
    summaryStart = anchor.summaryIndex + 1;
    pageStart = anchor.pageIndex + 1;
  }
  canonicalFinals.push(...alignFinalSegment(
    summaryFinals.slice(summaryStart),
    pageFinals.slice(pageStart),
  ));
  const canonicalNarrative = restoreReturnReceipts(canonicalFinals, summary.blocks);
  const detailWithoutFinals = detail.blocks.filter(
    (block) => !isFinalTextBlock(block));
  const canonicalImageRefs = detail.imageRefs ?? summary.imageRefs;
  const detailProjection = projection ?? summary.detailProjection;
  const hasMore = detailProjection
    ? detailProjection.hasMore : page.hasMore;
  const oldestCursor = detailProjection
    ? detailProjection.oldestCursor : page.oldestCursor ?? null;
  const hasNewer = detailProjection
    ? detailProjection.hasNewer : page.hasNewer;
  const newerCursor = detailProjection
    ? detailProjection.newerCursor : page.newerCursor ?? null;
  const restoreIncomplete =
    summary.detailRestoreIncomplete === true && hasMore;
  const processBlocks = detailProjection?.blocks ?? detailWithoutFinals;
  // Output images are bounded narrative assets, not members of the currently
  // selected heavy-process page. Expanding or paging details must not make
  // their gallery disappear again. Retain references only, never image bytes.
  const outputImages = generatedOutputImages([...summary.blocks, ...processBlocks]);
  // A page describes a bounded source window, not the absence of records
  // already received on the live stream. Keep the bounded live row while its
  // native turn is open; rendering merges it with detail by item identity.
  // A later completed detail read can retire this provisional tail.
  // The native transcript never includes Codex's live moderation check.
  // Keep that exact task marker in the rendered timeline after completion,
  // without retaining the provisional calls that proved its ownership.
  const task = nativeTaskIdentity(summary);
  const liveCandidates = summary.blocks.filter(block => {
    if (!summary.done || preserveLiveTail) return !isFinalTextBlock(block);
    return !!task && isCodexModerationMarker(block, task) && !block.background
      && !processBlocks.some(item => blockIdentity(item) === blockIdentity(block));
  });
  const liveIds = new Set(liveCandidates.map(blockIdentity));
  const liveProcess = mergeBlocks(
    processBlocks, liveCandidates, false, false, false, "combine",
  ).filter(block => liveIds.has(blockIdentity(block)));
  const retainedProcess = mergeDetailWithLiveTail(detailWithoutFinals, liveProcess);
  const detailImageIds = new Set(generatedOutputImages(retainedProcess)
    .map(generatedImageIdentity));
  let processDetailState = mergedProcessDetailState(
    summary, detail, processBlocks);
  const exactEmptyDetail = summary.done && detail.done
    && sharesExactTurnAlias(summary, detail) && !hasMore && !hasNewer
    && !detailProjection?.capped && !detailProjection?.liveSnapshot
    && !processBlocks.some(isPresentableProcessBlock)
    && !summary.blocks.some(isPresentableProcessBlock)
    && !summary.liveSpillBlocks?.some(isPresentableProcessBlock)
    && statedProcessDetailState(detail) === "none";
  if (exactEmptyDetail) processDetailState = "none";
  // A bounded page containing only the final answer is not an exact
  // process-free conclusion while adjacent source pages remain unread. Keep
  // the honest unknown state mounted so automatic/manual pagination cannot
  // make its detail affordance blink out between responses.
  if (processDetailState === "none"
      && statedProcessDetailState(summary) === "unknown"
      && (hasMore || hasNewer)) {
    processDetailState = "unknown";
  }
  const incompleteUnknownProcess = processDetailState === "unknown"
    && (hasMore || hasNewer);
  const retryDirection = hasMore ? "older" : hasNewer ? "newer" : undefined;
  const retryBefore = hasMore ? oldestCursor : hasNewer ? newerCursor : null;
  return {
    ...summary,
    prompt: detail.prompt || summary.prompt,
    images: canonicalImageRefs?.length
      ? undefined : detail.images ?? summary.images,
    imageRefs: canonicalImageRefs,
    files: detail.files ?? summary.files,
    // Heavy process/tool/commentary pages live in detailProjection so the
    // ordinary live-turn 256 item / 16 MiB cap cannot evict them. Legacy
    // callers without a projection retain the pre-v21 behavior.
    blocks: detailProjection
      ? [...mergeDetailWithLiveTail(outputImages, liveProcess),
          ...canonicalNarrative.filter(block => !liveProcess.some(
            existing => blockIdentity(existing) === blockIdentity(block)))]
      : [...retainedProcess,
          ...outputImages.filter(image => !detailImageIds.has(generatedImageIdentity(image))),
          ...canonicalNarrative.filter(block => !retainedProcess.some(
            existing => blockIdentity(existing) === blockIdentity(block)))],
    done: summary.done,
    doneTs: summary.doneTs,
    durationMs: summary.durationMs,
    ...mergedProcessMetadata(summary, detail, processDetailState),
    interrupted: summary.interrupted,
    error: summary.error,
    progress: summary.progress,
    detailEventCount: exactEmptyDetail ? 0 : summary.detailEventCount,
    detailLoaded: !restoreIncomplete && !incompleteUnknownProcess,
    detailLoading: false,
    detailError: undefined,
    detailRetryBefore: incompleteUnknownProcess ? retryBefore : undefined,
    detailRetryDirection: incompleteUnknownProcess
      ? retryDirection : undefined,
    detailResetPending: false,
    detailProjection,
    detailHasMore: hasMore,
    detailOldestCursor: oldestCursor,
    detailHasNewer: hasNewer,
    detailNewerCursor: newerCursor,
    detailAutoLoad:
      !!summary.detailAutoLoad && hasMore && !detailProjection?.capped,
    detailRestorePending: false,
    detailRestoreIncomplete: restoreIncomplete,
    liveSpillBlocks: summary.done && !preserveLiveTail && !hasMore && !hasNewer
      ? undefined : summary.liveSpillBlocks,
  };
}

function chronologicalTurnTime(turn: Turn): number | undefined {
  if (turn.prompt || turn.doneTs == null) return turn.ts;
  const terminalStart = Math.max(0, turn.doneTs - (turn.durationMs ?? 0));
  // Older caches and mixed-version wrappers may contain replay-generated
  // assistant-only starts stamped after their authoritative terminal. Use the
  // terminal-derived time for ordering without mutating the rendered payload.
  if (turn.ts == null || turn.ts > turn.doneTs) return terminalStart;
  return turn.ts;
}

/** Merge transcript history with cache/live state without deleting a just-finished
 * turn that hasn't flushed yet or duplicating the same prompt under engine ids. */
export function mergeInitialHistory(
  history: Turn[],
  live: Turn[],
  options: {
    preserveLiveTailOpen?: boolean;
    /** Exact visible row named as the newest authoritative History row.
     * This binds a uniquely proven live block overlap while a steered row's
     * client/native user alias is still materializing. It also lets a terminal
     * page collapse the stale empty active shell left by an earlier snapshot. */
    newestHistoryId?: string | null;
    /** Exact ordered live owner from TurnBinding/liveOwner. Array position is
     * not ownership evidence after cache hydration and replay interleave. */
    activeOwnerId?: string | null;
    /** A newest authoritative page may absorb a replay-created assistant row
     * only when native block identities prove that row belongs to one
     * canonical turn. Disabled for cache, pagination, re-key and detail merges. */
    reconcileReplayOrphans?: boolean;
    /** An unraced, explicitly idle Claude page can replace browser-only
     * lost-terminal fallbacks without changing observed native failures. */
    settledClaudeHistory?: boolean;
  } = {},
  /** A settled Codex app-server History row owns the native terminal lifecycle,
   * including observed failures rather than only browser recovery fallbacks. */
  settledCodex = false,
): Turn[] {
  if (options.reconcileReplayOrphans) {
    live = live.map(turn => {
      if (!turn.clientMsgId) return turn;
      const source = history.find(row => row.id === turn.id);
      const user = history.find(row => row.id !== turn.id
        && row.clientMsgId === turn.clientMsgId
        && (row.prompt || row.images?.length || row.imageRefs?.length || row.files?.length));
      if (!source || !user || source.clientMsgId || source.prompt
          || source.images?.length || source.imageRefs?.length || source.files?.length) return turn;
      // Older source pages assigned the first later steer's browser alias to
      // an empty automatic anchor too. Repair that exact row before matching:
      // otherwise the final alias dedupe swallows the real user message again.
      // The corrupted row may also contain the human segment's live blocks.
      // Rebuild this one row from its source instead of preserving a mixed tail.
      return { ...source, blocks: source.blocks.map(block => ({ ...block })) };
    });
  }
  const merged = history.map((turn) => ({ ...turn,
    blocks: anchorClaudeReturnReceipts(turn.blocks).map((b) => ({ ...b })) }));
  const matches = new Array<number>(live.length).fill(-1);
  const used = new Set<number>();
  const unmatched: Turn[] = [];

  const reserveMatches = (
    predicate: (historyTurn: Turn, liveTurn: Turn) => boolean,
  ) => {
    // Live is generally the newest suffix of History. Match from the tail so
    // repeated steer prompts within one native task bind their newest segment.
    for (let liveIndex = live.length - 1; liveIndex >= 0; liveIndex -= 1) {
      if (matches[liveIndex] >= 0) continue;
      for (let historyIndex = merged.length - 1; historyIndex >= 0;
        historyIndex -= 1) {
        if (used.has(historyIndex)
            || !predicate(merged[historyIndex], live[liveIndex])) continue;
        matches[liveIndex] = historyIndex;
        used.add(historyIndex);
        break;
      }
    }
  };

  // Reserve exact identities for the whole live suffix before the guarded
  // compaction fallback can consume a row belonging to another live segment.
  reserveMatches((historyTurn, liveTurn) => historyTurn.id === liveTurn.id);
  reserveMatches(sharesExactTurnAlias);
  reserveMatches(sharesManualCompaction);

  const itemOwners = indexedBlockOwners(history);
  // A steer and its predecessor share a native task. Reserve exact item
  // ownership before considering that coarse alias, including an old live row
  // whose user-message binding has already fallen out of the replay ring.
  const nativeItemOwners = new Map(live.map((turn) => {
    const owners = new Set(turn.blocks.flatMap((block) =>
      [...(itemOwners.get(blockIdentity(block)) ?? [])]));
    return [turn, owners.size === 1 ? [...owners][0] : -1] as const;
  }));
  const historyIndexes = new Map(merged.map((turn, index) => [turn, index]));
  reserveMatches((historyTurn, liveTurn) => {
    const nativeId = nativeTaskIdentity(historyTurn);
    if (!nativeId || nativeId !== nativeTaskIdentity(liveTurn)) return false;
    return nativeItemOwners.get(liveTurn) === historyIndexes.get(historyTurn);
  });
  reserveMatches(sharesCompactionTurnAlias);
  const historyAliasCounts = new Map<Turn, number>();
  const liveAliasCounts = new Map<Turn, number>();
  reserveMatches((historyTurn, liveTurn) => sameTurn(historyTurn, liveTurn)
    // A task-only fallback is safe only when it identifies one row on both
    // sides. Even identical prompts can represent distinct user steers.
    && (historyAliasCounts.get(liveTurn) ?? historyAliasCounts.set(liveTurn,
      history.filter((candidate) => sameTurn(candidate, liveTurn)).length
    ).get(liveTurn)) === 1
    && (liveAliasCounts.get(historyTurn) ?? liveAliasCounts.set(historyTurn,
      live.filter((candidate) => sameTurn(historyTurn, candidate)).length
    ).get(historyTurn)) === 1);

  const explicitActiveOwnerIndexes = options.activeOwnerId
    ? live.flatMap((turn, index) =>
        !turn.done && exactTurnAliases(turn).has(options.activeOwnerId!)
          ? [index] : [])
    : [];
  const activeOwnerIndex = explicitActiveOwnerIndexes.length === 1
    ? explicitActiveOwnerIndexes[0] : live.length - 1;

  const replayOrphanMatches = new Set<number>();
  const activeReplayMatches = new Set<number>();
  const authoritativeHeadDuplicateMatches = new Set<number>();
  if (options.reconcileReplayOrphans) {
    const owners = new Map<string, Set<number>>();
    const addOwner = (key: string, historyIndex: number) => {
      const indexes = owners.get(key) ?? new Set<number>();
      indexes.add(historyIndex);
      owners.set(key, indexes);
    };
    const blockKeys = (block: Block): string[] => {
      if (block.kind === "text") return [`message:${block.message_id}`];
      if (block.kind === "tool") {
        return [
          `message:${block.message_id}`,
          `tool:${block.tool_use_id}`,
        ];
      }
      return [`process:${block.item_id}`];
    };
    merged.forEach((turn, historyIndex) => {
      for (const block of turn.blocks) {
        for (const key of blockKeys(block)) addOwner(key, historyIndex);
      }
    });
    const authoritativeHistoryIndexes = options.newestHistoryId
      ? merged.flatMap((turn, index) =>
          exactTurnAliases(turn).has(options.newestHistoryId!)
            ? [index] : [])
      : [];
    const authoritativeHistoryIndex = authoritativeHistoryIndexes.length === 1
      ? authoritativeHistoryIndexes[0] : -1;
    const primaryBlockKey = (block: Block): string => block.kind === "text"
      ? `message:${block.message_id}`
      : block.kind === "tool"
        ? `tool:${block.tool_use_id}`
        : `process:${block.item_id}`;

    const claims = new Map<number, number[]>();
    for (let liveIndex = 0; liveIndex < live.length; liveIndex += 1) {
      if (matches[liveIndex] >= 0) continue;
      const candidate = live[liveIndex];
      const candidatePrimaryKeyList = candidate.blocks.map(primaryBlockKey);
      const candidatePrimaryKeys = [
        ...new Set(candidatePrimaryKeyList),
      ];
      const activeCandidate = authoritativeHistoryIndex >= 0
        && !candidate.done;
      const exactActiveProjection = activeCandidate
        && candidatePrimaryKeys.length > 0
        && candidatePrimaryKeys.length === candidatePrimaryKeyList.length
        && candidatePrimaryKeys.every((key) => {
          const keyOwners = owners.get(key);
          return keyOwners?.size === 1
            && keyOwners.has(authoritativeHistoryIndex);
        });
      if (!activeCandidate && (candidate.prompt
          || candidate.images?.length || candidate.imageRefs?.length
          || candidate.files?.length
          || candidate.clientMsgId || candidate.historyTurnId
          || candidate.forkPointId || candidate.checkpointId
          || candidate.codexTurnId || candidate.liveTaskId
          || candidate.detailProjection
          || candidate.liveSpillBlocks?.length
          || candidate.blocks.length === 0)) continue;
      let historyIndex: number;
      if (activeCandidate) {
        historyIndex = authoritativeHistoryIndex;
        const historyTurn = merged[historyIndex];
        const historyNativeId = nativeTaskIdentity(historyTurn);
        const candidateNativeId = nativeTaskIdentity(candidate);
        if (candidateNativeId && historyNativeId
            && candidateNativeId !== historyNativeId) continue;
        // The physical tail is eligible with one shared native block because
        // no later row can own current replay output. An older unfinished row
        // may only join when every stable block id belongs uniquely to this
        // canonical History turn; this is the safe self-heal path for an
        // IndexedDB row which replay refreshed before TurnBinding created the
        // current owner separately.
        if (liveIndex !== activeOwnerIndex && !exactActiveProjection) continue;
        const shared = candidatePrimaryKeys.some((key) =>
          owners.get(key)?.has(historyIndex));
        const conflicts = candidatePrimaryKeys.some((key) => {
          const keyOwners = owners.get(key);
          return keyOwners != null && (
            keyOwners.size !== 1 || !keyOwners.has(historyIndex)
          );
        });
        if (!shared || conflicts) continue;
      } else {
        const messageOwners = owners.get(`message:${candidate.id}`);
        if (!messageOwners || messageOwners.size !== 1) continue;
        historyIndex = [...messageOwners][0];
      }
      if (used.has(historyIndex) && !exactActiveProjection) continue;
      if (!activeCandidate) {
        // Several tool calls assembled from one assistant item legitimately
        // share its message id. Treat that repeated envelope id as corroborating
        // evidence, not as two provisional rows claiming the same native item.
        // The per-block primary ids must still be unique so genuinely duplicated
        // text/tool/process blocks cannot be hidden by this reconciliation.
        const primaryKeys = candidate.blocks.map(primaryBlockKey);
        const keys = [...new Set(candidate.blocks.flatMap(blockKeys))];
        if (primaryKeys.length === 0
            || new Set(primaryKeys).size !== primaryKeys.length
            || !keys.every((key) => {
          const keyOwners = owners.get(key);
          return keyOwners?.size === 1 && keyOwners.has(historyIndex);
        })) continue;
      }
      const candidates = claims.get(historyIndex) ?? [];
      candidates.push(liveIndex);
      claims.set(historyIndex, candidates);
      if (activeCandidate && liveIndex === activeOwnerIndex) {
        activeReplayMatches.add(liveIndex);
      }
    }
    for (const [historyIndex, liveIndexes] of claims) {
      // Two provisional rows claiming one native assistant item are ambiguous;
      // do not absorb either unless each unfinished projection consists only
      // of stable blocks uniquely owned by this canonical History row. That
      // stronger proof repairs a cache+replay duplicate without ever comparing
      // prompt text, timestamps, or visible prose.
      const safeLiveIndexes = liveIndexes.filter((liveIndex) => {
        const candidate = live[liveIndex];
        const primaryKeys = [
          ...new Set(candidate.blocks.map(primaryBlockKey)),
        ];
        return !candidate.done && primaryKeys.length > 0
          && primaryKeys.length === candidate.blocks.length
          && primaryKeys.every((key) => {
            const keyOwners = owners.get(key);
            return keyOwners?.size === 1 && keyOwners.has(historyIndex);
          });
      });
      const safeLiveIndexSet = new Set(safeLiveIndexes);
      const everyClaimIsProven = liveIndexes.every((liveIndex) =>
        safeLiveIndexSet.has(liveIndex)
        || (liveIndex === activeOwnerIndex
          && activeReplayMatches.has(liveIndex)));
      if (liveIndexes.length !== 1 && !everyClaimIsProven) continue;
      if (used.has(historyIndex)
          && safeLiveIndexes.length !== liveIndexes.length) continue;
      for (const liveIndex of liveIndexes) {
        matches[liveIndex] = historyIndex;
        replayOrphanMatches.add(liveIndex);
      }
      used.add(historyIndex);
    }

    // An item-free active snapshot cannot safely bind a local steer: several
    // visible steer segments may share one native task id. It therefore leaves
    // an exact authoritative shell plus the accepted local row until native
    // blocks arrive. At the terminal snapshot those exact block ids finally
    // prove that the two local rows describe one newest history row. Allow only
    // that unique tail candidate to join the already-reserved head; a shared
    // task id, prompt, timestamp or display text never qualifies on its own.
    if (authoritativeHistoryIndex >= 0
        && matches.some((index) => index === authoritativeHistoryIndex)) {
      const historyTurn = merged[authoritativeHistoryIndex];
      const duplicateCandidates: number[] = [];
      for (let liveIndex = 0; liveIndex < live.length; liveIndex += 1) {
        if (matches[liveIndex] >= 0 || liveIndex !== activeOwnerIndex) continue;
        const candidate = live[liveIndex];
        if (candidate.blocks.length === 0) continue;
        const historyNativeId = nativeTaskIdentity(historyTurn);
        const candidateNativeId = nativeTaskIdentity(candidate);
        if (historyNativeId && candidateNativeId
            && historyNativeId !== candidateNativeId) continue;
        const keys = [...new Set(candidate.blocks.map(primaryBlockKey))];
        const shared = keys.some((key) =>
          owners.get(key)?.has(authoritativeHistoryIndex));
        const conflicts = keys.some((key) => {
          const keyOwners = owners.get(key);
          return keyOwners != null && (
            keyOwners.size !== 1
            || !keyOwners.has(authoritativeHistoryIndex)
          );
        });
        if (shared && !conflicts) duplicateCandidates.push(liveIndex);
      }
      if (duplicateCandidates.length === 1) {
        const liveIndex = duplicateCandidates[0];
        matches[liveIndex] = authoritativeHistoryIndex;
        const candidate = live[liveIndex];
        if ((settledCodex && isIdleHistoryRestartOrphan(candidate))
            || (options.settledClaudeHistory && isUnownedReplayTurn(candidate)
              && (!candidate.done || isIdleHistoryRecovery(candidate)))) {
          // The fallback row owns no user identity. Keep History's canonical
          // row id/lifecycle and use the uniquely overlapping blocks only as
          // proof that this restart suffix is disposable.
          replayOrphanMatches.add(liveIndex);
        } else {
          authoritativeHeadDuplicateMatches.add(liveIndex);
        }
      }
    }
  }

  // Apply the precomputed mapping in original live order. Matching direction
  // must not reorder unmatched optimistic rows.
  for (let liveIndex = 0; liveIndex < live.length; liveIndex += 1) {
    let liveTurn = live[liveIndex];
    const index = matches[liveIndex];
    if (index >= 0 && (settledCodex || options.reconcileReplayOrphans)) {
      // Heal an older persisted wrong-segment copy only when this canonical
      // page assigns its exact item id uniquely to a different row. Missing
      // summary detail and repeated text are never grounds for deleting items.
      liveTurn = retainOwnedTurnBlocks(liveTurn, ownsProcessBlock(itemOwners, index));
    }
    if (index >= 0) {
      if (authoritativeHeadDuplicateMatches.has(liveIndex)) continue;
      if (activeReplayMatches.has(liveIndex)) {
        const preserveLiveOpen = !!options.preserveLiveTailOpen
          && liveIndex === activeOwnerIndex
          && !liveTurn.done;
        const bound = mergeTurn(
          merged[index], liveTurn, preserveLiveOpen,
        );
        bound.blocks = mergeBlocks(
          merged[index].blocks,
          liveTurn.blocks,
          preserveLiveOpen,
          false,
          false,
        );
        merged[index] = preserveLiveOpen
          ? bound
          : restoreAuthoritativeLifecycle(bound, merged[index], liveTurn);
        continue;
      }
      if (replayOrphanMatches.has(liveIndex)) {
        // History owns row identity, lifecycle and detail authority. Preserve
        // only newer bytes for the exact native blocks proved above; a stale
        // orphan detail failure must never replace canonical GetTurnDetail.
        merged[index] = {
          ...merged[index],
          blocks: mergeBlocks(
            merged[index].blocks,
            liveTurn.blocks,
            false,
            false,
            false,
          ),
        };
        continue;
      }
      const isOpenLiveTail = !!options.preserveLiveTailOpen
        && liveIndex === activeOwnerIndex
        // A newer authoritative history turn proves this local placeholder is
        // no longer the active tail (for example, same-task steering). Only the
        // matching newest history row may inherit an unfinished live state.
        && index === merged.length - 1
        && !liveTurn.done;
      const historyTurn = merged[index];
      const bound = mergeTurn(
        historyTurn, liveTurn, isOpenLiveTail, "first", settledCodex,
        !!options.preserveLiveTailOpen && !!options.reconcileReplayOrphans
          && liveIndex === activeOwnerIndex,
        (settledCodex || !!options.reconcileReplayOrphans)
          && isExactClosedSegment(historyTurn, liveTurn),
      );
      const recoveredClaudeTerminal = options.settledClaudeHistory
        && historyTurn.done && isIdleHistoryRecovery(liveTurn);
      if ((settledCodex || recoveredClaudeTerminal)
          && sharesExactTurnAlias(historyTurn, liveTurn)) {
        merged[index] = restoreUnownedHistoryIdentity(
          restoreAuthoritativeLifecycle(bound, historyTurn, liveTurn),
          historyTurn,
          liveTurn,
        );
      } else {
        merged[index] = bound;
      }
    } else {
      // A middle-of-turn suffix can contain only deferred process blocks;
      // their native owner is absent from a lightweight summary. Once Claude
      // is explicitly idle, this unbound browser row has no user/control
      // identity to preserve. Canonical history and its lazy detail retain
      // the source content. Keep projections with conflicting visible anchors
      // or independently running children until their ownership is known.
      const unownedIdleSuffix = options.settledClaudeHistory
        && history.at(-1)?.done === true
        && history.at(-1)?.blocks.some(block => block.kind === "text" && block.done
          && (block.channel ?? "final") === "final" && block.delivery !== "async")
        && isUnownedReplayTurn(liveTurn)
        && (!liveTurn.done || isIdleHistoryRecovery(liveTurn))
        && !liveTurn.forkPointId && !liveTurn.liveTaskId && !liveTurn.codexTurnId
        && liveTurn.blocks.every(block => !itemOwners.has(blockIdentity(block))
          && !(block.kind === "process" && block.background && !block.done));
      // Older clients synthesized an empty failed reply when the originating
      // turn was outside the page. A running child still has its own dock.
      const orphanedChild = options.settledClaudeHistory && isUnownedReplayTurn(liveTurn)
        && isIdleHistoryRecovery(liveTurn) && !liveTurn.forkPointId
        && !liveTurn.liveTaskId && !liveTurn.codexTurnId
        && !liveTurn.detailProjection && !liveTurn.liveSpillBlocks?.length
        && liveTurn.blocks.every(block => block.kind === "process" && block.background
          && (block.processKind === "agent" || block.processKind === "task"));
      if (unownedIdleSuffix || orphanedChild) continue;
      unmatched.push({ ...liveTurn, blocks: liveTurn.blocks.map((b) => ({ ...b })) });
    }
  }

  // Apply a proven duplicate only after the ordinary exact match has refreshed
  // the authoritative shell. This makes the accepted live id the stable React
  // row id while preserving the native history id for detail/image requests.
  for (const liveIndex of authoritativeHeadDuplicateMatches) {
    const index = matches[liveIndex];
    if (index < 0) continue;
    const liveTurn = live[liveIndex];
    const preserveLiveOpen = !!options.preserveLiveTailOpen
      && liveIndex === activeOwnerIndex && !liveTurn.done;
    const bound = mergeTurn(merged[index], liveTurn, preserveLiveOpen);
    bound.blocks = mergeBlocks(
      merged[index].blocks,
      liveTurn.blocks,
      preserveLiveOpen,
      false,
      false,
    );
    merged[index] = preserveLiveOpen
      ? bound
      : restoreAuthoritativeLifecycle(bound, merged[index], liveTurn);
  }

  if (options.reconcileReplayOrphans) {
    // Native history may refine a task-level second stamp into the actual
    // user item's millisecond stamp. Keeping Math.min with an old cache stamp
    // gives every steer its predecessor's time and can invert question/reply.
    for (let index = 0; index < merged.length; index += 1) {
      if (history[index].ts != null) merged[index].ts = history[index].ts;
    }
  }
  const unmatchedById = new Map(unmatched.map(turn => [turn.id, turn]));
  const observed = live.flatMap((turn, index) => matches[index] >= 0
    ? [merged[matches[index]]] : unmatchedById.get(turn.id) ?? []);
  const anchored = anchoredOrder(merged, observed, turn => turn.id);
  const anchoredRows = new Set(anchored);
  const rows = [...anchored, ...unmatched.filter(turn => !anchoredRows.has(turn))]
    .map((turn, order) => ({ turn, order }));
  rows.sort((a, b) => {
    const aTime = chronologicalTurnTime(a.turn);
    const bTime = chronologicalTurnTime(b.turn);
    if (aTime != null && bTime != null && aTime !== bTime) {
      return aTime - bTime;
    }
    return a.order - b.order;
  });
  const result: Turn[] = [];
  for (const { turn } of rows) {
    const duplicate = result.findIndex((row) =>
      sharesExactTurnAlias(row, turn) || sharesManualCompaction(row, turn));
    if (duplicate < 0) {
      result.push(turn);
      continue;
    }
    if (sharesManualCompaction(result[duplicate], turn)) {
      // Also heal a duplicate already saved by an older browser. Keep the
      // canonical detail identity and first rendered row while retaining any
      // loaded process detail from either copy.
      const first = result[duplicate];
      const canonical = first.historyTurnId ? first : turn;
      const other = canonical === first ? turn : first;
      result[duplicate] = { ...mergeTurn(canonical, other), id: first.id };
      continue;
    }
    // The old one-to-one matcher could leave both local ids until this final
    // exact-alias pass. Do not merely discard the later canonical native row:
    // merge it into the optimistic browser row so History blocks/detail survive.
    if (turn.clientMsgId && turn.id !== turn.clientMsgId) {
      result[duplicate] = mergeTurn(turn, result[duplicate]);
    }
  }
  return options.reconcileReplayOrphans
    ? reconcileProvenCompactionOrphans(result) : result;
}
