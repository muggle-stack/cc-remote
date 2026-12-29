import assert from "node:assert/strict";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

import { ComposerDraftStore } from "../src/composer-drafts.ts";
import type { History, ServerEvent } from "../src/protocol.ts";
import {
  mergeAuthoritativeTurnDetail,
  mergeDetailWithLiveTail,
  mergeInitialHistory,
  pendingCodexToolReplay,
  reconcileCodexModerationReplay,
  reconcileCodexToolReplay,
  reconcileSteeredToolReplay,
  restoreCachedTurnDetails,
  restoreObservedLiveTurnDetails,
} from "../src/history-merge.ts";
import type { Block, Turn } from "../src/reducer.ts";
import { reconcileProvenCompactionOrphans } from
  "../src/compaction-orphans.ts";
import {
  composePastePrompt,
  composerPastePreview,
  countTextLines,
  makeComposerPaste,
  MAX_PROMPT_CHARS,
  PASTE_PREVIEW_CHARS,
} from "../src/composer-pastes.ts";
import {
  activeTurnCandidateIds,
  displayActiveTurnOwnerId,
  exactActiveTurnId,
  finalTextBlocks,
  presentableProcessBlocks,
} from "../src/process-blocks.ts";
import { displayHistoryProjection } from "../src/history-recovery.ts";

const blockIdentity = (block: Block): string => block.kind === "text"
  ? block.message_id
  : block.kind === "tool" ? block.tool_use_id : block.item_id;

const asyncNotice: Block = {
  kind: "text", message_id: "async-progress", channel: "final",
  delivery: "async", text: "查到了，继续验证修复。", done: true,
};
const asyncQuestionBlock: Block = {
  ...asyncNotice, message_id: "async-question", text: "发生在哪个设备？",
  questions: [{ title: "发生在哪个设备？", options: ["Mac", "手机"] }],
};
const finalAnswerBlock: Block = {
  kind: "text", message_id: "real-final", channel: "final",
  text: "修复与验证均已完成。", done: true,
};
for (const engine of ["codex", "claude", "dsh"] as const) {
  assert.deepEqual(presentableProcessBlocks([asyncNotice, asyncQuestionBlock, finalAnswerBlock], engine),
    [asyncNotice], "a plain async notice belongs to process commentary without changing its native metadata");
}
assert.deepEqual(finalTextBlocks([asyncNotice, asyncQuestionBlock, finalAnswerBlock]),
  [asyncQuestionBlock, finalAnswerBlock],
  "only structured async questions keep a separate response entry beside real final answers");
assert.deepEqual(finalTextBlocks([{ ...asyncNotice, questions: [] }]), [],
  "an empty question list remains an ordinary progress notice");

const drafts = new ComposerDraftStore();
drafts.set("parent", { input: "unsent", images: [], files: [], pastes: [] });
drafts.setQuote("fork", "quoted while the session was starting");
drafts.rekey("fork", "resolved");
assert.equal(drafts.get("resolved").quote, "quoted while the session was starting");
assert.equal(drafts.get("fork").quote, undefined);
assert.equal(drafts.get("parent").quote, undefined);
drafts.setQuote("parent", "other text");
assert.equal(drafts.get("parent").input, "unsent");

assert.deepEqual(
  composePastePrompt([{ text: "notes" }], "explain", false, "/compact\n\nline two"),
  { ok: true, prompt: "> /compact\n> \n> line two\n\nnotes\n\nexplain" },
  "selected content is quoted, including commands and blank lines",
);
assert.equal(composePastePrompt([], "ask", false, "a".repeat(MAX_PROMPT_CHARS)).ok, false,
  "oversized quotes cannot silently truncate or bypass the prompt limit");
const pasteOne = makeComposerPaste("first pasted block", "paste-1");
const pasteTwo = makeComposerPaste("second pasted block", "paste-2");
assert.deepEqual(
  composePastePrompt([pasteOne, pasteTwo], "follow-up"),
  { ok: true, prompt: "first pasted block\n\nsecond pasted block\n\nfollow-up" },
  "paste cards must remain ordered prefixes of the visible composer text",
);
assert.deepEqual(
  composePastePrompt([], "x".repeat(MAX_PROMPT_CHARS)),
  { ok: true, prompt: "x".repeat(MAX_PROMPT_CHARS) },
  "the protocol's exact prompt limit remains sendable",
);
assert.deepEqual(
  composePastePrompt([{ text: "x".repeat(MAX_PROMPT_CHARS) }], "tail"),
  { ok: false, chars: MAX_PROMPT_CHARS + 6, maxChars: MAX_PROMPT_CHARS },
  "paste separators and visible text must participate in the prompt bound",
);

const maximumPaste = `first line\n${"x".repeat(MAX_PROMPT_CHARS - 20)}\nlast`;
assert.equal(countTextLines(maximumPaste), 3,
  "line metadata is computed without changing the complete paste payload");
const maximumPastePreview = composerPastePreview(maximumPaste);
assert.equal(maximumPastePreview.startsWith("first line x"), true);
assert.equal(maximumPastePreview.length <= PASTE_PREVIEW_CHARS, true,
  "a 2 MiB paste contributes only a bounded preview string to the card DOM");
assert.equal(maximumPastePreview.includes("last"), false,
  "preview generation never scans forward to the tail of a huge paste");
assert.equal(exactActiveTurnId([{
  id: "display-owner", clientMsgId: "client-owner",
  historyTurnId: "history-owner",
}], "history-owner", true), "display-owner",
"an exact runtime owner resolves through the displayed History alias");
assert.equal(exactActiveTurnId([{
  id: "collision-a", historyTurnId: "shared-owner",
}, {
  id: "collision-b", historyTurnId: "shared-owner",
}], "shared-owner", true), null,
"colliding aliases fail closed instead of animating either row");
assert.equal(exactActiveTurnId([{
  id: "stale-owner",
}], "stale-owner", false), null,
"an idle lifecycle never revives a stale runtime owner");
assert.deepEqual(activeTurnCandidateIds([{
  id: "collision-a", historyTurnId: "shared-owner",
}, {
  id: "collision-b", historyTurnId: "shared-owner",
}], "shared-owner", true), ["collision-a", "collision-b"],
"only exact aliases of a genuinely active owner become fallback candidates");
assert.deepEqual(activeTurnCandidateIds([{
  id: "stale-owner", historyTurnId: "shared-owner",
}], "shared-owner", false), [],
"idle lifecycle state exposes no ambiguous fallback candidates");
assert.equal(
  displayActiveTurnOwnerId("completed-previous-turn", "new-optimistic-turn"),
  "new-optimistic-turn",
  "a freshly submitted prompt owns the spark before native binding arrives",
);
assert.equal(
  displayActiveTurnOwnerId("still-running-native-turn", null),
  "still-running-native-turn",
  "native ownership remains authoritative when no submit is pending",
);

const settledCachedProcess = restoreCachedTurnDetails([{
  id: "settled-cache-summary", prompt: "done already", done: true,
  detailEventCount: 1, detailLoaded: false, blocks: [],
}], [{
  id: "settled-cache-summary", prompt: "done already", done: true,
  blocks: [{
    kind: "process", item_id: "stale-open-cache-process",
    processKind: "command", phase: "start", status: "running",
    title: "old command", done: false,
  }],
}], "idle")[0];
assert.equal(settledCachedProcess.detailProjection?.blocks[0]?.done, true,
  "a completed summary closes a stale open process restored from IndexedDB");
assert.equal(
  settledCachedProcess.detailProjection?.blocks[0]?.kind === "process"
    ? settledCachedProcess.detailProjection.blocks[0].status : null,
  "succeeded",
  "a stale cached child cannot restart the working spark after refresh",
);

const repairedCachedBackgroundTask = restoreCachedTurnDetails([{
  id: "cached-background-summary", prompt: "run checks", done: true,
  processDetailState: "present", detailEventCount: 2,
  detailLoaded: false, blocks: [],
}], [{
  id: "cached-background-summary", prompt: "run checks", done: true,
  processDetailState: "present", blocks: [{
    kind: "tool", message_id: "cached-bash-message",
    tool_use_id: "cached-bash", tool: "Bash", category: "command",
    input: { command: "make check", run_in_background: true }, done: true,
  }, {
    kind: "process", item_id: "agent:cached-bash",
    processKind: "agent", phase: "end", status: "succeeded",
    parent_id: "cached-bash", title: "协作代理", background: true,
    done: true,
  }],
}], "idle")[0];
const repairedCachedTask = repairedCachedBackgroundTask.detailProjection
  ?.blocks.find((block) => block.kind === "process");
assert.equal(
  repairedCachedTask?.kind === "process"
    ? repairedCachedTask.processKind : null,
  "task",
  "an old background Bash cache cannot retain a fake clickable Agent card",
);
assert.equal(
  repairedCachedTask?.kind === "process" ? repairedCachedTask.title : null,
  "后台任务",
);

const preservedCachedAgent = restoreCachedTurnDetails([{
  id: "cached-agent-summary", prompt: "delegate", done: true,
  processDetailState: "present", detailEventCount: 2,
  detailLoaded: false, blocks: [],
}], [{
  id: "cached-agent-summary", prompt: "delegate", done: true,
  processDetailState: "present", blocks: [{
    kind: "tool", message_id: "cached-agent-message",
    tool_use_id: "cached-agent", tool: "Agent", category: "agent",
    input: {}, done: true,
  }, {
    kind: "process", item_id: "agent:cached-agent",
    processKind: "agent", phase: "end", status: "succeeded",
    parent_id: "cached-agent", title: "真实代理", background: true,
    done: true,
  }],
}], "idle")[0];
assert.equal(
  preservedCachedAgent.detailProjection?.blocks.find(
    (block) => block.kind === "process",
  )?.processKind,
  "agent",
  "targeted cache repair must preserve genuine Agent cards",
);

const cachedNeutralSteerPlan = restoreCachedTurnDetails([{
  id: "cached-neutral-steer", prompt: "continue", done: true,
  detailEventCount: 1, detailLoaded: false, blocks: [],
}], [{
  id: "cached-neutral-steer", prompt: "continue", done: true,
  blocks: [{
    kind: "process", item_id: "cached-neutral-plan",
    processKind: "plan", phase: "update", status: "running",
    title: "计划", plan: [
      { step: "inspect", status: "completed" },
      { step: "finish", status: "inProgress" },
    ], done: false,
  }],
}], "provisional")[0];
const restoredNeutralPlan = cachedNeutralSteerPlan.detailProjection
  ?.blocks[0];
assert.equal(restoredNeutralPlan?.done, false,
  "IndexedDB reconciliation preserves a neutral-steer Plan until an exact terminal");
assert.equal(
  restoredNeutralPlan?.kind === "process" ? restoredNeutralPlan.status : null,
  "running",
  "cache paint cannot fabricate a terminal Plan status",
);

const runningExactPlan = restoreCachedTurnDetails([{
  id: "running-exact-owner", prompt: "continue", done: true,
  detailEventCount: 1, detailLoaded: false, blocks: [],
}], [{
  id: "running-exact-owner", prompt: "continue", done: true,
  blocks: [{
    kind: "process", item_id: "running-exact-plan",
    processKind: "plan", phase: "update", status: "running",
    title: "计划", plan: [{ step: "finish", status: "inProgress" }],
    done: false,
  }],
}], "running", "running-exact-owner")[0].detailProjection?.blocks[0];
assert.equal(runningExactPlan?.done, false,
  "only the exact active owner may preserve its cached open Plan");

const runningOtherPlan = restoreCachedTurnDetails([{
  id: "completed-predecessor", prompt: "old task", done: true,
  detailEventCount: 1, detailLoaded: false, blocks: [],
}], [{
  id: "completed-predecessor", prompt: "old task", done: true,
  blocks: [{
    kind: "process", item_id: "completed-predecessor-plan",
    processKind: "plan", phase: "update", status: "running",
    title: "旧计划", plan: [{ step: "old", status: "inProgress" }],
    done: false,
  }],
}], "running", "new-active-owner")[0].detailProjection?.blocks[0];
assert.equal(runningOtherPlan?.done, true,
  "another running task cannot revive its predecessor's cached Plan");

const settledCachedPlan = restoreCachedTurnDetails([{
  id: "settled-cached-plan", prompt: "finished", done: true,
  detailEventCount: 1, detailLoaded: false, blocks: [],
}], [{
  id: "settled-cached-plan", prompt: "finished", done: true,
  blocks: [{
    kind: "process", item_id: "stale-open-cache-plan",
    processKind: "plan", phase: "update", status: "running",
    title: "计划", plan: [{ step: "finish", status: "inProgress" }],
    done: false,
  }],
}], "idle")[0];
const restoredSettledPlan = settledCachedPlan.detailProjection?.blocks[0];
assert.equal(restoredSettledPlan?.done, true,
  "an authoritative idle boundary settles a delayed cached Plan");
assert.equal(
  restoredSettledPlan?.kind === "process" ? restoredSettledPlan.status : null,
  "succeeded",
  "a delayed same-revision cache cannot restart a settled Plan",
);

const compactionNativeId = "repeated-compaction-native-turn";
const compaction = (item_id: string): Extract<Block, { kind: "process" }> => ({
  kind: "process", item_id, processKind: "compaction", phase: "end",
  status: "succeeded", turn_id: compactionNativeId,
  title: "压缩上下文", done: true,
});
const resetRow = { ...compaction("compact"), summary: "压缩后约 9,000 tokens" };
const usageRow = { ...compaction("compact"), summary: "输入 100,000 → 压缩后约 9,000 tokens" };
for (const preferDetail of [true, false]) {
  const [complete] = mergeDetailWithLiveTail([usageRow], [resetRow], preferDetail);
  assert.equal(complete.kind === "process" && complete.summary, usageRow.summary);
  const [fallback] = mergeDetailWithLiveTail([compaction("compact")], [resetRow], preferDetail);
  assert.equal(fallback.kind === "process" && fallback.summary, resetRow.summary);
  const manual = { ...resetRow, summary: "手动压缩", duration_ms: 70865 };
  for (const [history, live] of [[manual, usageRow], [usageRow, manual], [resetRow, usageRow]]) {
    const [row] = mergeDetailWithLiveTail([history], [live], preferDetail);
    assert.ok(row.kind === "process");
    assert.equal(row.summary, history === resetRow ? usageRow.summary : "手动压缩 · " + usageRow.summary);
    assert.equal(row.duration_ms, history === resetRow ? undefined : 70865);
  }
  const [foreign] = mergeDetailWithLiveTail([manual], [compaction("unrelated")], preferDetail);
  assert.ok(foreign.kind === "process");
  assert.equal(foreign.summary, preferDetail ? manual.summary : undefined);
  assert.equal(foreign.duration_ms, preferDetail ? manual.duration_ms : undefined,
    "occurrence-only matching cannot transfer manual mode or timing");
}
const compactionOwner: Turn = {
  id: "source-compaction-owner", forkPointId: compactionNativeId,
  prompt: "long task", done: true,
  blocks: [compaction("source-occurrence")],
};
const compactionOrphan = (
  id: string, itemIds: string[],
): Turn => ({
  id, prompt: "", done: true,
  blocks: itemIds.map(compaction),
});
assert.equal(reconcileProvenCompactionOrphans([
  compactionOwner,
  compactionOrphan("different-occurrence-row", ["different-occurrence"]),
]).length, 2,
"the same native task cannot prove two compactions are the same occurrence");
assert.equal(reconcileProvenCompactionOrphans([
  compactionOwner,
  compactionOrphan("exact-occurrence-row", ["source-occurrence"]),
]).length, 1,
"an exact compaction item duplicate remains safely removable");
assert.equal(reconcileProvenCompactionOrphans([
  compactionOwner,
  compactionOrphan("partially-matched-row", [
    "source-occurrence", "bounded-out-occurrence",
  ]),
]).length, 2,
"one item omitted by a bounded summary preserves the complete orphan row");

const staleObservedTurn: Turn = {
  id: "completed-cli-observed", prompt: "inspect", done: true,
  blocks: [{
    kind: "process", item_id: "replayed-cli-command",
    processKind: "command", phase: "start", status: "running",
    title: "retained command", output: "retained output", done: false,
  }],
};
const completedCliSummary: Turn = {
  id: staleObservedTurn.id, prompt: "inspect", done: true,
  blocks: [{ kind: "text", message_id: "completed-cli-final",
    channel: "final", text: "done", done: true }],
};
const preservedBackground = restoreObservedLiveTurnDetails(
  [completedCliSummary], [staleObservedTurn],
)[0];
assert.equal(preservedBackground.detailProjection?.blocks[0]?.done, false,
  "without an idle Codex fence genuine late activity stays live");
assert.equal(staleObservedTurn.blocks[0].done, false,
  "observed-detail restoration never mutates reducer input");

{
  const call = { kind: "tool" as const, tool_use_id: "call", message_id: "msg",
    tool: "Read", input: {}, done: true, result: { content: "ok", is_error: false } };
  const closed: Turn = { id: "earlier", prompt: "check", done: true, blocks: [] };
  const source = { ...closed, forkPointId: "task", blocks: [call] };
  const open: Turn = { id: "later", prompt: "continue", done: false, liveTaskId: "task",
    blocks: [call, { ...call, tool_use_id: "new" }] };
  const cleaned = reconcileSteeredToolReplay([closed, open], source);
  assert.deepEqual(cleaned[1].blocks, open.blocks.slice(1));
  assert.equal(open.blocks.length, 2, "preserve the original reducer state");
  for (const candidate of [
    { ...open, liveTaskId: "different" },
    { ...open, blocks: [{ ...call, done: false }] },
    { ...open, blocks: [{ ...call, message_id: "other" }] },
    { ...open, blocks: [{ ...call, result: { ...call.result, content: "more" } }] },
    { ...open, detailProjection: { blocks: [call], segments: [], capped: false,
      hasMore: false, hasNewer: false, oldestCursor: null, newerCursor: null } },
  ]) {
    const rows = [closed, candidate];
    assert.equal(reconcileSteeredToolReplay(rows, source), rows);
  }
}

const interleavedLiveBlocks: Block[] = [
  { kind: "text", message_id: "ordered-comment-a", text: "A", done: true,
    channel: "commentary", liveOrder: 0 },
  { kind: "tool", message_id: "ordered-tool-envelope-a",
    tool_use_id: "ordered-tool-a", tool: "Read", input: {}, done: true,
    liveOrder: 1, result: { content: "live A", is_error: false } },
  { kind: "text", message_id: "ordered-comment-b", text: "B", done: true,
    channel: "commentary", liveOrder: 2 },
  { kind: "tool", message_id: "ordered-tool-envelope-b",
    tool_use_id: "ordered-tool-b", tool: "Bash", input: {}, done: false,
    liveOrder: 3 },
];
const interleavedSummaryTurn: Turn = {
  id: "interleaved-turn", prompt: "inspect", done: false,
  blocks: [interleavedLiveBlocks[0], interleavedLiveBlocks[2]].map(
    ({ liveOrder: _liveOrder, ...block }) => block as Block),
};
const interleavedLiveTurn: Turn = {
  ...interleavedSummaryTurn,
  blocks: interleavedLiveBlocks,
};
assert.deepEqual(
  mergeInitialHistory(
    [interleavedSummaryTurn],
    [interleavedLiveTurn],
    { preserveLiveTailOpen: true, reconcileReplayOrphans: true },
  )[0].blocks.map(blockIdentity),
  ["ordered-comment-a", "ordered-tool-a", "ordered-comment-b", "ordered-tool-b"],
  "a running Codex summary subset preserves the complete live chronology",
);

const sourceWithMissingLiveItems = mergeInitialHistory(
  [{
    ...interleavedSummaryTurn,
    blocks: [{ kind: "process", item_id: "source-only-process",
      processKind: "reasoning", phase: "end", status: "succeeded",
      title: "source only", done: true }, ...interleavedSummaryTurn.blocks],
  }],
  [interleavedLiveTurn],
  { preserveLiveTailOpen: true, reconcileReplayOrphans: true },
)[0];
assert.deepEqual(
  sourceWithMissingLiveItems.blocks.map(blockIdentity),
  ["source-only-process", "ordered-comment-a", "ordered-tool-a",
    "ordered-comment-b", "ordered-tool-b"],
  "a source-only item does not move missing live tools after later commentary",
);

const ambiguousLiveOrder = mergeInitialHistory(
  [interleavedSummaryTurn],
  [{ ...interleavedLiveTurn, blocks: interleavedLiveBlocks.map(
    (block) => ({ ...block, liveOrder: 0 })) }],
  { preserveLiveTailOpen: true, reconcileReplayOrphans: true },
)[0];
assert.deepEqual(
  ambiguousLiveOrder.blocks.map(blockIdentity),
  ["ordered-comment-a", "ordered-comment-b", "ordered-tool-a", "ordered-tool-b"],
  "duplicate live order fails closed to the History-first merge",
);

const duplicateHistoryIdentity = mergeInitialHistory(
  [{
    ...interleavedSummaryTurn,
    blocks: [interleavedSummaryTurn.blocks[0],
      { ...interleavedSummaryTurn.blocks[0] },
      interleavedSummaryTurn.blocks[1]],
  }],
  [interleavedLiveTurn],
  { preserveLiveTailOpen: true, reconcileReplayOrphans: true },
)[0];
assert.deepEqual(
  duplicateHistoryIdentity.blocks.map(blockIdentity),
  ["ordered-comment-a", "ordered-comment-a", "ordered-comment-b",
    "ordered-tool-a", "ordered-tool-b"],
  "a duplicate History block identity fails closed instead of disappearing during live-order repair",
);

// A Wrapper generation can restart while the official Codex task keeps
// running in the shared app-server. The browser then owns the user-bound
// pre-restart row while the new generation briefly paints a prompt-less
// suffix. An early idle History fallback can terminalize that suffix before
// the final authoritative page arrives. Once every stable suffix block is
// uniquely owned by one completed native History row, the fallback row is a
// duplicate projection, not a second failed conversation turn.
const restartedNativeTurn = "wrapper-restart-native-turn";
const restartedSettledHistory: Turn = {
  id: "wrapper-restart-history-user",
  prompt: "部署一下",
  forkPointId: restartedNativeTurn,
  done: true,
  blocks: [{
    kind: "text",
    message_id: "wrapper-restart-before-message",
    channel: "commentary",
    text: "开始部署",
    done: true,
  }, {
    kind: "tool",
    message_id: "wrapper-restart-after-envelope",
    tool_use_id: "wrapper-restart-after-tool",
    tool: "shell",
    input: {},
    done: true,
    result: { content: "ok", is_error: false, status: "succeeded" },
  }, {
    kind: "text",
    message_id: "wrapper-restart-final-message",
    channel: "final",
    text: "部署成功",
    done: true,
  }],
};
const restartedTerminalProjection = mergeInitialHistory(
  [restartedSettledHistory],
  [{
    id: "wrapper-restart-history-user",
    prompt: "部署一下",
    forkPointId: restartedNativeTurn,
    done: false,
    blocks: [{
      kind: "text",
      message_id: "wrapper-restart-before-message",
      channel: "commentary",
      text: "开始部署",
      done: true,
    }],
  }, {
    id: "wrapper-restart-promptless-suffix",
    prompt: "",
    liveTaskId: restartedNativeTurn,
    done: true,
    interrupted: true,
    error: "会话已结束，但未收到完整的终止状态。",
    blocks: [{
      kind: "tool",
      message_id: "wrapper-restart-after-envelope",
      tool_use_id: "wrapper-restart-after-tool",
      tool: "shell",
      input: {},
      done: true,
      result: { content: "ok", is_error: true, status: "interrupted" },
    }],
  }],
  {
    newestHistoryId: "wrapper-restart-history-user",
    reconcileReplayOrphans: true,
  },
  true,
);
assert.deepEqual(
  restartedTerminalProjection.map((turn) => ({
    id: turn.id,
    done: turn.done,
    interrupted: turn.interrupted,
    error: turn.error,
    blockIds: turn.blocks.map(blockIdentity),
  })),
  [{
    id: "wrapper-restart-history-user",
    done: true,
    interrupted: undefined,
    error: undefined,
    blockIds: [
      "wrapper-restart-before-message",
      "wrapper-restart-after-tool",
      "wrapper-restart-final-message",
    ],
  }],
  "settled Codex History must absorb a terminalized restart suffix",
);

const repairedPersistedRestartId = mergeInitialHistory(
  [restartedSettledHistory],
  [{
    ...restartedSettledHistory,
    id: "persisted-wrapper-restart-orphan",
    historyTurnId: restartedSettledHistory.id,
    clientMsgId: undefined,
  }],
  { reconcileReplayOrphans: true },
  true,
)[0];
assert.deepEqual(
  {
    id: repairedPersistedRestartId.id,
    historyTurnId: repairedPersistedRestartId.historyTurnId,
  },
  { id: restartedSettledHistory.id, historyTurnId: undefined },
  "a previously cached unowned restart id self-heals to native History",
);

const preservedBrowserOwnedId = mergeInitialHistory(
  [restartedSettledHistory],
  [{
    ...restartedSettledHistory,
    id: "browser-owned-restart-row",
    clientMsgId: "browser-owned-restart-row",
    historyTurnId: restartedSettledHistory.id,
  }],
  { reconcileReplayOrphans: true },
  true,
)[0];
assert.deepEqual(
  {
    id: preservedBrowserOwnedId.id,
    clientMsgId: preservedBrowserOwnedId.clientMsgId,
    historyTurnId: preservedBrowserOwnedId.historyTurnId,
  },
  {
    id: "browser-owned-restart-row",
    clientMsgId: "browser-owned-restart-row",
    historyTurnId: restartedSettledHistory.id,
  },
  "a real browser-owned alias must keep its stable optimistic identity",
);

const uncertainRestartSuffix = mergeInitialHistory(
  [restartedSettledHistory],
  [{
    id: "uncertain-wrapper-restart-suffix",
    prompt: "",
    liveTaskId: restartedNativeTurn,
    done: true,
    interrupted: true,
    error: "会话已结束，但未收到完整的终止状态。",
    blocks: [{
      kind: "tool",
      message_id: "unmatched-restart-envelope",
      tool_use_id: "unmatched-restart-tool",
      tool: "shell",
      input: {},
      done: true,
    }],
  }],
  {
    newestHistoryId: restartedSettledHistory.id,
    reconcileReplayOrphans: true,
  },
  true,
);
assert.deepEqual(
  uncertainRestartSuffix.map((turn) => turn.id),
  [restartedSettledHistory.id, "uncertain-wrapper-restart-suffix"],
  "a restart suffix without unique native block proof must remain visible",
);

const deferredPlan: Block = {
  kind: "process", item_id: "deferred-session-plan", processKind: "plan",
  phase: "snapshot", status: "succeeded", title: "计划", done: true,
  plan: [{ step: "完成修复", status: "inProgress" }],
};
const deferredPlanSummary: Turn = {
  id: "native-plan-summary-turn", clientMsgId: "browser-plan-turn",
  prompt: "继续执行计划。", done: true,
  detailEventCount: 75, detailLoaded: false,
  blocks: [deferredPlan, {
    kind: "text", message_id: "plan-summary-final", channel: "final",
    text: "阶段工作已完成。", done: true,
  }],
};
const repairedPlanOnlyDeferredDetail = mergeInitialHistory(
  [deferredPlanSummary],
  [{
    ...deferredPlanSummary,
    id: "browser-plan-turn",
    historyTurnId: deferredPlanSummary.id,
    detailLoaded: true,
  }],
)[0];
assert.equal(repairedPlanOnlyDeferredDetail.detailLoaded, false,
  "an externalized Plan cannot suppress deferred process history");

const loadedPlanDetail = mergeInitialHistory(
  [{ ...deferredPlanSummary, id: "loaded-plan-detail-turn",
    clientMsgId: undefined }],
  [{
    ...deferredPlanSummary,
    id: "loaded-plan-detail-turn",
    clientMsgId: undefined,
    detailLoaded: true,
    detailProjection: {
      segments: [{
        pageKey: "loaded-plan-detail-page", before: null, events: [],
        hasMore: false, oldestCursor: null, hasNewer: false,
        newerCursor: null, encodedChars: 0,
      }],
      blocks: [{
        kind: "tool", message_id: "loaded-tool-message",
        tool_use_id: "loaded-tool", tool: "Read", input: {}, done: true,
      }],
      capped: false, hasMore: false, oldestCursor: null,
      hasNewer: false, newerCursor: null,
    },
  }],
)[0];
assert.equal(loadedPlanDetail.detailLoaded, true,
  "a real same-turn detail projection remains loaded across summary refresh");

const runningInlineDetail = mergeInitialHistory(
  [{ ...deferredPlanSummary, id: "running-inline-detail", done: false }],
  [{
    ...deferredPlanSummary,
    id: "running-inline-detail",
    done: false,
    detailLoaded: true,
    blocks: [deferredPlan, {
      kind: "tool", message_id: "running-tool-message",
      tool_use_id: "running-tool", tool: "Read", input: {}, done: false,
    }],
  }],
  { preserveLiveTailOpen: true },
)[0];
assert.equal(runningInlineDetail.detailLoaded, true,
  "a raced running summary keeps genuine inline process detail loaded");

const reducerHarness = await createServer({
  root: process.cwd(),
  appType: "custom",
  logLevel: "silent",
  server: { middlewareMode: true, watch: null },
});

try {
  const { createRuntime, initialState, reduce } =
    await reducerHarness.ssrLoadModule("/src/reducer.ts");
  const event = (body: Record<string, unknown>): ServerEvent => ({
    v: 22, ts: 10, ...body,
  } as ServerEvent);

  for (const engine of ["claude", "codex", "dsh", "antigravity"] as const) {
    // History can already include the whole turn when a waking phone has
    // only seen a prefix. Check every replay frame, not just the final count.
    const sid = engine + "-detail-first", revision = "r", generation = "g";
    const user = { type: "user_msg", msg_id: "u", prompt: "check" };
    const call = (id: string) => ({ type: "tool_use", message_id: "msg-" + id,
      tool_use_id: id, tool: "Bash", input: { command: "pwd" } });
    const result = (id: string) => ({ type: "tool_result", tool_use_id: id,
      content: "ok", is_error: false });
    const text = (id: string, channel = "commentary") => [
      { type: "assistant_msg_start", message_id: id, channel },
      { type: "delta", message_id: id, text: "same text" },
      { type: "assistant_msg_end", message_id: id, channel },
    ];
    const events = [call("a"), result("a"), ...text("thought", "thinking"),
      call("b"), result("b"), ...text("note"),
      { type: "process", kind: "task", item_id: "task", phase: "snapshot",
        status: "succeeded", title: "done" }, call("c"), result("c")];
    const expected = ["a", "thought", "b", "note", "task", "c"];
    const initial = { ...initialState, focusedSid: sid, sessions: [{ session_id: sid, engine }],
      runtimes: { [sid]: { ...createRuntime(), syncReady: true } } };
    let state = initial;
    const send = (body: Record<string, unknown>) => {
      state = reduce(state, { type: "event", event: event({ ...body, sid }) });
    };
    const current = (): Turn => state.runtimes[sid].turns[0];
    const visible = () => mergeDetailWithLiveTail(current().detailProjection?.blocks ?? [],
      current().blocks).map(blockIdentity);
    const installDetail = (cut: number, source: Record<string, unknown>[] = events,
      beforeDetail?: Record<string, unknown>) => {
      state = initial;
      send(user);
      send({ type: "state", state: "running", msg_id: "u" });
      events.slice(0, cut).forEach(send);
      if (beforeDetail) send(beforeDetail);
      send({ type: "history", session_id: sid, generation, revision, build_seq: 1,
        live_seq: 0, authoritative: true, in_progress: true, detail: "summary", events: [],
        turns: [{ id: "u", prompt: "check", done: false, blocks: [], detailLoaded: false,
          processDetailState: "present", detailEventCount: events.length + 1 }],
        oldest_id: "u", newest_id: "u", has_more: false });
      send({ type: "turn_detail", session_id: sid, revision, turn_id: "u",
        authoritative: true, has_more: false, events: [user, ...source].map(e => event({ ...e, sid })) });
    };
    for (let cut = 0; cut <= events.length; cut++) {
      installDetail(cut);
      assert.deepEqual(visible(), expected);
      for (const e of events.slice(cut)) {
        send(e);
        assert.deepEqual(visible(), expected, "replayed " + e.type + " after prefix " + cut);
      }
      assert.deepEqual(current().blocks.map(b => b.liveOrder), [0, 1, 2, 3, 4, 5]);
      text("another-note").forEach(send);
      send(call("new"));
      assert.deepEqual(visible(), [...expected, "another-note", "new"]);
      assert.equal(current().blocks.at(-1)?.liveOrder, expected.length + 1,
        "an exact replay consumes no additional positions");
    }

    installDetail(0);
    // The SDK identifies some streamed messages only on completion.
    const [start, delta, end] = text("temporary");
    send(start);
    send(delta);
    send({ ...end, canonical_message_id: "note" });
    assert.deepEqual(current().blocks.find(b => b.kind === "text" && b.stream_message_id === "temporary")
      ?.liveOrder, expected.indexOf("note"));
    send(call("next"));
    assert.deepEqual(visible(), [...expected, "next"]);

    // A compacting status is also temporary. Only its end event binds it
    // explicitly to the boundary UUID already present in the detail page.
    const compact = { type: "process", kind: "compaction", turn_id: "u", title: "compact" };
    const completed = { ...compact, phase: "end", status: "succeeded", item_id: "task" };
    const starting = { ...compact, phase: "start", status: "running", item_id: "temporary" };
    const boundary = { ...completed, input: { compaction_started_id: starting.item_id } };
    for (const startFirst of [false, true]) {
      installDetail(2, events.map(e => e.type === "process" ? completed : e),
        startFirst ? starting : undefined);
      if (!startFirst) send(starting);
      assert.deepEqual(visible(), [...expected.slice(0, 4), "temporary", "c"]);
      assert.equal(current().blocks.at(-1)?.done, startFirst,
        "detail arriving after the temporary status can already settle it");
      send(boundary);
      send(boundary);
      assert.deepEqual(visible(), expected);
      assert.equal(current().blocks.at(-1)?.liveOrder, expected.indexOf("task"));
      send(call("after-compact"));
      assert.deepEqual(visible(), [...expected, "after-compact"]);
    }
  }

  {
    const { boundCachedTurns } = await reducerHarness.ssrLoadModule("/src/cache.ts");
    const sid = "codex-reload", revision = "r", generation = "g";
    const initial = { ...initialState, focusedSid: sid,
      sessions: [{ session_id: sid, engine: "codex" }],
      runtimes: { [sid]: { ...createRuntime(), state: "running", historyRevision: revision,
        historyGeneration: generation } } };
    const frame = (body: Record<string, unknown>) =>
      ({ type: "event", event: event({ sid, ...body }) });
    const tool = (id: string) => ({ type: "tool_use", message_id: "msg-" + id,
      tool_use_id: id, tool: "shell", input: {} });
    const result = (id: string) => ({ type: "tool_result", tool_use_id: id,
      content: "ok", is_error: false });
    // A reconnect can start after the user and binding have left the ring.
    // The live-only moderation item then opens a task-id row in IndexedDB.
    let old = reduce(initial, frame({ type: "process", kind: "safety", phase: "snapshot",
      item_id: "moderation:task", title: "内容安全检查", turn_id: "task", status: "succeeded", seq: 1 }));
    old = reduce(old, frame({ ...tool("early"), seq: 2 }));
    old = reduce(old, frame({ ...result("early"), seq: 3 }));
    const cache = boundCachedTurns(old.runtimes[sid].turns) as Turn[];
    const hydrate = (turns: Turn[]) => reduce(initial,
      { type: "hydrate_cache", sid, turns, revision, generation });
    const local = hydrate(cache).runtimes[sid].turns[0];
    assert.equal(local.detailEventCount, undefined, "never request detail using the fallback task id");
    const summary: Turn = { id: "native-user", clientMsgId: "browser", forkPointId: "task",
      prompt: "check", done: false, detailLoaded: false, detailEventCount: 2,
      processDetailState: "present", blocks: [] };
    const history = frame({ type: "history", session_id: sid, generation, revision,
      build_seq: 1, live_seq: 12, authoritative: true, in_progress: true, detail: "summary",
      events: [], turns: [summary], newest_id: summary.id, oldest_id: summary.id, has_more: true });
    const detail = frame({ type: "turn_detail", session_id: sid, revision, authoritative: true,
      turn_id: summary.id, has_more: false, events: [
        { type: "user_msg", msg_id: summary.id, client_msg_id: "browser", prompt: "check" },
        tool("early"), result("early"), tool("later"), result("later"),
      ].map(item => event({ ...item, sid })) });
    const reload = (turns: Turn[]) => {
      let state = hydrate(turns);
      state = reduce(state, frame({ type: "turn_binding", msg_id: "browser", turn_id: "task" }));
      state = reduce(state, frame({ ...tool("later"), seq: 11 }));
      state = reduce(state, frame({ ...result("later"), seq: 12 }));
      return reduce(state, history);
    };
    const before = reload(cache);
    assert.equal(before.runtimes[sid].turns.length, 2,
      "a bounded summary without shared items cannot discard the prefix");
    const installed = reduce(before, detail);
    const repaired = installed.runtimes[sid];
    assert.equal(repaired.turns.length, 1, "authoritative detail absorbs the duplicate replay");
    const owner: Turn = repaired.turns[0];
    assert.equal(owner.historyTurnId ?? owner.id, summary.id);
    assert.equal(owner.id, repaired.liveOwner.turnId);
    assert.deepEqual(repaired.liveDetailTurnIds, [owner.id]);
    assert.ok(!repaired.hydratedCacheTurnIds.includes("task"));
    assert.equal(owner.prompt, "check");
    const visible = (turn: Turn) => presentableProcessBlocks(
      mergeDetailWithLiveTail(turn.detailProjection?.blocks ?? [], turn.blocks), "codex");
    assert.deepEqual(visible(owner).map(blockIdentity), ["moderation:task", "early", "later"]);
    // The user can finish the task or move on to another steer while
    // authoritative detail for the closed owner is still in flight.
    for (const state of ["idle", "running"]) {
      const runtime = before.runtimes[sid];
      const closed = { ...runtime, state,
        liveOwner: state === "idle" ? undefined : { ...runtime.liveOwner, turnId: "next" },
        turns: runtime.turns.map((row: Turn) => row.id === owner.id
          ? { ...row, done: true, detailRequestedLive: false } : row) };
      const settled = reduce({ ...before, runtimes: { [sid]: closed } }, detail);
      const turns: Turn[] = settled.runtimes[sid].turns;
      assert.equal(turns.length, 1);
      assert.equal(turns[0].done, true);
      assert.deepEqual(visible(turns[0]).map(blockIdentity), ["moderation:task", "early", "later"],
        "a closed owner keeps its live-only check before the first proven call");
      const repeated = reduce(settled, detail).runtimes[sid].turns[0];
      assert.deepEqual(visible(repeated).map(blockIdentity), ["moderation:task", "early", "later"]);
    }
    let resumed = reduce(installed, frame({ type: "session_focus", session_id: "elsewhere" }));
    resumed = reduce(resumed, frame({ type: "session_focus", session_id: sid }));
    resumed = reduce(resumed, frame({ ...tool("latest"), seq: 13 }));
    assert.equal(resumed.runtimes[sid].turns.length, 1);
    assert.deepEqual(visible(resumed.runtimes[sid].turns[0]).map(blockIdentity),
      ["moderation:task", "early", "later", "latest"]);
    const cachedDuplicate = boundCachedTurns([{
      ...summary, blocks: visible(owner).slice(1),
    }, ...cache]);
    const paint = hydrate(cachedDuplicate).runtimes[sid];
    assert.deepEqual(paint.hydratedCacheTurnIds, [summary.id]);
    assert.deepEqual(visible(paint.turns[0]).map(blockIdentity), ["moderation:task", "early", "later"]);
    assert.equal(paint.turns[0].detailLoaded, false, "cache remains provisional");
    assert.equal(reduce(reload(boundCachedTurns([owner])), detail).runtimes[sid].turns.length, 1);
    assert.equal(reduce(reload([]), detail).runtimes[sid].turns.length, 1);
    assert.equal(before.runtimes[sid].turns.length, 2, "prior state is immutable");

    const source = { ...summary, blocks: visible(owner).slice(1) };
    const [marker, early] = cache[0].blocks;
    const rows = [source, cache[0]];
    assert.equal(reconcileCodexModerationReplay(rows, source).length, 1);
    assert.equal(reconcileCodexModerationReplay(rows, source, "task"), rows);
    assert.equal(reconcileCodexModerationReplay(rows, { ...source, forkPointId: "different" }), rows);
    const steer = { ...source, id: "another", clientMsgId: "other", prompt: "continue" };
    const unproven = { kind: "text", message_id: "pending", channel: "commentary",
      text: "unseen progress", done: false } as const;
    for (const other of [
      { ...cache[0], prompt: "check" }, { ...cache[0], clientMsgId: "earlier-steer" },
      { ...cache[0], continuation: "subagent" as const },
      { ...cache[0], blocks: [marker] }, { ...cache[0], blocks: [marker, early, early] },
      { ...cache[0], blocks: [marker, early, unproven] },
      { ...cache[0], blocks: [marker, { ...early, background: true }] },
      { ...cache[0], blocks: [marker, { ...early, result: { content: "failed", is_error: true } }] },
    ]) {
      const separate = [source, other];
      assert.equal(reconcileCodexModerationReplay(separate, source), separate,
        "preserve independent user/agent rows and incomplete or conflicting evidence");
    }
    const shared = [steer, ...rows];
    assert.equal(reconcileCodexModerationReplay(shared, source), shared,
      "shared task and overlapping tool IDs do not identify a unique steer");
  }

  {
    // This reconnect starts in the last shell call of an already cached
    // successful steer. The command's live envelope is NOT its native owner.
    const { boundCachedTurns } = await reducerHarness.ssrLoadModule("/src/cache.ts");
    const sid = "codex-shell-suffix", revision = "r", generation = "g";
    const initial = { ...initialState, focusedSid: sid,
      sessions: [{ session_id: sid, engine: "codex", state: "idle" }],
      runtimes: { [sid]: createRuntime() } };
    const frame = (body: Record<string, unknown>) =>
      ({ type: "event", event: event({ sid, ...body }) });
    const owner: Turn = { id: "steer", clientMsgId: "client", forkPointId: "task",
      prompt: "submit", done: true, ts: 11000, doneTs: 141000,
      processStartedTs: 12000, processDoneTs: 131404, detailEventCount: 17,
      detailLoaded: false, processDetailState: "present",
      blocks: [{ kind: "text", message_id: "final", text: "Submitted.", channel: "final", done: true }] };
    const earlier = { ...owner, id: "root", clientMsgId: "first", prompt: "review",
      blocks: [], doneTs: 11000, processDoneTs: 11000 };
    const history = (extra: Record<string, unknown> = {}) => frame({
      type: "history", session_id: sid, generation, revision, detail: "summary",
      authoritative: true, in_progress: false, has_more: true, build_seq: 2, live_seq: 20,
      ts: 1200, newest_id: owner.id, oldest_id: earlier.id, turns: [earlier, owner], events: [], ...extra });
    const tool = { type: "tool_use", tool: "shell", input: {}, message_id: "old-envelope",
      tool_use_id: "exec-id", ts: 130.097 };
    const result = { type: "tool_result", tool_use_id: tool.tool_use_id, ts: 131.404,
      status: "succeeded", duration_ms: 1306, exit_code: 0, is_error: false, content: "ok" };
    const hydrate = (turns: Turn[]) => reduce(initial, { type: "hydrate_cache", sid,
      revision, generation, turns: boundCachedTurns(turns) });
    let live = hydrate([earlier, owner]);
    for (const body of [
      { type: "replay_start", generation, from_seq: 11, to_seq: 16 },
      { ...tool, seq: 11 }, { ...result, seq: 12 },
      { type: "turn_end", turn_id: "task", seq: 15, ts: 141,
        result: { subtype: "success", is_error: false } },
      { type: "state", state: "idle", seq: 16, ts: 141 },
      { type: "replay_end", to_seq: 16 },
    ]) live = reduce(live, frame(body));
    const detail = (id = tool.tool_use_id, extra = {}) => frame({
      type: "turn_detail", session_id: sid, revision, turn_id: owner.id,
      authoritative: true, has_more: false, events: [
        { type: "user_msg", msg_id: owner.id, prompt: owner.prompt },
        { ...tool, message_id: "native-envelope", tool_use_id: id },
        { ...result, tool_use_id: id, ...extra },
      ].map(item => event({ ...item, sid })) });
    const rows = (s: typeof live): Turn[] => s.runtimes[sid].turns;
    const pending = reduce(live, history());
    assert.deepEqual(rows(pending).filter(t => t.detailRestorePending).map(t => t.id), [owner.id],
      "only ask for the real user's newest detail page, never the replay envelope");
    const requested = reduce(pending, { type: "turn_detail_requested", sid,
      revision, turnId: owner.id, autoLoad: false });
    const again = reduce(requested, history({ build_seq: 3 }));
    for (const s of [pending, requested, again]) {
      assert.equal(pendingCodexToolReplay(rows(s), owner.id), tool.message_id);
    }
    const failedRead = reduce(requested, frame({ type: "turn_detail", session_id: sid,
      revision, turn_id: owner.id, error: "timeout", events: [], authoritative: false }));
    assert.equal(rows(failedRead).length, 3);
    assert.equal(pendingCodexToolReplay(rows(failedRead), owner.id), undefined);
    assert.ok(!rows(reduce(failedRead, history({ build_seq: 5 }))).some(t => t.detailRestorePending));
    assert.ok(!rows(again).some(t => t.detailRestorePending), "a repeated summary cannot schedule a second read");
    const restored = reduce(again, detail());
    assert.deepEqual(rows(restored).map(t => t.id), [earlier.id, owner.id]);
    const settled = rows(restored)[1];
    assert.equal(settled.error, undefined);
    assert.equal(settled.processDoneTs! - settled.processStartedTs!, 119404);
    assert.equal(settled.detailEventCount, 17);
    assert.equal(settled.detailProjection?.blocks.filter(b => b.kind === "tool").length, 1);
    assert.ok(!restored.runtimes[sid].liveDetailTurnIds.includes(tool.message_id));
    assert.equal(rows(pending).length, 3, "unproven content survives until exact detail arrives");
    const suffix = rows(pending)[2];
    const installed = [earlier, settled, suffix];
    assert.equal(reconcileCodexToolReplay(installed, owner, true).length, 2);
    const conflicting = [earlier, { ...settled, detailProjection: {
      ...settled.detailProjection!, segments: settled.detailProjection!.segments.map(segment => ({
        ...segment, events: segment.events.filter(e => e.type !== "tool_use"),
      })),
    } }, suffix];
    assert.equal(reconcileCodexToolReplay(conflicting, owner, true), conflicting,
      "a tool from a merged live tail alone cannot stand in for a native detail page");
    for (const mismatch of [detail("other-id"), detail("exec-id", { is_error: true, exit_code: 1 })]) {
      const separate = reduce(requested, mismatch);
      assert.equal(pendingCodexToolReplay(rows(separate), owner.id), undefined);
      assert.equal(rows(separate).length, 3, "neither timing nor a conflicting result can prove ownership");
      assert.ok(!rows(reduce(separate, history({ build_seq: 4 }))).some(t => t.detailRestorePending));
    }
    for (const extra of [{ in_progress: true }, { live_seq: 10 }, { authoritative: false }]) {
      assert.ok(!rows(reduce(live, history(extra))).some(t => t.detailRestorePending));
    }
    const cached = reduce(hydrate(rows(pending)), history());
    assert.equal(rows(reduce(cached, detail())).length, 2, "a cached synthetic failure is repairable");
    for (const independent of [
      { ...suffix, prompt: "a real question" }, { ...suffix, liveTaskId: "other-task" },
      { ...suffix, terminalSource: "failed" as const }, { ...suffix, continuation: "subagent" as const },
      { ...suffix, blocks: suffix.blocks.map(b => ({ ...b, background: true })) },
      { ...suffix, blocks: [...suffix.blocks, ...suffix.blocks] },
    ]) {
      const other = reduce(hydrate([earlier, owner, independent]), history());
      assert.equal(rows(reduce(other, detail())).length, 3);
    }
  }

  {
    const { mergeNavigationArchive } = await reducerHarness.ssrLoadModule("/src/use-turn-navigation.ts");
    const sid = "codex-retried-final";
    const answer = (message_id: string, text: string) =>
      ({ kind: "text", message_id, channel: "final", text, done: true } as const);
    const partial = answer("abandoned", "first attempt with a different body");
    const first = answer("first", "real earlier answer");
    const last = answer("last", "successful retry");
    const source: Turn = { id: "native", clientMsgId: "browser", forkPointId: "task",
      prompt: "question", done: true, detailReasons: ["process"], blocks: [first, last] };
    const cached: Turn = { ...source, id: "browser", historyTurnId: source.id,
      blocks: [first, partial, last, { ...answer("notice", "progress"), channel: "commentary" },
        { ...answer("question", "ask"), delivery: "async" },
        { ...answer("detached", "background"), background: true }] };
    const ids = (turn: Turn) => turn.blocks.map(blockIdentity);
    const expected = ["first", "last", "notice", "question", "detached"];
    const initial = { ...initialState, focusedSid: sid, sessions: [{ session_id: sid, engine: "codex" }],
      runtimes: { [sid]: { ...createRuntime(), turns: [cached], historyGeneration: "g",
        historyRevision: "r", hasLoadedOlderHistory: true } } };
    const page = event({ type: "history", sid, session_id: sid, revision: "r",
      generation: "g", detail: "summary", authoritative: true, has_more: true,
      in_progress: false, build_seq: 1, live_seq: 0, newest_id: source.id, turns: [source], events: [] });
    const rt = reduce(initial, { type: "event", event: page }).runtimes[sid];
    assert.deepEqual(ids(rt.turns[0]), expected, "a paged refresh removes only the superseded final");
    const detail = mergeAuthoritativeTurnDetail(source, cached, [source], true);
    assert.deepEqual(ids(detail), expected, "restoring expanded detail must not resurrect an old attempt");
    const missed = { ...cached, blocks: [partial] };
    assert.deepEqual(ids(mergeInitialHistory([source], [missed], {}, true)[0]), ["first", "last"],
      "a disconnected client can miss every delta of the replacement");
    const offline = { ...missed, done: false, blocks: [{ ...partial, done: false }] };
    const resumed = reduce({ ...initial, runtimes: { [sid]: {
      ...initial.runtimes[sid], state: "running", turns: [offline],
    } } }, { type: "event", event: page });
    assert.deepEqual(ids(resumed.runtimes[sid].turns[0]), ["first", "last"],
      "an idle head must settle the original prefix even if TurnEnd was lost");
    for (const current of [cached, rt.turns[0]]) {
      const view = mergeNavigationArchive([source], [current], [source], true);
      assert.deepEqual(ids(view[0]), expected, "navigation must not append the abandoned stream");
    }
    const staleArchive = { ...source, blocks: [first, partial, last] };
    assert.deepEqual(ids(mergeNavigationArchive([staleArchive], [cached], [source], true)[0]),
      expected, "the accepted head supersedes both stale projections");
    const retains = (turn: Turn) => assert.ok(ids(turn).includes("abandoned"));
    retains(mergeInitialHistory([source], [cached])[0]);
    retains(mergeNavigationArchive([source], [cached], [source])[0]);
    retains(mergeInitialHistory([source], [{ ...missed, forkPointId: "another-task" }], {}, true)[0]);
    retains(mergeNavigationArchive([source], [{ ...cached, done: false }], [source], true)[0]);
    const raced = reduce({ ...initial, runtimes: { [sid]: {
      ...initial.runtimes[sid], lastNarrativeSeq: 42,
    } } }, { type: "event", event: page });
    retains(raced.runtimes[sid].turns[0]);
    for (const patch of [{ done: false }, { interrupted: true }, { error: "failed" },
      { detailReasons: ["answer_truncated"] }, { blocks: [] }] satisfies Partial<Turn>[]) {
      const incomplete = { ...source, ...patch };
      retains(mergeInitialHistory([incomplete], [cached], {}, true)[0]);
      retains(mergeNavigationArchive([incomplete], [cached], [incomplete], true)[0]);
    }
    const steer = { ...cached, id: "steer", historyTurnId: "other", clientMsgId: "another" };
    retains(mergeInitialHistory([source], [steer], {}, true)[0]);
    assert.equal(cached.blocks.length, 6, "do not mutate the cached input");
  }

  {
    const sid = "claude-compacted-image";
    const image: Turn = {
      id: "photo", checkpointId: "photo", clientMsgId: "upload", forkPointId: "tool",
      prompt: "", ts: 1000, doneTs: 9000, done: true, blocks: [], detailEventCount: 3,
      imageRefs: [{ image_id: "img-photo", media_type: "image/png", width: 64, height: 64, byte_size: 128 }],
    };
    const steer: Turn = { id: "steer", prompt: "continue", ts: 2000, done: false, blocks: [] };
    const fragment: Turn = { id: "tool", forkPointId: "tool", prompt: "", ts: 8000,
      doneTs: 9000, done: true, blocks: [], detailEventCount: 2 };
    const full = [{ id: "first", prompt: "old", done: true, ts: 100, blocks: [] }, image, steer];
    const initial = { ...initialState, focusedSid: sid,
      sessions: [{ session_id: sid, engine: "claude" }],
      runtimes: { [sid]: { ...createRuntime(), state: "running" } } };
    const page = (turns: Turn[], build_seq: number, revision = "r1") => event({
      type: "history", sid, session_id: sid, authoritative: true, revision,
      generation: "w1", detail: "summary", in_progress: true, has_more: true,
      events: [], turns, build_seq, oldest_id: turns[0].id, newest_id: "steer", live_seq: 7,
    });
    const loaded = reduce(initial, { type: "event", event: page(full, 1) });
    let state = loaded;
    const { mergeNavigationArchive } = await reducerHarness.ssrLoadModule("/src/use-turn-navigation.ts");
    for (const [i, rows] of [[fragment, steer], [fragment, steer], full].entries()) {
      state = reduce(state, { type: "event", event: page(rows, i + 2) });
      const rt = state.runtimes[sid];
      assert.deepEqual(rt.historyHeadTurns.slice(-2).map((t: Turn) => t.id), ["photo", "steer"]);
      for (const view of [rt.turns, mergeNavigationArchive(full, rt.turns, rt.historyHeadTurns)]) {
        assert.deepEqual(view.map((t: Turn) => t.historyTurnId ?? t.id), ["first", "photo", "steer"]);
        assert.deepEqual(view[1].imageRefs, image.imageRefs);
        assert.equal(view[1].ts, image.ts);
        assert.equal(view[1].detailEventCount, 3);
      }
    }
    const reset = reduce(loaded, { type: "event", event: page([fragment, steer], 2, "r2") });
    assert.equal(reset.runtimes[sid].historyHeadTurns[0].id, "tool");
    const another = { ...fragment, prompt: "another input", clientMsgId: "different" };
    const separate = reduce(loaded, { type: "event", event: page([another, steer], 2) });
    assert.equal(separate.runtimes[sid].historyHeadTurns[0].id, "tool");
    const poisoned = { ...image, historyTurnId: "tool", ts: fragment.ts };
    const [repaired] = mergeInitialHistory([image], [poisoned]);
    assert.equal(repaired.historyTurnId ?? repaired.id, image.id);
    const ambiguous = reduce(initial, { type: "event", event: page([
      image, { ...steer, forkPointId: "tool" },
    ], 1) });
    const unproven = reduce(ambiguous, { type: "event", event: page([fragment, steer], 2) });
    assert.equal(unproven.runtimes[sid].historyHeadTurns[0].id, "tool");
  }

  {
    const { mergeNavigationArchive } = await reducerHarness.ssrLoadModule("/src/use-turn-navigation.ts");
    const row = (id: string, ts: number): Turn => ({ id, ts, prompt: "same", done: true, blocks: [] });
    const before = row("before", 9000);
    const later = { ...row("native", 2000), clientMsgId: "browser", done: false };
    const local = { ...row("local", 1000), terminalSource: "idle_history_recovery" as const };
    const archive = [row("first", 3000), before, later];
    const order = (current: Turn[]) => mergeNavigationArchive(archive, current, [later])
      .map((turn: Turn) => turn.historyTurnId ?? turn.id);
    assert.deepEqual(order([before, local, row("browser", 2000), row("tail", 1000)]),
      ["first", "before", "local", "native", "tail"], "keep the next shared anchor, even across aliases and clock skew");
    assert.deepEqual(order([later, local, before]), ["first", "before", "native", "local"]);
    assert.deepEqual(order([local]), ["first", "before", "native", "local"]);
    assert.deepEqual(order([before, local, later, later]), ["first", "before", "native", "local"]);
  }

  for (const count of [0, 1, 4, 6, 7]) {
    const sid = "codex-steer-before-summary", generation = "gen";
    const first: Turn = { id: "first", prompt: "check", ts: 1000, done: false,
      blocks: [], detailLoaded: false, processDetailState: "none", detailEventCount: 0 };
    const closed: Turn = { ...first, done: true, doneTs: 2000,
      processDetailState: "present", detailReasons: ["process"], detailEventCount: 7 };
    const steer = { ...first, id: "second", ts: 2000, prompt: "follow up" };
    const initial = { ...initialState, focusedSid: sid,
      sessions: [{ session_id: sid, engine: "codex" }],
      runtimes: { [sid]: { ...createRuntime(), state: "running", syncReady: true } } };
    const history = (revision: string, build_seq: number, turns: Turn[]) => ({
      type: "event", event: event({ type: "history", sid, session_id: sid, generation,
        revision, continuity_revision: "r1", build_seq, authoritative: true,
        in_progress: true, detail: "summary", has_more: false, events: [], turns,
        oldest_id: first.id, newest_id: turns.at(-1)?.id }),
    });
    const request = (revision: string) => ({
      type: "turn_detail_requested", sid, revision, turnId: first.id, autoLoad: false,
    });
    const result = (revision: string, items: number, more = false) => ({
      type: "event", event: event({ type: "turn_detail", sid, session_id: sid,
        turn_id: first.id, revision, authoritative: true, has_more: more,
        oldest_cursor: more ? "older" : null, events: [
          event({ type: "user_msg", sid, msg_id: first.id, prompt: first.prompt }),
          ...Array.from({ length: items }, (_, i) => event({ type: "tool_use", sid,
            tool_use_id: "tool-" + i, message_id: "msg-" + i, tool: "Read", input: {} })),
        ] }),
    });
    const opening = reduce(reduce(initial, history("r1", 1, [first])), request("r1"));
    const prior = reduce(opening, result("r1", count));
    const state = reduce(prior, history("r2", 2, [closed, steer]));
    const current = state.runtimes[sid].turns[0];
    assert.equal(current.detailLoaded, count === 7, "only a complete live snapshot covers the closed segment");
    assert.equal(current.detailProjection.blocks.length, count, "keep partial rows while refreshing");
    assert.equal(current.detailError, undefined);
    const pending = reduce(state, request("r2"));
    const newer = reduce(pending, history("r3", 3, [closed, steer]));
    assert.equal(newer.runtimes[sid].turns[0].detailLoaded, count === 7,
      "a superseded replacement cannot make the retained live snapshot complete");
    const refreshed = reduce(pending, result("r2", 7));
    const repeated = reduce(refreshed, history("r2", 3, [closed, steer]));
    assert.equal(repeated.runtimes[sid].turns[0].detailLoaded, true);
    assert.equal(repeated.runtimes[sid].turns[0].detailProjection.blocks.length, 7);
    assert.equal(repeated.runtimes[sid].turns[1].detailProjection, undefined);
    if (count !== 1) continue;
    const settled = reduce(reduce(state, request("r2")), result("r2", 1));
    assert.equal(reduce(settled, history("r2", 4, [closed, steer]))
      .runtimes[sid].turns[0].detailLoaded, true, "hidden events do not cause a refresh loop");
    const paged = reduce(reduce(opening, result("r1", 1, true)), history("r1", 2, [closed, steer]));
    assert.equal(paged.runtimes[sid].turns[0].detailOldestCursor, "older");
    const race = reduce(reduce(opening, history("r1", 2, [closed, steer])), result("r1", 1));
    assert.equal(race.runtimes[sid].turns[0].detailRestorePending, true,
      "a late live response crossing the closing summary gets a single replacement");
  }

  {
    const sid = "codex-steer-recovery";
    const generation = "steer-generation";
    const revision = "steer-revision";
    const task = "native-task";
    const first: Turn = {
      id: "native-first", clientMsgId: "browser-first", prompt: "Run the checks",
      blocks: [{ kind: "process", item_id: "first-command", turn_id: task,
        processKind: "command", title: "Run checks", phase: "start",
        status: "running", done: false }],
      done: true, ts: 1000, doneTs: 2000,
    };
    const steered: Turn = {
      id: "native-steer", clientMsgId: "browser-steer",
      prompt: "Include the new checks", blocks: [], done: false,
      forkPointId: task, ts: 2000,
    };
    const base = {
      ...initialState, focusedSid: sid,
      sessions: [{ session_id: sid, engine: "codex" as const }],
      runtimes: { [sid]: {
        ...createRuntime(), state: "running", syncReady: true,
        controlGeneration: generation, historyGeneration: generation,
        historyRevision: revision, historyBuildSeq: 1, historyLiveSeq: 20,
        historyNewestId: steered.id, historyHeadKnown: true,
        lastLiveSeq: 20, lastNarrativeSeq: 20, lastLifecycleSeq: 20,
        legacyLiveFallbackBlocked: true,
        liveOwner: { turnId: first.clientMsgId!, seq: 20 },
        pendingLiveBinding: {
          msgId: first.clientMsgId!, turnId: task, seq: 20, generation,
        },
        turns: [first, steered],
      } },
    };
    const history = (buildSeq: number, liveSeq: number, overrides = {}) => ({
      type: "history", session_id: sid, revision, generation,
      build_seq: buildSeq, live_seq: liveSeq, in_progress: true,
      authoritative: true, detail: "summary", has_more: false, events: [],
      oldest_id: first.id, newest_id: steered.id,
      turns: [first, steered].map(turn => ({
        ...turn, detailLoaded: false, detailEventCount: turn.blocks.length,
      })),
      ...overrides,
    });
    const update = (state: typeof base, body: Record<string, unknown>) =>
      reduce(state, { type: "event", event: event({ sid, ...body }) });
    const activeRows = (state: typeof base) => {
      const runtime = state.runtimes[sid];
      const view = displayHistoryProjection(state.historyRecovery, sid, runtime);
      return activeTurnCandidateIds(view.turns, view.recovering
        ? view.activeOwnerId : displayActiveTurnOwnerId(
          runtime.liveOwner?.turnId, runtime.acceptancePending),
      runtime.state === "running");
    };
    assert.deepEqual(activeRows(update(base, history(2, 19))), [first.id],
      "a running page built before the live owner cannot move it");
    assert.deepEqual(activeRows(update(base, history(2, 22, {
      turns: [first, { ...steered, forkPointId: "different-task" }].map(turn => ({
        ...turn, detailLoaded: false, detailEventCount: 0,
      })),
    }))), [first.id], "an unrelated open history row cannot claim an owner");

    const beforeReceipt = update(base, history(2, 22, {
      turns: [first, { ...steered, clientMsgId: undefined }].map(turn => ({
        ...turn, detailLoaded: false, detailEventCount: turn.blocks.length,
      })),
    }));
    assert.deepEqual(beforeReceipt.runtimes[sid].turns.map((turn: Turn) => turn.prompt),
      [first.prompt, steered.prompt], "a delayed steer receipt cannot merge the two user rows");
    assert.deepEqual(activeRows(beforeReceipt), [steered.id],
      "the exact predecessor binding keeps the live marker on the new prompt");
    const withoutPendingBinding = {
      ...base, runtimes: { [sid]: {
        ...base.runtimes[sid], pendingLiveBinding: null,
      } },
    };
    assert.deepEqual(activeRows(update(withoutPendingBinding, history(2, 22))),
      [steered.id], "the two source rows can prove the steer without a pending binding");
    // An async question was answered in the same task. The switch-session
    // running echo can overtake the page that first reveals the new user row.
    const original = { ...first, done: false, doneTs: undefined, liveTaskId: task };
    const beforeSwitch = { ...base, runtimes: { [sid]: {
      ...base.runtimes[sid], turns: [original], historyNewestId: first.id,
    } } };
    const switching = update(beforeSwitch, { type: "state", state: "running", seq: 24 });
    const switched = update(switching, history(2, 22));
    assert.deepEqual(activeRows(switched), [steered.id],
      "a newer running echo cannot keep the spark on the closed question");
    assert.equal(switched.runtimes[sid].pendingLiveBinding, null);
    assert.equal(switched.runtimes[sid].lastLifecycleSeq, 24);
    const racingTool = update(beforeSwitch, { type: "tool_use", seq: 24,
      message_id: "cmd-msg", tool_use_id: "cmd", tool: "Bash", input: {} });
    const withTool = update(racingTool, history(2, 22, {
      turns: [first, { ...steered, blocks: [{ kind: "tool", message_id: "cmd-msg",
        tool_use_id: "cmd", tool: "Bash", input: {}, done: true }] }],
    }));
    assert.deepEqual(activeRows(withTool), [steered.id]);
    assert.equal(withTool.runtimes[sid].liveOwner?.seq, 24);
    assert.equal(withTool.runtimes[sid].pendingLiveBinding, null);
    assert.deepEqual(withTool.runtimes[sid].turns.map((turn: Turn) =>
      turn.blocks.filter(b => b.kind === "tool" && b.tool_use_id === "cmd").length), [0, 1]);
    for (const turn_id of [undefined, task]) {
      // A command in the predecessor can still stream after the question.
      // Its exact item is older than the steer, even if the task id is shared.
      const lateTool = { kind: "tool", message_id: "cmd-msg", tool_use_id: "cmd",
        tool: "Bash", input: {}, done: false };
      const shared = update(racingTool, history(2, 22, {
        turns: [{ ...first, forkPointId: task, blocks: [lateTool] }, steered],
      }));
      const delta = update(shared, { type: "tool_delta", turn_id, seq: 25,
        tool_use_id: "cmd", stream: "output", delta: "later" });
      assert.deepEqual(activeRows(delta), [steered.id]);
      const result = update(delta, { type: "tool_result", turn_id, seq: 26,
        tool_use_id: "cmd", is_error: false, content: "done" });
      assert.deepEqual(activeRows(result), [steered.id]);
      const tools = result.runtimes[sid].turns.flatMap((t: Turn) =>
        t.blocks.flatMap(b => b.kind === "tool" && b.tool_use_id === "cmd"
          ? [[t.id, b.output, b.result?.content]] : []));
      assert.deepEqual(tools, [[first.id, "later", "done"]]);
    }
    const continuing = update(switched, {
      type: "process", seq: 25, item_id: "after-answer", turn_id: task,
      kind: "command", phase: "start", status: "running", title: "Continue",
    });
    assert.deepEqual(continuing.runtimes[sid].turns.map((turn: Turn) =>
      [turn.done, turn.blocks.some(b => b.kind === "process" && b.item_id === "after-answer")]),
    [[true, false], [false, true]], "the next tool must not reopen the old row");
    assert.deepEqual(activeRows(update(switching, history(2, 19))), [first.id]);
    assert.deepEqual(activeRows(update(switching, history(2, 22, { turns: [
      first, { ...steered, forkPointId: "another-task" },
    ] }))), [first.id]);
    const stopped = update(switching, { type: "state", state: "idle", seq: 25 });
    assert.deepEqual(activeRows(update(stopped, history(2, 22))), []);
    const advanced = update(switching, { type: "turn_steered", seq: 25,
      turn_id: task, msg_id: "third", prompt: "More checks" });
    assert.deepEqual(activeRows(update(advanced, history(2, 22))), ["third"]);
    let state = update(base, history(2, 22));
    assert.deepEqual(activeRows(state), [steered.id],
      "running History can confirm a newer steer when the live receipt was missed");
    assert.equal(state.runtimes[sid].pendingLiveBinding, null,
      "the old submitted binding cannot later re-open the predecessor");
    state = update(state, {
      type: "process", seq: 23, item_id: "first-command", turn_id: task,
      kind: "command", phase: "end", status: "succeeded", title: "Run checks",
    });
    assert.deepEqual(activeRows(state), [steered.id],
      "a late completion still updates its original item without reclaiming the spark");
    assert.equal(state.runtimes[sid].turns[0].blocks[0].status, "succeeded");
    const replayStart = {
      type: "replay_start", generation, truncated: true, from_seq: 24, to_seq: 30,
    };
    state = update(state, replayStart);
    assert.deepEqual(activeRows(state), [steered.id],
      "truncated same-generation replay keeps the spark in the frozen steer row");
    assert.deepEqual(state.runtimes[sid].turns.map((turn: Turn) => turn.id), [steered.id],
      "the replay suffix retains just the exact active segment");
    assert.deepEqual(activeRows(update(state, replayStart)), [steered.id]);
    assert.deepEqual(activeRows(update(state, { ...replayStart, rebuild: true })), [],
      "a rebuild does not retain the old owner");
    state = update(state, {
      type: "process", seq: 30, item_id: "steered-command", turn_id: task,
      kind: "command", phase: "start", status: "running", title: "Run new checks",
    });
    assert.deepEqual(state.runtimes[sid].turns.map((turn: Turn) => turn.id), [steered.id],
      "a replayed tool binds to the accepted steer instead of creating a new row");
    state = update(state, { type: "replay_end", truncated: true, to_seq: 30 });
    state = update(state, history(3, 31));
    assert.equal(state.historyRecovery?.turns?.length, 2);
    assert.deepEqual(activeRows(state), [steered.id],
      "the first unconfirmed build leaves the frozen owner in place");
    state = update(state, history(4, 32));
    assert.equal(state.historyRecovery?.turns, null);
    assert.deepEqual(activeRows(state), [steered.id],
      "installing the confirmed page keeps the same spark");
    state = update(state, { type: "state", state: "idle", seq: 33 });
    assert.deepEqual(activeRows(state), [], "idle clears the working spark");
  }

  for (const block of [asyncNotice, asyncQuestionBlock, finalAnswerBlock]) {
    const sid = `idle-repair-${block.message_id}`;
    const turn = { id: "unfinished-turn", prompt: "check progress", done: false, blocks: [block] };
    const repaired = reduce({ ...initialState, focusedSid: sid, runtimes: {
      [sid]: { ...createRuntime(), state: "idle", syncReady: true, turns: [turn] },
    } }, { type: "event", event: event({
      type: "history", sid, session_id: sid, revision: "idle-repair-r1",
      detail: "summary", has_more: false, in_progress: false, events: [],
      turns: [{ ...turn, detailLoaded: false, detailEventCount: 0 }],
    }) }).runtimes[sid].turns[0];
    assert.equal(repaired.done, true);
    assert.equal(!!repaired.interrupted, block.delivery === "async",
      "an idle snapshot needs a real final answer before repairing a missing terminal as success");
  }

  // A new Claude transcript can become discoverable before its temporary
  // runtime captures the native session id. Focus may load that History first.
  for (const bindingOrder of ["target-first", "source-first", "after-rekey"] as const) {
    const source = "tmp-claude-query";
    const target = "profile@claude-query";
    const clientId = "browser-question";
    const nativeId = "native-user-question";
    const generation = "claude-rekey-generation";
    const makeState = (historyOverrides: Partial<Turn> = {}) => ({
      ...initialState,
      focusedSid: target,
      runtimes: {
        [source]: {
          ...createRuntime(), controlGeneration: generation, state: "running",
          liveOwner: { turnId: clientId, seq: 1 },
          turns: [{ id: clientId, clientMsgId: clientId, prompt: "same question",
            ts: 1000, done: false, blocks: [] }],
        },
        [target]: {
          ...createRuntime(), controlGeneration: generation,
          historyGeneration: generation, historyRevision: "native-page",
          historyNewestId: nativeId, historyHeadKnown: true,
          turns: [{ id: nativeId, historyTurnId: nativeId, checkpointId: nativeId,
            forkPointId: "native-assistant", prompt: "same question",
            ts: 1000, done: true, durationMs: 19000, blocks: [{
              kind: "tool", message_id: "tool-message", tool_use_id: "read-tool",
              tool: "Read", input: {}, done: true,
            }], ...historyOverrides }],
        },
      },
    });
    const rekey = (prepared: ReturnType<typeof makeState>, bind = true) => {
      let state = prepared;
      const apply = (body: Record<string, unknown>) => {
        const previous = JSON.stringify(state);
        const next = reduce(state, { type: "event", ownership: { engine: "claude" },
          event: event(body) });
        assert.equal(JSON.stringify(state), previous, "re-key/binding leaves prior state immutable");
        state = next;
      };
      const binding = (sid: string) => ({ type: "turn_binding", sid,
        msg_id: clientId, turn_id: nativeId, seq: 10 });
      if (bind && bindingOrder !== "after-rekey") {
        apply(binding(bindingOrder === "target-first" ? target : source));
      }
      apply({ type: "session_rekey", old_key: source, session_id: target,
        sid: target, seq: 11 });
      if (bind && bindingOrder === "after-rekey") apply(binding(target));
      return { state, apply, current: () => state.runtimes[target] };
    };
    const prepared = makeState();
    // A separate, identical earlier prompt must survive exact-identity repair.
    prepared.runtimes[target].turns.unshift({
      ...prepared.runtimes[target].turns[0], id: "earlier-user",
      historyTurnId: "earlier-user", checkpointId: "earlier-user",
      forkPointId: "earlier-assistant", blocks: [],
    });
    const run = rekey(prepared);
    assert.equal(run.current().turns.length, 2,
      `${bindingOrder}: the raced History row and optimistic prompt represent one question`);
    const active = run.current().turns[1];
    assert.equal(active.id, clientId);
    assert.equal(active.historyTurnId, nativeId);
    assert.equal(active.checkpointId, nativeId);
    assert.equal(active.done, false, "a transcript EOF must not close the running query");
    assert.equal(active.durationMs, undefined);
    assert.equal(active.blocks.length, 1, "keep native tool detail during identity repair");
    assert.equal(run.state.focusedSid, target);
    assert.equal(run.state.runtimes[source], undefined);
    run.apply({ type: "delta", sid: target, message_id: "reply", text: "answer", seq: 12 });
    assert.equal(run.current().turns.length, 2);
    assert.equal(run.current().turns[1].blocks.at(-1)?.text, "answer",
      "streaming continues in the reconciled row");
    run.apply({ type: "turn_end", sid: target, turn_id: "native-assistant",
      checkpoint_id: nativeId, seq: 13,
      result: { subtype: "success", duration_ms: 25000, is_error: false } });
    assert.equal(run.current().turns[1].done, true);
    assert.equal(run.current().turns[1].durationMs, 25000);
    assert.equal(run.current().turns[1].forkPointId, "native-assistant");

    assert.equal(rekey(makeState(), false).current().turns.length, 2,
      "identical text and timestamps are not proof without TurnBinding");
    assert.equal(rekey(makeState({ checkpointId: "different-user" })).current().turns.length, 2,
      "a mismatched native checkpoint cannot prove a Claude identity alias");
    const interrupted = rekey(makeState({ interrupted: true }));
    assert.equal(interrupted.current().turns.length, 1);
    assert.equal(interrupted.current().turns[0].done, true);
    assert.equal(interrupted.current().turns[0].interrupted, true,
      "a real native interruption remains terminal");
    const staleGeneration = makeState();
    staleGeneration.runtimes[target].controlGeneration = "old-wrapper";
    staleGeneration.runtimes[target].historyGeneration = "old-wrapper";
    assert.equal(rekey(staleGeneration).current().turns[0].historyTurnId, undefined,
      "an old wrapper generation cannot contribute a native History row");
  }

  // A settings/plan update can overtake an asynchronous native-history read.
  // It must neither retain the abandoned branch nor block external activity.
  const rewindSid = "rewound-native-cli";
  let rewindState = { ...initialState, focusedSid: rewindSid,
    runtimes: { [rewindSid]: createRuntime() } };
  const applyRewind = (body: Record<string, unknown>) => {
    rewindState = reduce(rewindState, { type: "event", ownership: { engine: "claude" },
      event: event({ sid: rewindSid, ...body }) });
  };
  const firstTurn = { id: "first", prompt: "hi", done: true, blocks: [] };
  const abandonedTurn = { id: "abandoned", prompt: "second hi", done: true, blocks: [] };
  const storyTurn = { id: "story", prompt: "tell me a story", done: true, blocks: [{
    kind: "text", message_id: "story-text", text: "Once upon a time", done: true,
  }] };
  let rewindBuild = 0;
  const rewindHistory = (turns: unknown[], liveSeq: number, running = false) => applyRewind({
    type: "history", session_id: rewindSid, generation: "rewind-boot", revision: "rewound",
    build_seq: ++rewindBuild, live_seq: liveSeq, authoritative: true, external: true,
    in_progress: running, events: [], detail: "summary", turns, has_more: false,
    newest_id: (turns.at(-1) as Turn | undefined)?.id,
  });
  rewindHistory([firstTurn, abandonedTurn], 100);
  applyRewind({ type: "claude_plan_state", plan: null, seq: 101 });
  rewindHistory([firstTurn, storyTurn], 100, true);
  assert.deepEqual(rewindState.runtimes[rewindSid].turns.map((t: Turn) => t.id), ["first", "story"],
    "a plan notification cannot preserve an abandoned completed question");
  assert.equal(rewindState.runtimes[rewindSid].mirroredRunning, true);
  assert.equal(rewindState.runtimes[rewindSid].state, "idle",
    "external activity never gives the browser ownership of a terminal turn");
  applyRewind({ type: "claude_plan_state", plan: null, seq: 102 });
  rewindHistory([firstTurn, { ...storyTurn, interrupted: true }], 101);
  assert.equal(rewindState.runtimes[rewindSid].mirroredRunning, false);
  assert.equal(rewindState.runtimes[rewindSid].turns.at(-1)?.interrupted, true);
  assert.equal(rewindState.runtimes[rewindSid].external, true,
    "Ctrl+C stops the turn while the CLI retains ownership");
  applyRewind({ type: "user_msg", msg_id: "new-live-question", prompt: "new work", seq: 103 });
  applyRewind({ type: "turn_end", turn_id: "new-live-question", seq: 104,
    result: { subtype: "success", duration_ms: 1, is_error: false } });
  rewindHistory([firstTurn, storyTurn], 102);
  assert.equal(rewindState.runtimes[rewindSid].turns.at(-1)?.id, "new-live-question",
    "genuine content newer than History still retains its just-completed turn");

  const compactGapGeneration = "compact-gap-generation";
  const compactGapMessage = "compact-gap-browser-message";
  const compactGapNativeTurn = "compact-gap-native-turn";
  const compactGapContinuation = "compact-gap-continuation";
  const compactGapPrompt = "当前机身的重量是多少？";
  const compactGapRuntime = () => {
    const sid = "compact-gap-pre-history";
    let prepared = {
      ...initialState,
      focusedSid: sid,
      runtimes: { [sid]: createRuntime() },
    };
    prepared = reduce(prepared, { type: "event", event: event({
      type: "replay_start", sid, from_seq: 100, to_seq: 104,
      truncated: true, rebuild: false, generation: compactGapGeneration,
    }) });
    prepared = reduce(prepared, {
      type: "query_sent", sid, msg_id: compactGapMessage,
      prompt: compactGapPrompt, ts: 10_000,
    });
    for (const frame of [
      event({ type: "state", sid, seq: 101, state: "running" }),
      event({ type: "turn_binding", sid, seq: 102,
        msg_id: compactGapMessage, turn_id: compactGapNativeTurn }),
      event({ type: "replay_end", sid, to_seq: 102, truncated: true }),
    ]) {
      prepared = reduce(prepared, { type: "event", event: frame });
    }
    const runtime = prepared.runtimes[sid];
    const question = runtime.turns.find(
      (turn: Turn) => turn.id === compactGapMessage)!;
    assert.equal(runtime.acceptancePending, null,
      "TurnBinding clears transport acceptance before History materializes");
    assert.equal(runtime.pendingLiveBinding?.msgId, compactGapMessage);
    return {
      ...runtime,
      turns: [{ ...question, blocks: [] }, {
        id: compactGapContinuation,
        prompt: "",
        done: false,
        ts: 71_000,
        blocks: [{
          kind: "process" as const,
          item_id: "compact-gap-marker",
          processKind: "compaction" as const,
          phase: "end" as const,
          status: "succeeded" as const,
          turn_id: compactGapContinuation,
          title: "压缩上下文",
          done: true,
        }],
      }],
    };
  };
  const laggingCompactHistory = (
    sid: string, buildSeq: number, inProgress = true, external = false,
    liveSeq = 103,
  ): History => event({
    type: "history", sid, session_id: sid,
    revision: "compact-gap-revision", generation: compactGapGeneration,
    build_seq: buildSeq, live_seq: liveSeq, authoritative: true,
    in_progress: inProgress, external,
    has_more: true, oldest_id: "older-history-turn",
    newest_id: "older-history-turn", detail: "summary", events: [],
    compaction_continuation_turn_ids: [
      compactGapNativeTurn, compactGapContinuation,
    ],
    turns: [{
      id: "older-history-turn", prompt: "上一轮问题",
      blocks: [], done: true, detailEventCount: 0,
      detailLoaded: false, ts: 5_000, doneTs: 6_000,
    }],
  }) as History;
  const applyLaggingCompactHistory = (
    sid: string,
    runtime: ReturnType<typeof createRuntime>,
    inProgress = true,
    external = false,
    liveSeq = 103,
  ) => {
    let candidate = {
      ...initialState,
      focusedSid: sid,
      sessions: [{ session_id: sid, engine: "codex" as const,
        space: "code" as const }],
      runtimes: { [sid]: runtime },
    };
    for (const buildSeq of [1, 2]) {
      candidate = reduce(candidate, { type: "event",
        event: laggingCompactHistory(
          sid, buildSeq, inProgress, external, liveSeq),
      });
    }
    return candidate;
  };
  const hasCompactGapQuestion = (
    runtime: ReturnType<typeof createRuntime>,
  ) => runtime.turns.some((turn: Turn) => turn.id === compactGapMessage);

  const compactGapSid = "compact-gap-keeps-bound-question";
  let compactGapState = applyLaggingCompactHistory(
    compactGapSid, compactGapRuntime());
  let compactGap = compactGapState.runtimes[compactGapSid];
  assert.equal(hasCompactGapQuestion(compactGap), true,
    "a running lagging History keeps the exact bound question visible");
  assert.equal(compactGap.turns.filter((turn: Turn) =>
    turn.id === compactGapMessage).length, 1);
  assert.equal(compactGap.turns.some((turn: Turn) => turn.blocks.some(
    (block: Block) => block.kind === "process"
      && block.processKind === "compaction")), true,
  "retaining the question does not hide the compaction disclosure");
  const compactGapOwners = compactGap.turns.filter((turn: Turn) =>
    turn.id === compactGapMessage
    || turn.blocks.some((block: Block) => block.kind === "process"
      && block.processKind === "compaction"));
  assert.equal(compactGapOwners.length, 1,
    "a proven compact continuation is one active user turn, not two rows");
  assert.equal(compactGap.liveOwner?.turnId, compactGapMessage,
    "the surviving user row remains the exact live narrative owner");
  assert.equal(compactGap.pendingLiveBinding?.msgId, compactGapMessage,
    "a lagging page keeps the exact bridge for later canonical History");

  let continuedCompactGapState = compactGapState;
  for (const frame of [
    event({ type: "assistant_msg_start", sid: compactGapSid, seq: 104,
      message_id: "compact-gap-commentary", channel: "commentary" }),
    event({ type: "delta", sid: compactGapSid, seq: 105,
      message_id: "compact-gap-commentary", channel: "commentary",
      text: "继续检查" }),
    event({ type: "tool_use", sid: compactGapSid, seq: 106,
      message_id: "compact-gap-assistant", tool_use_id: "compact-gap-tool",
      tool: "Read", input: { file_path: "/tmp/example" } }),
  ]) {
    continuedCompactGapState = reduce(continuedCompactGapState, {
      type: "event", event: frame,
    });
  }
  const continuedCompactGap =
    continuedCompactGapState.runtimes[compactGapSid];
  const continuedOwner = continuedCompactGap.turns.find((turn: Turn) =>
    turn.id === compactGapMessage)!;
  assert.ok(continuedOwner.blocks.some((block: Block) =>
    block.kind === "text" && block.message_id === "compact-gap-commentary"));
  assert.ok(continuedOwner.blocks.some((block: Block) =>
    block.kind === "tool" && block.tool_use_id === "compact-gap-tool"));
  assert.equal(continuedCompactGap.turns.filter((turn: Turn) => !turn.prompt
    && turn.blocks.some((block: Block) => block.kind === "process"
      && block.processKind === "compaction")).length, 0,
  "later narrative cannot resurrect a promptless compact duplicate");

  compactGapState = reduce(compactGapState, { type: "event", event: event({
    ...laggingCompactHistory(compactGapSid, 3),
    live_seq: 104,
    newest_id: "compact-gap-history-message",
    turns: [{
      id: "older-history-turn", prompt: "上一轮问题",
      blocks: [], done: true, detailEventCount: 0,
      detailLoaded: false, ts: 5_000, doneTs: 6_000,
    }, {
      id: "compact-gap-history-message",
      clientMsgId: compactGapMessage,
      forkPointId: compactGapNativeTurn,
      prompt: compactGapPrompt,
      blocks: [], done: false, detailEventCount: 0,
      detailLoaded: false, ts: 10_000,
    }],
  }) as History });
  compactGap = compactGapState.runtimes[compactGapSid];
  assert.equal(compactGap.turns.filter((turn: Turn) =>
    turn.prompt === compactGapPrompt).length, 1,
  "canonical History consumes the retained optimistic identity once");
  assert.equal(compactGap.pendingLiveBinding, null,
    "an exact canonical liveOwner hand-off consumes the bridge binding");

  const zeroSeqBinding = compactGapRuntime();
  zeroSeqBinding.pendingLiveBinding = {
    ...zeroSeqBinding.pendingLiveBinding!, seq: 0,
  };
  zeroSeqBinding.lastLiveSeq = 0;
  zeroSeqBinding.lastLifecycleSeq = 0;
  assert.equal(hasCompactGapQuestion(applyLaggingCompactHistory(
    "compact-gap-zero-seq", zeroSeqBinding, true, false, 0).runtimes[
      "compact-gap-zero-seq"]), true,
  "the wrapper reconnect owner seed at sequence zero remains valid");

  const staleBinding = compactGapRuntime();
  staleBinding.pendingLiveBinding = {
    ...staleBinding.pendingLiveBinding!,
    generation: "older-wrapper-generation",
  };
  assert.equal(hasCompactGapQuestion(applyLaggingCompactHistory(
    "compact-gap-stale-binding", staleBinding).runtimes[
      "compact-gap-stale-binding"]), false,
  "a stale-generation binding cannot retain an optimistic question");

  const conflictingNative = compactGapRuntime();
  conflictingNative.turns = conflictingNative.turns.map((turn: Turn) =>
    turn.id === compactGapMessage
      ? { ...turn, forkPointId: "different-native-turn" } : turn);
  assert.equal(hasCompactGapQuestion(applyLaggingCompactHistory(
    "compact-gap-conflicting-native", conflictingNative).runtimes[
      "compact-gap-conflicting-native"]), false,
  "a matching msgId cannot override an explicitly conflicting native owner");

  const switchedGeneration = compactGapRuntime();
  switchedGeneration.historyGeneration = "previous-history-generation";
  const switchedGenerationGap = applyLaggingCompactHistory(
    "compact-gap-new-control-generation", switchedGeneration).runtimes[
      "compact-gap-new-control-generation"];
  assert.equal(hasCompactGapQuestion(switchedGenerationGap), true,
  "current control generation supersedes an old installed History generation");
  assert.equal(switchedGenerationGap.turns.filter((turn: Turn) =>
    turn.id === compactGapMessage
    || turn.blocks.some((block: Block) => block.kind === "process"
      && block.processKind === "compaction")).length, 1,
  "the current control generation can restore its compact continuation owner");
  assert.equal(switchedGenerationGap.liveOwner?.turnId, compactGapMessage);

  const idleGap = applyLaggingCompactHistory(
    "compact-gap-idle", compactGapRuntime(), false).runtimes[
      "compact-gap-idle"];
  assert.equal(hasCompactGapQuestion(idleGap), false,
    "authoritative idle History removes a question absent from its source");
  assert.equal(idleGap.pendingLiveBinding, null);

  const completedGap = compactGapRuntime();
  completedGap.turns = completedGap.turns.map((turn: Turn) =>
    turn.id === compactGapMessage ? { ...turn, done: true } : turn);
  assert.equal(hasCompactGapQuestion(applyLaggingCompactHistory(
    "compact-gap-completed", completedGap).runtimes[
      "compact-gap-completed"]), false,
  "a completed owner cannot be reopened by the running History bridge");

  assert.equal(hasCompactGapQuestion(applyLaggingCompactHistory(
    "compact-gap-external", compactGapRuntime(), true, true).runtimes[
      "compact-gap-external"]), false,
  "external ownership cannot inherit a browser-only pending binding");

  // Production ordering differs from the compact-gap fixture above: a browser
  // can submit and bind its optimistic row first, then reconnect after the
  // compact burst has already pushed that owner out of the bounded replay
  // suffix. ReplayStart must move canonical history aside without deleting the
  // one exact connection-local owner. Otherwise the suffix creates a promptless
  // row, refocus restores the source row beside it, and activity has either zero
  // or two display candidates.
  const submittedGapSid = "submitted-turn-survives-later-compact-gap";
  const submittedGapOtherSid = "submitted-turn-gap-other-session";
  const submittedGapMessage = "submitted-gap-browser-message";
  const submittedGapNativeTurn = "submitted-gap-native-turn";
  const submittedGapContinuation = "submitted-gap-continuation-turn";
  const submittedGapPrompt = "我说的是右边这个盒子。";
  const submittedGapAnswer = "右边盒子的修复已经继续处理。";
  const submittedGapGeneration = "submitted-gap-generation";
  const submittedGapRevision = "submitted-gap-revision";
  const submittedGapBase = createRuntime();
  Object.assign(submittedGapBase, {
    state: "idle",
    syncReady: true,
    turns: [{
      id: "submitted-gap-previous", prompt: "上一轮", blocks: [],
      done: true, ts: 1_000, doneTs: 2_000,
    }],
    hasMore: true,
    oldestId: "submitted-gap-previous",
    historyRevision: submittedGapRevision,
    historyGeneration: submittedGapGeneration,
    controlGeneration: submittedGapGeneration,
    historyBuildSeq: 7,
    historyLiveSeq: 99,
    historyNewestId: "submitted-gap-previous",
  });
  let submittedGapState = {
    ...initialState,
    focusedSid: submittedGapSid,
    sessions: [{
      session_id: submittedGapSid,
      engine: "codex" as const,
      space: "code" as const,
    }, {
      session_id: submittedGapOtherSid,
      engine: "codex" as const,
      space: "code" as const,
    }],
    runtimes: {
      [submittedGapSid]: submittedGapBase,
      [submittedGapOtherSid]: createRuntime(),
    },
  };
  submittedGapState = reduce(submittedGapState, {
    type: "query_sent", sid: submittedGapSid,
    msg_id: submittedGapMessage, prompt: submittedGapPrompt, ts: 10_000,
  });
  for (const frame of [
    event({ type: "state", sid: submittedGapSid, seq: 100,
      state: "running" }),
    event({ type: "turn_binding", sid: submittedGapSid, seq: 101,
      msg_id: submittedGapMessage, turn_id: submittedGapNativeTurn }),
  ]) {
    submittedGapState = reduce(submittedGapState, {
      type: "event", event: frame,
    });
  }
  const submittedGapBeforeReplay = submittedGapState;
  const preexistingRecoveryDuplicate = reduce({
    ...submittedGapBeforeReplay,
    historyRecovery: {
      sid: submittedGapSid,
      turns: [{
        id: "submitted-gap-frozen-history-row",
        clientMsgId: submittedGapMessage,
        prompt: submittedGapPrompt,
        blocks: [], done: false, ts: 10_000,
      }],
      activeOwnerId: null,
      hasMore: true,
      oldestId: "submitted-gap-previous",
      viewRevision: submittedGapRevision,
      expectedGeneration: submittedGapGeneration,
      candidateBuildSeq: 7,
      acceptedRevision: null,
    },
  }, {
    type: "event", event: event({
      type: "replay_start", sid: submittedGapSid,
      generation: submittedGapGeneration,
      from_seq: 102, to_seq: 106, truncated: true, rebuild: false,
    }),
  });
  const reconciledRecoveryView = displayHistoryProjection(
    preexistingRecoveryDuplicate.historyRecovery,
    submittedGapSid,
    preexistingRecoveryDuplicate.runtimes[submittedGapSid],
  );
  assert.equal(reconciledRecoveryView.turns.filter((turn: Turn) =>
    turn.prompt === submittedGapPrompt).length, 1,
  "a repeated replay envelope collapses canonical and optimistic recovery rows");
  assert.equal(activeTurnCandidateIds(
    reconciledRecoveryView.turns,
    reconciledRecoveryView.activeOwnerId,
    true,
  ).length, 1,
  "a reconciled recovery duplicate exposes one spark candidate");
  submittedGapState = reduce(submittedGapState, {
    type: "event", event: event({
      type: "replay_start", sid: submittedGapSid,
      generation: submittedGapGeneration,
      from_seq: 102, to_seq: 106, truncated: true, rebuild: false,
    }),
  });
  assert.equal(
    submittedGapState.runtimes[submittedGapSid].turns.filter(
      (turn: Turn) => turn.id === submittedGapMessage
        && turn.prompt === submittedGapPrompt).length,
    1,
    "a later replay gap must not erase the already-bound optimistic question",
  );
  const submittedGapAfterReplay =
    submittedGapState.runtimes[submittedGapSid];
  assert.deepEqual(activeTurnCandidateIds(
    submittedGapAfterReplay.turns,
    displayActiveTurnOwnerId(
      submittedGapAfterReplay.liveOwner?.turnId,
      submittedGapAfterReplay.acceptancePending,
    ),
    submittedGapAfterReplay.state !== "idle"
      || !!submittedGapAfterReplay.acceptancePending,
  ), [submittedGapMessage],
  "replay recovery must keep the submitted row as the sole running spark owner");
  const submittedRecoveryView = displayHistoryProjection(
    submittedGapState.historyRecovery,
    submittedGapSid,
    submittedGapAfterReplay,
    submittedGapState.historyBrowse,
    submittedGapState.retainedHistoryBrowse,
  );
  assert.equal(submittedRecoveryView.turns.filter((turn: Turn) =>
    turn.prompt === submittedGapPrompt).length, 1,
  "the frozen recovery view must keep exactly one copy of the submitted question");
  assert.deepEqual(activeTurnCandidateIds(
    submittedRecoveryView.turns,
    submittedRecoveryView.activeOwnerId,
    submittedRecoveryView.recovering
      && submittedGapAfterReplay.state !== "idle",
  ), [submittedGapMessage],
  "the visible recovery projection keeps the exact running spark owner");

  let refocusedDuringRecovery = reduce(submittedGapState, {
    type: "focus_session", sid: submittedGapOtherSid,
  });
  refocusedDuringRecovery = reduce(refocusedDuringRecovery, {
    type: "focus_session", sid: submittedGapSid,
  });
  const refocusedDuringRuntime =
    refocusedDuringRecovery.runtimes[submittedGapSid];
  const refocusedDuringView = displayHistoryProjection(
    refocusedDuringRecovery.historyRecovery,
    submittedGapSid,
    refocusedDuringRuntime,
    refocusedDuringRecovery.historyBrowse,
    refocusedDuringRecovery.retainedHistoryBrowse,
  );
  assert.equal(refocusedDuringView.turns.filter((turn: Turn) =>
    turn.prompt === submittedGapPrompt).length, 1,
  "switching away and back mid-recovery cannot duplicate the question");
  assert.deepEqual(activeTurnCandidateIds(
    refocusedDuringView.turns,
    displayActiveTurnOwnerId(
      refocusedDuringRuntime.liveOwner?.turnId,
      refocusedDuringRuntime.acceptancePending,
    ),
    refocusedDuringRuntime.state !== "idle"
      || !!refocusedDuringRuntime.acceptancePending,
  ), [submittedGapMessage],
  "switching away and back mid-recovery keeps one visible spark owner");
  const crossGenerationGap = reduce(submittedGapBeforeReplay, {
    type: "event", event: event({
      type: "replay_start", sid: submittedGapSid,
      generation: "submitted-gap-replacement-generation",
      from_seq: 1, to_seq: 2, truncated: true, rebuild: false,
    }),
  }).runtimes[submittedGapSid];
  assert.equal(crossGenerationGap.turns.some((turn: Turn) =>
    turn.id === submittedGapMessage), false,
  "a different wrapper generation cannot inherit the old local owner");
  const rebuiltSubmittedGap = reduce(submittedGapBeforeReplay, {
    type: "event", event: event({
      type: "replay_start", sid: submittedGapSid,
      generation: submittedGapGeneration,
      from_seq: 1, to_seq: 2, truncated: false, rebuild: true,
    }),
  }).runtimes[submittedGapSid];
  assert.equal(rebuiltSubmittedGap.turns.some((turn: Turn) =>
    turn.id === submittedGapMessage), false,
  "a wrapper rebuild still reconstructs narrative solely from source");
  for (const frame of [
    event({ type: "process", sid: submittedGapSid, seq: 102,
      item_id: "submitted-gap-compaction", kind: "compaction", phase: "end",
      status: "succeeded", turn_id: submittedGapContinuation,
      title: "压缩上下文" }),
    event({ type: "assistant_msg_start", sid: submittedGapSid, seq: 103,
      message_id: "submitted-gap-live-answer", channel: "final" }),
    event({ type: "delta", sid: submittedGapSid, seq: 104,
      message_id: "submitted-gap-live-answer", channel: "final",
      text: submittedGapAnswer }),
    event({ type: "assistant_msg_end", sid: submittedGapSid, seq: 105,
      message_id: "submitted-gap-live-answer", channel: "final" }),
    event({ type: "replay_end", sid: submittedGapSid, to_seq: 105,
      truncated: true }),
  ]) {
    submittedGapState = reduce(submittedGapState, {
      type: "event", event: frame,
    });
  }
  const submittedLaggingHistory = (buildSeq: number): History => event({
    type: "history", sid: submittedGapSid, session_id: submittedGapSid,
    revision: submittedGapRevision, generation: submittedGapGeneration,
    build_seq: buildSeq, live_seq: 105, authoritative: true,
    in_progress: true, external: false, has_more: true,
    oldest_id: "submitted-gap-previous",
    newest_id: "submitted-gap-previous", detail: "summary", events: [],
    compaction_continuation_turn_ids: [
      submittedGapNativeTurn, submittedGapContinuation,
    ],
    turns: [{
      id: "submitted-gap-previous", prompt: "上一轮", blocks: [],
      done: true, detailEventCount: 0, detailLoaded: false,
      ts: 1_000, doneTs: 2_000,
    }],
  }) as History;
  for (const buildSeq of [8, 9]) {
    submittedGapState = reduce(submittedGapState, {
      type: "event", event: submittedLaggingHistory(buildSeq),
    });
  }
  const submittedCanonicalHistory = (buildSeq: number): History => event({
    type: "history", sid: submittedGapSid, session_id: submittedGapSid,
    revision: submittedGapRevision, generation: submittedGapGeneration,
    build_seq: buildSeq, live_seq: 105, authoritative: true,
    in_progress: true, external: false, has_more: true,
    oldest_id: "submitted-gap-previous",
    newest_id: "submitted-gap-history-message", detail: "summary", events: [],
    compaction_continuation_turn_ids: [
      submittedGapNativeTurn, submittedGapContinuation,
    ],
    turns: [{
      id: "submitted-gap-previous", prompt: "上一轮", blocks: [],
      done: true, detailEventCount: 0, detailLoaded: false,
      ts: 1_000, doneTs: 2_000,
    }, {
      id: "submitted-gap-history-message",
      clientMsgId: submittedGapMessage,
      forkPointId: submittedGapNativeTurn,
      prompt: submittedGapPrompt,
      blocks: [{
        kind: "text", message_id: "submitted-gap-history-answer",
        channel: "final", text: submittedGapAnswer, done: true,
      }],
      done: false, detailEventCount: 2, detailLoaded: false, ts: 10_000,
    }],
  }) as History;
  submittedGapState = reduce(submittedGapState, {
    type: "event", event: submittedCanonicalHistory(10),
  });
  submittedGapState = reduce(submittedGapState, {
    type: "focus_session", sid: submittedGapOtherSid,
  });
  submittedGapState = reduce(submittedGapState, {
    type: "focus_session", sid: submittedGapSid,
  });
  submittedGapState = reduce(submittedGapState, {
    type: "event", event: submittedCanonicalHistory(11),
  });
  const submittedRecovered = submittedGapState.runtimes[submittedGapSid];
  const submittedRows = submittedRecovered.turns.filter(
    (turn: Turn) => turn.prompt === submittedGapPrompt);
  assert.equal(submittedRows.length, 1,
    "canonical refocus history replaces rather than duplicates the live row");
  assert.equal(submittedRows[0].blocks.filter((block: Block) =>
    block.kind === "text" && block.text === submittedGapAnswer).length, 1,
  "regenerated History/live assistant ids still render the answer once");
  const submittedOwner = displayActiveTurnOwnerId(
    submittedRecovered.liveOwner?.turnId,
    submittedRecovered.acceptancePending,
  );
  assert.deepEqual(activeTurnCandidateIds(
    submittedRecovered.turns,
    submittedOwner,
    submittedRecovered.state !== "idle"
      || !!submittedRecovered.acceptancePending,
  ), [submittedRows[0].id],
  "refocus leaves exactly one display row for the still-running spark");

  const rollbackGapSid = "compact-gap-real-rollback";
  const rollbackGap = reduce({ ...initialState, focusedSid: rollbackGapSid,
    runtimes: { [rollbackGapSid]: compactGapRuntime() },
  }, { type: "event", event: event({
    type: "history_invalidated", sid: rollbackGapSid,
    session_id: rollbackGapSid, revision: "compact-gap-after-rollback",
    reason: "rollback",
  }) }).runtimes[rollbackGapSid];
  assert.deepEqual(rollbackGap.turns, [],
    "a real source rollback remains destructive");
  assert.equal(rollbackGap.pendingLiveBinding, null);

  const sid = "history-live-block-order";
  let state = {
    ...initialState,
    focusedSid: sid,
    sessions: [{
      session_id: sid,
      engine: "codex" as const,
      space: "code" as const,
    }],
    runtimes: { [sid]: createRuntime() },
  };

  const sparkSid = "new-submit-spark-owner";
  const settledRuntime = createRuntime();
  settledRuntime.state = "idle";
  settledRuntime.turns = [{
    id: "settled-previous-turn", prompt: "old", blocks: [], done: true,
  }];
  settledRuntime.liveOwner = { turnId: "settled-previous-turn", seq: 20 };
  const submittedSparkState = reduce({
    ...initialState,
    focusedSid: sparkSid,
    runtimes: { [sparkSid]: settledRuntime },
  }, {
    type: "query_sent", sid: sparkSid, prompt: "new", msg_id: "new-turn",
    ts: 21_000,
  });
  const submittedSparkRuntime = submittedSparkState.runtimes[sparkSid];
  assert.deepEqual(activeTurnCandidateIds(
    submittedSparkRuntime.turns,
    displayActiveTurnOwnerId(
      submittedSparkRuntime.liveOwner?.turnId,
      submittedSparkRuntime.acceptancePending,
    ),
    submittedSparkRuntime.state !== "idle"
      || !!submittedSparkRuntime.acceptancePending,
  ), ["new-turn"],
  "query_sent moves the spark directly to the optimistic tail row");

  for (const stateFirst of [true, false]) {
    let commandState = {
      ...initialState, focusedSid: sparkSid,
      runtimes: { [sparkSid]: createRuntime() },
    };
    const frames = [
      { type: "state", sid: sparkSid, state: "running", msg_id: "compact-command" },
      { type: "user_msg", sid: sparkSid, msg_id: "compact-command", prompt: "/compact" },
    ];
    if (!stateFirst) frames.reverse();
    frames.forEach((frame, index) => {
      commandState = reduce(commandState, { type: "event", event: event({ ...frame, seq: 30 + index }) });
    });
    const runtime = commandState.runtimes[sparkSid];
    assert.equal(exactActiveTurnId(runtime.turns, runtime.liveOwner?.turnId, true), "compact-command",
      "a native command has an exact spark owner before its native user UUID echo");
    commandState = reduce(commandState, { type: "event", event: event({
      type: "state", sid: sparkSid, state: "running", msg_id: "stale-command", seq: 29,
    }) });
    assert.equal(commandState.runtimes[sparkSid].liveOwner?.turnId, "compact-command",
      "an older named state cannot steal the live command owner");
    for (const frame of [
      { type: "turn_end", sid: sparkSid, checkpoint_id: "compact-command", seq: 32,
        result: { subtype: "success", is_error: false } },
      { type: "state", sid: sparkSid, state: "idle", seq: 33 },
      { type: "state", sid: sparkSid, state: "running", msg_id: "compact-command", seq: 34 },
    ]) commandState = reduce(commandState, { type: "event", event: event(frame) });
    assert.equal(commandState.runtimes[sparkSid].liveOwner, null,
      "a completed command cannot be revived by a later progress label");
  }

  for (const liveEvent of [
    event({ type: "state", sid, state: "running", seq: 1 }),
    event({ type: "user_msg", sid,
      msg_id: "ordered-live-turn", prompt: "inspect", seq: 2 }),
    event({ type: "assistant_msg_start", sid,
      message_id: "ordered-live-comment-a", channel: "commentary", seq: 3 }),
    event({ type: "delta", sid,
      message_id: "ordered-live-comment-a", channel: "commentary",
      text: "live A", seq: 4 }),
    event({ type: "assistant_msg_end", sid,
      message_id: "ordered-live-comment-a", channel: "commentary", seq: 5 }),
    event({ type: "tool_use", sid,
      message_id: "ordered-live-tool-envelope-a",
      tool_use_id: "ordered-live-tool-a", tool: "Read",
      input: { file_path: "/tmp/a" }, seq: 6 }),
    event({ type: "tool_result", sid,
      tool_use_id: "ordered-live-tool-a", content: "live result A",
      is_error: false, seq: 7 }),
    event({ type: "assistant_msg_start", sid,
      message_id: "ordered-live-comment-b", channel: "commentary", seq: 8 }),
    event({ type: "delta", sid,
      message_id: "ordered-live-comment-b", channel: "commentary",
      text: "live B", seq: 9 }),
    event({ type: "assistant_msg_end", sid,
      message_id: "ordered-live-comment-b", channel: "commentary", seq: 10 }),
    event({ type: "tool_use", sid,
      message_id: "ordered-live-tool-envelope-b",
      tool_use_id: "ordered-live-tool-b", tool: "Bash",
      input: { command: "pwd" }, seq: 11 }),
  ]) {
    state = reduce(state, { type: "event", event: liveEvent });
  }
  state = reduce(state, {
    type: "event",
    event: event({
      type: "history",
      sid,
      session_id: sid,
      revision: "ordered-live-r1",
      generation: "ordered-live-g1",
      build_seq: 1,
      live_seq: 11,
      detail: "summary",
      has_more: false,
      in_progress: true,
      events: [],
      turns: [{
        id: "ordered-live-turn",
        prompt: "inspect",
        done: false,
        blocks: [
          { kind: "text", message_id: "ordered-live-comment-a",
            channel: "commentary", text: "canonical A", done: true },
          { kind: "text", message_id: "ordered-live-comment-b",
            channel: "commentary", text: "canonical B", done: true },
        ],
      }],
    }),
  });

  const blocks: Block[] = state.runtimes[sid].turns[0].blocks;
  assert.deepEqual(
    blocks.map(blockIdentity),
    ["ordered-live-comment-a", "ordered-live-tool-a",
      "ordered-live-comment-b", "ordered-live-tool-b"],
    "the real History reducer preserves complete live tool chronology",
  );
  assert.equal(
    blocks[0].kind === "text" ? blocks[0].text : null,
    "canonical A",
    "chronology restoration must retain History text payload authority",
  );
  const toolResult = blocks[1].kind === "tool" ? blocks[1].result : null;
  assert.equal(toolResult?.content, "live result A",
    "chronology restoration must retain the live tool result");
  assert.equal(toolResult?.is_error, false,
    "chronology restoration must retain the live tool lifecycle");

  const idleSid = "codex-shared-cli-idle-projection";
  const idleRevision = "codex-shared-cli-idle-r1";
  const idleGeneration = "codex-shared-cli-idle-g1";
  const openObserved = (): Turn => ({
    id: "shared-cli-completed-row", prompt: "done already", done: true,
    detailEventCount: 1,
    blocks: [{ kind: "process", item_id: "shared-cli-replayed-process",
      processKind: "command", phase: "start", status: "running",
      title: "CLI replay", output: "keep this output", done: false }],
  });
  const summaryTurn = {
    id: "shared-cli-completed-row", prompt: "done already", done: true,
    detailEventCount: 1, detailLoaded: false,
    blocks: [{ kind: "text" as const, message_id: "shared-cli-final",
      channel: "final" as const, text: "complete", done: true }],
  };
  const idleHistory = event({
    type: "history", sid: idleSid, session_id: idleSid,
    revision: idleRevision, generation: idleGeneration,
    build_seq: 2, live_seq: 40, authoritative: true,
    detail: "summary", in_progress: false, has_more: false,
    newest_id: summaryTurn.id, events: [], turns: [summaryTurn],
  });
  let idleState = {
    ...initialState,
    focusedSid: idleSid,
    sessions: [{ session_id: idleSid, engine: "codex" as const }],
    runtimes: {
      [idleSid]: {
        ...createRuntime(), state: "idle" as const,
        historyRevision: idleRevision, historyGeneration: idleGeneration,
        lastLiveSeq: 40, liveDetailTurnIds: [summaryTurn.id],
        turns: [openObserved()],
      },
    },
  };
  idleState = reduce(idleState, { type: "event", event: idleHistory });
  const repaired = idleState.runtimes[idleSid].turns[0];
  const repairedProcess = repaired.detailProjection?.blocks.find(
    (block: Block) => block.kind === "process");
  assert.equal(idleState.runtimes[idleSid].state, "idle");
  assert.equal(repairedProcess?.done, true,
    "a passive shared CLI holder cannot reactivate completed Codex detail");
  assert.equal(repairedProcess?.kind === "process"
    ? repairedProcess.output : null, "keep this output",
  "idle History repair retains the collapsed process payload");
  const { ChatView } = await reducerHarness.ssrLoadModule(
    "/src/components/ChatView.tsx");
  const interruptedCliMarkup = renderToStaticMarkup(createElement(ChatView, {
    sid: rewindSid, engine: "claude", turns: [firstTurn, { ...storyTurn, interrupted: true }],
  }));
  assert.match(interruptedCliMarkup, /已打断/);
  assert.match(interruptedCliMarkup, /Once upon a time/);
  // Goal can start its successor milliseconds after a terminal, without an
  // intervening idle state. Match the wrapper's ordered binding/state/anchor
  // contract; only the successor may own the running spark and process label.
  for (const legacyLiveFallbackBlocked of [false, true]) {
    const sid = "goal-successor-handoff";
    const oldId = "completed-goal-turn";
    const nextId = "next-goal-turn";
    const oldTurn: Turn = {
      id: oldId, forkPointId: oldId, prompt: "", done: true,
      blocks: [{ kind: "text", message_id: "old-goal-answer",
        channel: "final", text: "checkpoint saved", done: true }],
    };
    let handoff = {
      ...initialState, focusedSid: sid,
      runtimes: { [sid]: {
        ...createRuntime(), state: "running", legacyLiveFallbackBlocked,
        turns: [oldTurn], liveOwner: { turnId: oldId, seq: 50 },
        lastLiveSeq: 50,
      } },
    };
    const apply = (body: Record<string, unknown>) => {
      handoff = reduce(handoff, { type: "event", event: event({ sid, ...body }) });
    };
    apply({ type: "turn_binding", msg_id: nextId, turn_id: nextId, seq: 51 });
    apply({ type: "state", state: "running", msg_id: nextId, seq: 52 });
    assert.equal(handoff.runtimes[sid].liveOwner?.turnId, nextId,
      "the successor owns activity before its first output, without going idle");
    apply({ type: "user_msg", msg_id: nextId, prompt: "", seq: 53 });
    apply({ type: "assistant_msg_start", message_id: "next-goal-commentary",
      channel: "commentary", seq: 54 });
    apply({ type: "delta", message_id: "next-goal-commentary",
      channel: "commentary", text: "continue from the checkpoint", seq: 55 });
    apply({ type: "assistant_msg_end", message_id: "next-goal-commentary", seq: 56 });
    const runtime = handoff.runtimes[sid];
    const activeId = exactActiveTurnId(runtime.turns, runtime.liveOwner?.turnId, true);
    assert.equal(activeId, nextId);
    assert.equal(runtime.turns.length, 2);
    assert.equal(runtime.turns[0].done, true);
    assert.equal(runtime.turns[1].done, false);
    const renderRow = (turn: Turn) => renderToStaticMarkup(createElement(ChatView, {
      sid, turns: [turn], engine: "codex", activeTurnId: activeId,
      onEdit: () => {}, onGetDiff: () => {}, onLoadDetail: () => {},
    }));
    const previousMarkup = renderRow(runtime.turns[0]);
    assert.doesNotMatch(previousMarkup, /class="turn-working"/,
      "the completed Goal row must release its animated spark");
    assert.match(previousMarkup, /class="turn-done-mark"/);
    const successorMarkup = renderRow(runtime.turns[1]);
    assert.match(successorMarkup, /class="turn-working"/,
      "the latest automatic Goal row owns the animated spark");
    assert.match(successorMarkup, /turn-process-label running/,
      "a completed commentary item is not a completed enclosing Goal turn");

    // A native CLI user item can refine the initial native-turn binding.
    // It must keep one row rather than duplicating the automatic placeholder.
    apply({ type: "user_msg", msg_id: "official-user-item", prompt: "continue", seq: 57 });
    apply({ type: "turn_binding", msg_id: "official-user-item", turn_id: nextId, seq: 58 });
    const refined = handoff.runtimes[sid];
    assert.equal(refined.turns.length, 2);
    assert.equal(refined.turns[1].forkPointId, nextId);
    assert.equal(refined.turns[1].prompt, "continue");
    assert.equal(exactActiveTurnId(refined.turns, refined.liveOwner?.turnId, true),
      refined.turns[1].id);
  }
  const idleMarkup = renderToStaticMarkup(createElement(ChatView, {
    sid: idleSid, turns: [repaired], engine: "codex",
    onEdit: () => {}, onGetDiff: () => {}, onLoadDetail: () => {},
  }));
  assert.doesNotMatch(idleMarkup, /class="turn-working"/,
    "a passive CLI holder cannot leave the working spark animated");
  assert.match(idleMarkup, /class="turn-done-mark"/,
    "the completed row returns to its static terminal spark");
  assert.match(idleMarkup, /aria-expanded="false"/,
    "the completed process disclosure stays settled instead of flapping open");

  const claudeTerminalSid = "claude-terminal-restored-foreground";
  const claudeTerminalTurnId = "claude-terminal-user";
  const claudeTerminalRevision = "claude-terminal-r1";
  const claudeTerminalGeneration = "claude-terminal-g1";
  let claudeTerminalState = {
    ...initialState,
    focusedSid: claudeTerminalSid,
    sessions: [{
      session_id: claudeTerminalSid,
      engine: "claude" as const,
      space: "code" as const,
    }],
    runtimes: { [claudeTerminalSid]: {
      ...createRuntime(),
      state: "idle" as const,
      historyRevision: claudeTerminalRevision,
      historyGeneration: claudeTerminalGeneration,
      lastLiveSeq: 80,
      liveDetailTurnIds: [claudeTerminalTurnId],
      turns: [{
        id: claudeTerminalTurnId,
        prompt: "inspect",
        done: true,
        doneTs: 20_000,
        forkPointId: "claude-terminal-assistant",
        detailEventCount: 2,
        blocks: [{
          kind: "tool" as const,
          message_id: "claude-open-tool-message",
          tool_use_id: "claude-open-tool",
          tool: "Bash",
          input: { command: "tail output" },
          output: "retained output",
          done: false,
        }, {
          kind: "process" as const,
          item_id: "claude-background-agent",
          processKind: "agent" as const,
          phase: "update" as const,
          status: "running" as const,
          title: "background agent",
          background: true,
          done: false,
        }],
      }],
    } },
  };
  claudeTerminalState = reduce(claudeTerminalState, {
    type: "event",
    event: event({
      type: "history",
      sid: claudeTerminalSid,
      session_id: claudeTerminalSid,
      revision: claudeTerminalRevision,
      generation: claudeTerminalGeneration,
      build_seq: 2,
      live_seq: 80,
      authoritative: true,
      detail: "summary",
      in_progress: false,
      has_more: false,
      newest_id: claudeTerminalTurnId,
      events: [],
      turns: [{
        id: claudeTerminalTurnId,
        prompt: "inspect",
        done: true,
        doneTs: 20_000,
        forkPointId: "claude-terminal-assistant",
        detailEventCount: 2,
        detailLoaded: false,
        blocks: [{
          kind: "text",
          message_id: "claude-terminal-final",
          channel: "final",
          text: "complete",
          done: true,
        }],
      }],
    }),
  });
  const repairedClaudeTurn =
    claudeTerminalState.runtimes[claudeTerminalSid].turns[0];
  const repairedClaudeTool = repairedClaudeTurn.detailProjection?.blocks.find(
    (block: Block) => block.kind === "tool");
  const preservedClaudeAgent = repairedClaudeTurn.detailProjection?.blocks.find(
    (block: Block) => block.kind === "process"
      && block.background === true);
  assert.equal(repairedClaudeTool?.done, true,
    "an authoritative Claude terminal settles restored foreground tools");
  assert.equal(preservedClaudeAgent?.done, false,
    "an authoritative parent terminal preserves detached background Agent work");

  const loadedClaudeSid = "claude-terminal-loaded-background";
  let loadedClaudeState = {
    ...initialState,
    focusedSid: loadedClaudeSid,
    sessions: [{
      session_id: loadedClaudeSid,
      engine: "claude" as const,
      space: "code" as const,
    }],
    runtimes: { [loadedClaudeSid]: {
      ...createRuntime(),
      state: "idle" as const,
      historyRevision: "claude-loaded-r1",
      historyGeneration: "claude-loaded-g1",
      lastLiveSeq: 12,
      turns: [{
        id: "claude-loaded-turn", prompt: "delegate", done: true,
        detailLoaded: true, blocks: [],
        detailProjection: {
          segments: [{
            pageKey: "claude-loaded-page", before: null, events: [],
            hasMore: false, oldestCursor: null, hasNewer: false,
            newerCursor: null, encodedChars: 0,
          }],
          blocks: [{
            kind: "process" as const,
            item_id: "claude-loaded-agent",
            processKind: "agent" as const,
            phase: "update" as const,
            status: "running" as const,
            title: "detached agent",
            background: true,
            done: false,
          }],
          capped: false, hasMore: false, oldestCursor: null,
          hasNewer: false, newerCursor: null,
        },
      }],
    } },
  };
  loadedClaudeState = reduce(loadedClaudeState, {
    type: "event",
    event: event({
      type: "history",
      sid: loadedClaudeSid,
      session_id: loadedClaudeSid,
      revision: "claude-loaded-r1",
      generation: "claude-loaded-g1",
      build_seq: 2,
      live_seq: 12,
      authoritative: true,
      detail: "summary",
      in_progress: false,
      has_more: false,
      newest_id: "claude-loaded-turn",
      events: [],
      turns: [{
        id: "claude-loaded-turn", prompt: "delegate", done: true,
        detailEventCount: 1, detailLoaded: false, blocks: [],
      }],
    }),
  });
  assert.equal(loadedClaudeState.runtimes[loadedClaudeSid].turns[0]
    .detailProjection?.blocks[0]?.done, false,
  "a settled summary preserves an already-loaded detached Agent projection");

  const repairedClaudeMarkup = renderToStaticMarkup(createElement(ChatView, {
    sid: claudeTerminalSid,
    turns: [repairedClaudeTurn],
    engine: "claude",
    onEdit: () => {},
    onGetDiff: () => {},
    onFork: () => {},
  }));
  assert.doesNotMatch(repairedClaudeMarkup, /class="turn-working"/);
  assert.match(repairedClaudeMarkup, /class="ubub-meta ai-meta"/,
    "the completed Claude reply regains its completion footer");
  assert.match(repairedClaudeMarkup, /aria-label="复制"/);
  assert.match(repairedClaudeMarkup, /aria-label="派生"/);
  assert.match(repairedClaudeMarkup, /class="turn-done-mark"/);

  const shortClaudeSid = "claude-short-known-head";
  let shortClaudeState = {
    ...initialState,
    focusedSid: shortClaudeSid,
    sessions: [{
      session_id: shortClaudeSid,
      engine: "claude" as const,
      space: "code" as const,
    }],
    runtimes: { [shortClaudeSid]: {
      ...createRuntime(), loading: true,
    } },
  };
  shortClaudeState = reduce(shortClaudeState, {
    type: "event",
    event: event({
      type: "history",
      sid: shortClaudeSid,
      session_id: shortClaudeSid,
      revision: "claude-short-r1",
      generation: "claude-short-g1",
      build_seq: 1,
      live_seq: 0,
      authoritative: true,
      detail: "summary",
      in_progress: false,
      has_more: false,
      events: [],
      turns: [],
    }),
  });
  assert.equal(
    shortClaudeState.runtimes[shortClaudeSid].historyHeadKnown,
    true,
    "an authoritative empty/short head records that history is already at its start",
  );
  shortClaudeState = reduce(shortClaudeState, {
    type: "focus_session", sid: "another-short-session",
  });
  shortClaudeState = reduce(shortClaudeState, {
    type: "focus_session", sid: shortClaudeSid,
  });
  assert.equal(shortClaudeState.runtimes[shortClaudeSid].loading, false,
    "refocusing a known history start cannot flash the initial history loader");

  const restartedShortClaudeState = reduce(shortClaudeState, {
    type: "event",
    event: event({
      type: "snapshot",
      sid: shortClaudeSid,
      cc_session_id: shortClaudeSid,
      generation: "claude-short-g2",
      state: "idle",
    }),
  });
  assert.equal(
    restartedShortClaudeState.runtimes[shortClaudeSid].historyHeadKnown,
    false,
    "a new wrapper generation revokes the previous empty-head proof",
  );
  assert.equal(
    restartedShortClaudeState.runtimes[shortClaudeSid].loading,
    true,
    "an empty session waits for new-generation History after wrapper restart",
  );

  // A complete authoritative first page, followed by live output, is different
  // from paint-only cache data. Archiving/refocusing refreshes just the newest
  // page: it must not advertise older data above an already visible first turn.
  for (const engine of ["dsh", "claude", "codex"] as const) {
    const sid = `${engine}-archive-history-floor`;
    const generation = `${engine}-archive-generation`;
    const first = { id: "first", prompt: "First question", blocks: [], done: true };
    const latest = { id: "later", prompt: "Later question", blocks: [], done: true };
    const head = (turns: unknown[], has_more: boolean, build_seq: number) => event({
      type: "history", sid, session_id: sid, revision: "floor-revision", generation,
      detail: "summary", events: [], turns, has_more, oldest_id: turns === full ? "first" : "later",
      in_progress: false, authoritative: true, build_seq, live_seq: 10,
    });
    const full = [first];
    let floorState = reduce({ ...initialState, focusedSid: sid,
      sessions: [{ session_id: sid, engine, space: "code" }],
    }, { type: "event", event: head(full, false, 1) });
    const emit = (body: Record<string, unknown>) => {
      floorState = reduce(floorState, { type: "event", event: event({ sid, ...body }) });
    };
    emit({ type: "user_msg", msg_id: "later", prompt: "Later question", seq: 1 });
    emit({ type: "turn_binding", msg_id: "later", turn_id: "later-native", seq: 2 });
    emit({ type: "turn_end", turn_id: "later-native", seq: 3,
      result: { subtype: "success", is_error: false, duration_ms: 1 } });
    assert.equal(floorState.runtimes[sid].hasLoadedOlderHistory, false);
    assert.equal(floorState.runtimes[sid].hasMore, false);
    const liveState = floorState;
    floorState = { ...floorState, sessions: [{ session_id: sid, engine, space: "code", tag: "archived" }] };
    floorState = reduce(floorState, { type: "event", event: head([latest], true, 2) });
    assert.deepEqual(floorState.runtimes[sid].turns.map((t: { id: string }) => t.id), ["first", "later"]);
    assert.equal(floorState.runtimes[sid].hasMore, false, `${engine}: complete live history survives archive refresh`);
    assert.equal(floorState.runtimes[sid].oldestId, "first");
    for (const changed of [{ revision: "replacement-revision" }, { generation: "restarted-wrapper" }]) {
      const reset = reduce(liveState, { type: "event", event: { ...head([latest], true, 2), ...changed } });
      assert.equal(reset.runtimes[sid].hasMore, true, "a changed authority revokes the old history floor");
    }
    const cached = reduce({ ...initialState, focusedSid: sid }, {
      type: "hydrate_cache", sid, revision: "floor-revision", generation,
      historyAtStart: true, turns: [first, latest],
    });
    const validatedCache = reduce(cached, { type: "event", event: head([latest], true, 2) });
    assert.equal(validatedCache.runtimes[sid].hasMore, true, "a persisted head flag alone cannot hide unseen older history");
  }

  const staleCacheSid = "claude-empty-stale-cache-generation";
  let staleCacheState = {
    ...initialState,
    focusedSid: staleCacheSid,
    sessions: [{
      session_id: staleCacheSid,
      engine: "claude" as const,
      space: "code" as const,
    }],
    runtimes: { [staleCacheSid]: {
      ...createRuntime(), loading: true,
    } },
  };
  staleCacheState = reduce(staleCacheState, {
    type: "event",
    event: event({
      type: "snapshot",
      sid: staleCacheSid,
      cc_session_id: staleCacheSid,
      generation: "claude-cache-live-g2",
      state: "idle",
    }),
  });
  staleCacheState = reduce(staleCacheState, {
    type: "hydrate_cache",
    sid: staleCacheSid,
    turns: [],
    revision: "claude-cache-old-r1",
    generation: "claude-cache-old-g1",
    historyAtStart: true,
  });
  assert.deepEqual({
    controlGeneration:
      staleCacheState.runtimes[staleCacheSid].controlGeneration,
    historyGeneration:
      staleCacheState.runtimes[staleCacheSid].historyGeneration,
    historyHeadKnown:
      staleCacheState.runtimes[staleCacheSid].historyHeadKnown,
    loading: staleCacheState.runtimes[staleCacheSid].loading,
  }, {
    controlGeneration: "claude-cache-live-g2",
    historyGeneration: null,
    historyHeadKnown: false,
    loading: true,
  }, "a paint-only empty cache cannot roll a live generation backwards");
  const staleCacheFallback = reduce(staleCacheState, {
    type: "hydrate_cache",
    sid: staleCacheSid,
    turns: [],
    revision: null,
  });
  assert.equal(staleCacheFallback.runtimes[staleCacheSid].loading, false,
    "the cache timeout fallback still releases an otherwise silent loader");

  const rekeyTempSid = "tmp-known-empty-head";
  const rekeyRealSid = "claude-known-empty-head";
  const rekeyedKnownHead = reduce({
    ...initialState,
    focusedSid: rekeyTempSid,
    sessions: [{
      session_id: rekeyTempSid,
      engine: "claude" as const,
      space: "code" as const,
    }],
    runtimes: {
      [rekeyTempSid]: {
        ...createRuntime(), loading: true,
        controlGeneration: "claude-rekey-g1",
      },
      [rekeyRealSid]: {
        ...createRuntime(), loading: false,
        controlGeneration: "claude-rekey-g1",
        historyGeneration: "claude-rekey-g1",
        historyRevision: "claude-rekey-r1",
        historyHeadKnown: true,
      },
    },
  }, {
    type: "event",
    event: event({
      type: "session_rekey",
      sid: rekeyTempSid,
      old_key: rekeyTempSid,
      session_id: rekeyRealSid,
    }),
  });
  assert.deepEqual({
    historyRevision:
      rekeyedKnownHead.runtimes[rekeyRealSid].historyRevision,
    historyGeneration:
      rekeyedKnownHead.runtimes[rekeyRealSid].historyGeneration,
    historyHeadKnown:
      rekeyedKnownHead.runtimes[rekeyRealSid].historyHeadKnown,
    loading: rekeyedKnownHead.runtimes[rekeyRealSid].loading,
  }, {
    historyRevision: "claude-rekey-r1",
    historyGeneration: "claude-rekey-g1",
    historyHeadKnown: true,
    loading: false,
  }, "rekey keeps empty-head readiness with the selected History authority");

  shortClaudeState = reduce(shortClaudeState, {
    type: "event",
    event: event({
      type: "history_invalidated",
      sid: shortClaudeSid,
      session_id: shortClaudeSid,
      revision: "claude-short-r2",
      reason: "rollback",
    }),
  });
  assert.equal(
    shortClaudeState.runtimes[shortClaudeSid].historyHeadKnown,
    false,
    "a rollback revokes the old history-start proof",
  );
  assert.equal(shortClaudeState.runtimes[shortClaudeSid].loading, true,
    "an invalidated empty projection keeps the truthful cold-history loader");

  const repairedPlanOnlyMarkup = renderToStaticMarkup(createElement(ChatView, {
    sid: "repaired-plan-summary-session",
    turns: [repairedPlanOnlyDeferredDetail],
    engine: "codex", onEdit: () => {}, onGetDiff: () => {},
    onLoadDetail: () => {},
    externalPlanProgress: {
      turnId: repairedPlanOnlyDeferredDetail.id,
      itemId: deferredPlan.kind === "process" ? deferredPlan.item_id : "",
    },
  }));
  assert.match(repairedPlanOnlyMarkup, /已处理/,
    "lifting a Plan into the session strip retains the process disclosure");
  assert.match(repairedPlanOnlyMarkup, /75 项/);

  const directAnswerMarkup = renderToStaticMarkup(createElement(ChatView, {
    sid: "direct-answer-session",
    turns: [{
      id: "direct-answer-turn", prompt: "你好", done: true,
      detailEventCount: 0, detailLoaded: false,
      blocks: [{
        kind: "text", message_id: "direct-answer-final", channel: "final",
        text: "你好。", done: true,
      }],
    }],
    engine: "codex", onEdit: () => {}, onGetDiff: () => {},
    onLoadDetail: () => {},
  }));
  assert.doesNotMatch(directAnswerMarkup, /已处理/,
    "a direct answer with no process remains free of a synthetic disclosure");

  const compactToolGapTurn: Turn = {
    id: "compact-tool-gap", clientMsgId: "compact-client",
    historyTurnId: "compact-history", prompt: "继续长任务", done: true,
    forkPointId: "compact-fork-point",
    ts: Date.UTC(2026, 7, 20, 9, 10),
    doneTs: Date.UTC(2026, 7, 20, 9, 11),
    blocks: [{
      kind: "process", item_id: "completed-before-compact",
      processKind: "command", phase: "end", status: "succeeded",
      title: "压缩前工具已完成", done: true,
    }, {
      kind: "text", message_id: "internal-compact-summary",
      channel: "final", text: "内部压缩摘要", done: true,
    }],
  };
  const compactToolGapMarkup = renderToStaticMarkup(createElement(ChatView, {
    sid: idleSid, turns: [compactToolGapTurn], engine: "codex",
    activeTurnId: compactToolGapTurn.id,
    onEdit: () => {}, onGetDiff: () => {}, onFork: () => {},
  }));
  assert.match(compactToolGapMarkup, /turn-process-label running status-shimmer is-active/,
    "an exact active task keeps its process disclosure running across a compact tool gap");
  assert.match(compactToolGapMarkup,
    /class="turn-working"[\s\S]*处理中/,
    "an internal final answer cannot settle the exact enclosing native task");
  assert.match(compactToolGapMarkup, /class="turn-process open"/,
    "running History refreshes do not repeatedly collapse the active process");
  assert.doesNotMatch(compactToolGapMarkup, /class="ubub-meta ai-meta"/,
    "a compact continuation cannot expose completion metadata while working");
  assert.doesNotMatch(compactToolGapMarkup, /aria-label="派生"/,
    "a compact continuation cannot expose fork while working");
  assert.equal(
    compactToolGapMarkup.match(/class="ubub-time"/g)?.length ?? 0,
    1,
    "the user prompt keeps its timestamp without an early completion time",
  );
  const unrelatedOwnerMarkup = renderToStaticMarkup(createElement(ChatView, {
    sid: idleSid, turns: [compactToolGapTurn], engine: "codex",
    activeTurnId: "another-turn",
    onEdit: () => {}, onGetDiff: () => {}, onFork: () => {},
  }));
  assert.doesNotMatch(unrelatedOwnerMarkup, /class="turn-working"/,
    "session activity cannot leak onto a turn which does not own it");
  assert.match(unrelatedOwnerMarkup, /turn-process-label done status-shimmer/,
    "removing the exact owner settles the process exactly once");
  assert.match(unrelatedOwnerMarkup, /class="ubub-meta ai-meta"/,
    "the real terminal reveals completion metadata");
  assert.match(unrelatedOwnerMarkup, /aria-label="派生"/,
    "the real terminal reveals fork");
  assert.equal(
    unrelatedOwnerMarkup.match(/class="ubub-time"/g)?.length ?? 0,
    2,
    "the real terminal adds one completion time beside the prompt time",
  );

  const staleChildTurn: Turn = {
    id: "steer-predecessor", prompt: "start", done: true,
    historyTurnId: "shared-native-task",
    blocks: [{
      kind: "process", item_id: "late-predecessor-child",
      processKind: "agent", phase: "update", status: "running",
      title: "旧分段后台任务", done: false,
    }],
  };
  const currentSteerTurn: Turn = {
    id: "current-steer", clientMsgId: "current-steer",
    historyTurnId: "shared-native-task", prompt: "继续", done: false,
    blocks: [],
  };
  const singleOwnerMarkup = renderToStaticMarkup(createElement(ChatView, {
    sid: idleSid, turns: [staleChildTurn, currentSteerTurn], engine: "codex",
    activeTurnId: currentSteerTurn.id,
    onEdit: () => {}, onGetDiff: () => {},
  }));
  assert.equal(
    singleOwnerMarkup.match(/class="turn-working"/g)?.length ?? 0,
    1,
    "one native task may render only one session-level working spark after steer",
  );
  assert.match(singleOwnerMarkup, /旧分段后台任务/,
    "suppressing the duplicate spark keeps the predecessor process visible");
  const ambiguousOwnerMarkup = renderToStaticMarkup(createElement(ChatView, {
    sid: idleSid, turns: [staleChildTurn, currentSteerTurn], engine: "codex",
    activeTurnId: null,
    ambiguousActiveTurnIds: [staleChildTurn.id, currentSteerTurn.id],
    onEdit: () => {}, onGetDiff: () => {},
  }));
  assert.equal(
    ambiguousOwnerMarkup.match(/class="turn-working"/g)?.length ?? 0,
    1,
    "an ambiguous shared native owner still renders at most one top-level spark",
  );
  const idleAmbiguousRowsMarkup = renderToStaticMarkup(createElement(ChatView, {
    sid: idleSid, turns: [staleChildTurn, currentSteerTurn], engine: "codex",
    activeTurnId: null,
    onEdit: () => {}, onGetDiff: () => {},
  }));
  assert.doesNotMatch(idleAmbiguousRowsMarkup, /class="turn-working"/,
    "idle or missing-owner state cannot revive a cached open row");

  const currentRunningState = reduce({
    ...initialState,
    focusedSid: idleSid,
    sessions: [{ session_id: idleSid, engine: "codex" as const }],
    runtimes: { [idleSid]: {
      ...createRuntime(), state: "running" as const,
      historyRevision: idleRevision, historyGeneration: idleGeneration,
      lastLiveSeq: 40, liveDetailTurnIds: [summaryTurn.id],
      turns: [openObserved()],
    } },
  }, { type: "event", event: event({
    ...idleHistory,
    in_progress: true,
  }) });
  assert.equal(currentRunningState.runtimes[idleSid].turns[0]
    .detailProjection?.blocks.find(
      (block: Block) => block.kind === "process")?.done, false,
  "a currently running History page preserves genuine Codex process activity");

  const racedLiveState = reduce({
    ...initialState,
    focusedSid: idleSid,
    sessions: [{ session_id: idleSid, engine: "codex" as const }],
    runtimes: { [idleSid]: {
      ...createRuntime(), state: "running" as const,
      historyRevision: idleRevision, historyGeneration: idleGeneration,
      lastLiveSeq: 41, lastNarrativeSeq: 41, liveDetailTurnIds: [summaryTurn.id],
      turns: [openObserved()],
    } },
  }, { type: "event", event: idleHistory });
  const racedTurn = racedLiveState.runtimes[idleSid].turns[0];
  const racedProcess = [
    ...(racedTurn.detailProjection?.blocks ?? []),
    ...(racedTurn.liveSpillBlocks ?? []),
    ...racedTurn.blocks,
  ].find((block: Block) => block.kind === "process");
  assert.equal(racedProcess?.done, false,
    "an older idle History page cannot settle a newer live process event");

  const lostTerminalSid = "codex-idle-history-recovery-source";
  const lostTerminalState = reduce({
    ...initialState,
    focusedSid: lostTerminalSid,
    sessions: [{ session_id: lostTerminalSid, engine: "codex" as const }],
    runtimes: { [lostTerminalSid]: {
      ...createRuntime(), state: "running" as const,
      turns: [{
        id: "promptless-wrapper-generation-tail", prompt: "", done: false,
        blocks: [{
          kind: "tool" as const,
          message_id: "promptless-wrapper-generation-envelope",
          tool_use_id: "promptless-wrapper-generation-tool",
          tool: "shell", input: {}, done: true,
          result: { content: "done", is_error: false },
        }],
      }],
    } },
  }, { type: "event", event: event({
    type: "history", sid: lostTerminalSid, session_id: lostTerminalSid,
    revision: "lost-terminal-r1", generation: "lost-terminal-g1",
    build_seq: 1, live_seq: 0, authoritative: true,
    detail: "summary", in_progress: false, has_more: false,
    events: [], turns: [],
  }) });
  assert.deepEqual(
    {
      done: lostTerminalState.runtimes[lostTerminalSid].turns[0].done,
      terminalSource:
        lostTerminalState.runtimes[lostTerminalSid].turns[0].terminalSource,
      error: lostTerminalState.runtimes[lostTerminalSid].turns[0].error,
    },
    {
      done: true,
      terminalSource: "idle_history_recovery",
      error: "会话已结束，但未收到完整的终止状态。",
    },
    "a new idle-History fallback carries a machine-readable recovery source",
  );

  const cachedInput = openObserved();
  const cachedState = reduce({
    ...initialState,
    focusedSid: idleSid,
    sessions: [{ session_id: idleSid, engine: "codex" as const }],
    runtimes: { [idleSid]: createRuntime() },
  }, {
    type: "hydrate_cache", sid: idleSid, turns: [cachedInput],
    revision: idleRevision, generation: idleGeneration,
  });
  assert.equal(cachedState.runtimes[idleSid].turns[0].blocks[0].done, true,
    "an IndexedDB paint cannot animate stale completed child activity");
  assert.equal(cachedInput.blocks[0].done, false,
    "cache hydration cannot mutate its action payload");

  const delayedPlanCache: Turn = {
    id: summaryTurn.id, prompt: summaryTurn.prompt, done: true,
    blocks: [{
      kind: "process", item_id: "delayed-cached-plan",
      processKind: "plan", phase: "update", status: "running",
      title: "计划", plan: [{ step: "done", status: "inProgress" }],
      done: false,
    }],
  };
  const historyBeforeCache = reduce({
    ...initialState,
    focusedSid: idleSid,
    sessions: [{ session_id: idleSid, engine: "codex" as const }],
    runtimes: { [idleSid]: {
      ...createRuntime(), state: "running" as const,
      liveOwner: { turnId: summaryTurn.id, seq: 39 },
      turns: [summaryTurn],
    } },
  }, { type: "event", event: idleHistory });
  assert.equal(historyBeforeCache.runtimes[idleSid].liveOwner, null,
    "an authoritative idle History page retires its completed owner");
  const delayedIdleCacheState = reduce(historyBeforeCache, {
    type: "hydrate_cache", sid: idleSid, turns: [delayedPlanCache],
    revision: idleRevision, generation: idleGeneration,
  });
  const delayedIdlePlan = delayedIdleCacheState.runtimes[idleSid].turns[0]
    .detailProjection?.blocks.find((block: Block) =>
      block.kind === "process" && block.processKind === "plan");
  assert.equal(delayedIdleCacheState.runtimes[idleSid].state, "idle");
  assert.equal(delayedIdlePlan?.done, true,
    "History(idle) followed by same-scope cache hydration stays settled");

  let nextTaskBeforeBinding = reduce(historyBeforeCache, {
    type: "query_sent", sid: idleSid, prompt: "next task",
    msg_id: "next-task-client-id", ts: 50_000,
  });
  nextTaskBeforeBinding = reduce(nextTaskBeforeBinding, {
    type: "event", event: event({
      type: "state", sid: idleSid, state: "running", seq: 41,
    }),
  });
  assert.equal(nextTaskBeforeBinding.runtimes[idleSid].liveOwner, null,
    "the next running state cannot reclaim the completed owner before binding");
  const nextTaskAfterDelayedCache = reduce(nextTaskBeforeBinding, {
    type: "hydrate_cache", sid: idleSid, turns: [delayedPlanCache],
    revision: idleRevision, generation: idleGeneration,
  });
  const predecessorPlan = nextTaskAfterDelayedCache.runtimes[idleSid]
    .turns[0].detailProjection?.blocks.find((block: Block) =>
      block.kind === "process" && block.processKind === "plan");
  assert.equal(predecessorPlan?.done, true,
    "task B cannot revive task A's cached Plan before its own binding");

  const cacheAfterAuthority = (
    lastLiveSeq: number,
    lastLifecycleSeq: number,
  ) => reduce({
    ...historyBeforeCache,
    runtimes: { [idleSid]: {
      ...historyBeforeCache.runtimes[idleSid],
      state: "idle" as const,
      lastLiveSeq,
      lastLifecycleSeq,
      liveOwner: lastLiveSeq > lastLifecycleSeq
        ? { turnId: summaryTurn.id, seq: lastLiveSeq }
        : null,
    } },
  }, {
    type: "hydrate_cache", sid: idleSid, turns: [delayedPlanCache],
    revision: idleRevision, generation: idleGeneration,
  }).runtimes[idleSid].turns[0].detailProjection?.blocks.find(
    (block: Block) => block.kind === "process"
      && block.processKind === "plan");
  assert.equal(cacheAfterAuthority(41, 40)?.done, false,
    "a live frame newer than History provisionally preserves its open Plan");
  assert.equal(cacheAfterAuthority(41, 42)?.done, true,
    "a lifecycle terminal newer than that live frame settles delayed cache");

  const idleBoundaryState = reduce({
    ...initialState,
    focusedSid: idleSid,
    sessions: [{ session_id: idleSid, engine: "codex" as const }],
    runtimes: { [idleSid]: {
      ...createRuntime(), state: "running" as const,
      liveOwner: { turnId: summaryTurn.id, seq: 41 },
      turns: [openObserved()],
    } },
  }, { type: "event", event: event({
    type: "state", sid: idleSid, state: "idle", seq: 42,
  }) });
  assert.equal(idleBoundaryState.runtimes[idleSid].turns[0].blocks[0].done,
    true, "an exact Codex idle frame settles stale display-only activity");
  assert.equal(idleBoundaryState.runtimes[idleSid].turns[0].blocks[0].kind
    === "process"
    ? idleBoundaryState.runtimes[idleSid].turns[0].blocks[0].output : null,
  "keep this output", "the idle boundary preserves process payloads");
  assert.equal(idleBoundaryState.runtimes[idleSid].liveOwner, null,
    "State(idle) retires the completed turn's runtime owner");

  const resumedBackgroundState = reduce(idleBoundaryState, {
    type: "event", event: event({
      type: "process", sid: idleSid, seq: 43,
      item_id: "shared-cli-replayed-process", kind: "command",
      phase: "update", status: "running", turn_id: summaryTurn.id,
      title: "real background work resumed",
    }),
  });
  assert.equal(resumedBackgroundState.runtimes[idleSid].turns[0]
    .blocks[0].done, false,
  "a later real process event can reopen its exact settled child");

  const runningBoundaryState = reduce({
    ...initialState,
    focusedSid: idleSid,
    sessions: [{ session_id: idleSid, engine: "codex" as const }],
    runtimes: { [idleSid]: {
      ...createRuntime(), state: "idle" as const,
      turns: [openObserved()],
    } },
  }, { type: "event", event: event({
    type: "state", sid: idleSid, state: "running", seq: 42,
  }) });
  assert.equal(runningBoundaryState.runtimes[idleSid].turns[0].blocks[0].done,
    false, "a running frame cannot settle genuine Codex process activity");

  const claudeSid = "claude-background-after-terminal-history";
  let claudeState = {
    ...initialState,
    focusedSid: claudeSid,
    sessions: [{ session_id: claudeSid, engine: "claude" as const }],
    runtimes: { [claudeSid]: {
      ...createRuntime(), state: "idle" as const,
      historyRevision: "claude-background-r1",
      historyGeneration: "claude-background-g1", lastLiveSeq: 50,
      liveDetailTurnIds: ["claude-background-row"],
      turns: [{ id: "claude-background-row", prompt: "delegate", done: true,
        blocks: [{ kind: "process" as const,
          item_id: "claude-background-agent", processKind: "agent" as const,
          phase: "start" as const, status: "running" as const,
          title: "background", background: true, done: false }] }],
    } },
  };
  claudeState = reduce(claudeState, { type: "event", event: event({
    type: "history", sid: claudeSid, session_id: claudeSid,
    revision: "claude-background-r1", generation: "claude-background-g1",
    build_seq: 2, live_seq: 50, authoritative: true, detail: "summary",
    in_progress: false, has_more: false, newest_id: "claude-background-row",
    events: [], turns: [{ id: "claude-background-row", prompt: "delegate",
      done: true, detailEventCount: 1, detailLoaded: false, blocks: [] }],
  }) });
  assert.equal(claudeState.runtimes[claudeSid].turns[0]
    .detailProjection?.blocks[0]?.done, false,
  "Claude terminal repair cannot close an explicitly detached background process");
  const recoverySid = "claude-restart-history";
  const recoveryRevision = "claude-restart-r1";
  const recoveryGeneration = "claude-restart-g1";
  const recoveredAnswer: Block = {
    kind: "text", message_id: "native-completed-answer", channel: "final",
    text: "The task finished.", done: true,
  };
  const recoveredTurn: Turn = {
    id: "native-human-input", clientMsgId: "browser-human-input",
    prompt: "run task", done: true, ts: 1_000, doneTs: 9_000,
    durationMs: 8_000, blocks: [recoveredAnswer], detailLoaded: false,
    detailEventCount: 2, processDetailState: "present",
  };
  const replayFragment: Turn = {
    id: "replayed-envelope", prompt: "", done: true,
    interrupted: true, error: "会话已结束，但未收到完整的终止状态。",
    terminalSource: "idle_history_recovery", ts: 2_000, doneTs: 90_000,
    blocks: [{
      kind: "tool", message_id: "replayed-envelope", tool_use_id: "replayed-tool",
      tool: "Bash", input: { command: "true" }, done: true,
      result: { content: "finished", is_error: false },
    }, recoveredAnswer],
  };
  const recoveryHistory = event({
    type: "history", sid: recoverySid, session_id: recoverySid,
    revision: recoveryRevision, generation: recoveryGeneration,
    build_seq: 2, live_seq: 40, authoritative: true, detail: "summary",
    in_progress: false, has_more: true, newest_id: recoveredTurn.id,
    events: [], turns: [recoveredTurn],
  });
  const recoveryState = (turns: Turn[]) => ({
    ...initialState, focusedSid: recoverySid,
    sessions: [{ session_id: recoverySid, engine: "claude" as const }],
    runtimes: { [recoverySid]: {
      ...createRuntime(), state: "idle" as const,
      historyRevision: recoveryRevision, historyGeneration: recoveryGeneration,
      lastLiveSeq: 40, lastNarrativeSeq: 40, turns,
    } },
  });
  for (const fragment of [
    replayFragment,
    { ...replayFragment, terminalSource: undefined },
    { ...replayFragment, done: false, error: undefined, interrupted: undefined },
  ]) {
    const repaired = reduce(recoveryState([recoveredTurn, fragment]), {
      type: "event", event: recoveryHistory,
    }).runtimes[recoverySid].turns;
    assert.equal(repaired.length, 1,
      "an idle Claude page absorbs an unowned restart suffix with an exact native answer anchor");
    assert.equal(repaired[0].id, recoveredTurn.id);
    assert.equal(repaired[0].error, undefined);
    assert.equal(!!repaired[0].interrupted, false);
    assert.equal(repaired[0].doneTs, recoveredTurn.doneTs);
    assert.equal(repaired[0].durationMs, recoveredTurn.durationMs);
    assert.ok([...repaired[0].blocks, ...(repaired[0].detailProjection?.blocks ?? [])]
      .some(block => block.kind === "tool" && block.tool_use_id === "replayed-tool"),
    "the native process payload survives removal of its synthetic row");
  }
  const staleCompletedTurn: Turn = {
    ...recoveredTurn, interrupted: true,
    error: replayFragment.error, terminalSource: "idle_history_recovery",
    doneTs: 90_000,
  };
  const repairedCompleted = reduce(recoveryState([staleCompletedTurn]), {
    type: "event", event: recoveryHistory,
  }).runtimes[recoverySid].turns[0];
  assert.equal(repairedCompleted.error, undefined,
    "an exact canonical Claude identity replaces only the browser's idle-recovery failure");
  assert.equal(repairedCompleted.doneTs, recoveredTurn.doneTs);
  assert.equal(repairedCompleted.terminalSource, undefined);

  const unanchoredFragment: Turn = {
    ...replayFragment, blocks: [replayFragment.blocks[0]],
  };
  const unanchoredRepaired = reduce(recoveryState([recoveredTurn, unanchoredFragment]), {
    type: "event", event: recoveryHistory,
  }).runtimes[recoverySid].turns;
  assert.equal(unanchoredRepaired.length, 1,
    "a completed canonical answer removes a userless suffix whose deferred process has no visible anchor");
  const incompleteSource = {
    ...recoveryHistory, turns: [{ ...recoveredTurn, done: false, blocks: [] }],
  };
  assert.equal(reduce(recoveryState([unanchoredFragment]), {
    type: "event", event: incompleteSource,
  }).runtimes[recoverySid].turns.length, 2,
  "an incomplete source cannot discard an unowned partial process");

  for (const unprovenHistory of [
    { ...recoveryHistory, in_progress: true },
    { ...recoveryHistory, live_seq: 39 },
  ]) {
    const retained = reduce(recoveryState([staleCompletedTurn]), {
      type: "event", event: unprovenHistory,
    }).runtimes[recoverySid].turns;
    assert.equal(retained[0].error, replayFragment.error,
      "running or live-raced Claude history cannot replace an observed fallback terminal");
  }
  const realFailure = reduce(recoveryState([{
    ...staleCompletedTurn, error: "Native execution failed", terminalSource: "failed",
  }]), { type: "event", event: recoveryHistory }).runtimes[recoverySid].turns[0];
  assert.equal(realFailure.error, "Native execution failed",
    "a browser recovery repair must preserve an observed native execution failure");

  const ambiguousHistory = {
    ...recoveryHistory, turns: [recoveredTurn, {
      ...recoveredTurn, id: "another-native-input", clientMsgId: undefined,
    }],
  };
  assert.equal(reduce(recoveryState([replayFragment]), {
    type: "event", event: ambiguousHistory,
  }).runtimes[recoverySid].turns.length, 3,
  "a shared native answer identity cannot choose between two source turns");
} finally {
  await reducerHarness.close();
}
