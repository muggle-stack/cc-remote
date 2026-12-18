import assert from "node:assert/strict";
import { createServer } from "vite";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import {
  mergeAuthoritativeTurnDetail, mergeHistoryPageCopies, mergeInitialHistory,
  restoreObservedLiveTurnDetails,
} from "../src/history-merge.ts";
import { presentAsyncQuestionReplies, supplementalAnswerPrompt } from
  "../src/async-question-presentation.ts";
import { visibleMediaPrompt } from "../src/history-summary.ts";
import { PROTOCOL_VERSION } from "../src/protocol.ts";
import type { Turn } from "../src/reducer.ts";
import type { TextBlock } from "../src/domain/conversation.ts";

// A final item and a user steer can be recorded 78 ms apart inside ONE native
// task. The native task is a routing identity, not a visible conversation row.
const task = "native-task";
// Native summaries initially stamp every user segment with the enclosing
// task's start. A later source-backed page refines the accepted reply's time.
// This fixture mirrors a cache which already persisted the reply BEFORE its
// question after a bounded newest-page refresh.
const asyncTitle = "要检查哪个测试入口？";
const asyncQuestion: Turn = {
  id: "browser-question", clientMsgId: "browser-question",
  historyTurnId: "native-question", forkPointId: task,
  prompt: "检查测试入口的性能", ts: 1000, done: true, doneTs: 2000,
  blocks: [{ kind: "text", message_id: "async-question", channel: "final",
    delivery: "async", questions: [{ title: asyncTitle }],
    text: asyncTitle, done: true }],
};
const asyncReply: Turn = {
  id: "browser-reply", clientMsgId: "browser-reply",
  historyTurnId: "native-reply", forkPointId: task,
  prompt: supplementalAnswerPrompt([{ question: asyncTitle, answer: "测试入口" }]),
  ts: 1000, done: false, blocks: [],
};
const canonicalReply: Turn = {
  ...asyncReply, id: "native-reply", historyTurnId: undefined, ts: 2500,
};
const refreshOptions = {
  preserveLiveTailOpen: true, reconcileReplayOrphans: true,
  activeOwnerId: asyncReply.id, newestHistoryId: canonicalReply.id,
};
const staleAsyncRows = [asyncReply, asyncQuestion];
const repairedAsyncRows = mergeInitialHistory(
  [canonicalReply], staleAsyncRows, refreshOptions);
assert.deepEqual(repairedAsyncRows.map(turn => turn.id), [asyncQuestion.id, asyncReply.id],
  "a source user timestamp repairs the already-inverted cached question/reply");
assert.equal(repairedAsyncRows[1].ts, 2500);
assert.equal(presentAsyncQuestionReplies(repairedAsyncRows).answered.has("async-question"), true,
  "the accepted reply must not leave the original async question awaiting an answer");
assert.deepEqual(repairedAsyncRows.map(turn => turn.done), [true, false]);
assert.deepEqual(mergeInitialHistory([{ ...canonicalReply, ts: 1000 }],
  [asyncQuestion, asyncReply], refreshOptions).map(turn => turn.id),
[asyncQuestion.id, asyncReply.id],
"equal native task timestamps keep the observed order across a partial history page");
const detailRestored = mergeAuthoritativeTurnDetail(repairedAsyncRows[1], asyncReply);
assert.equal(detailRestored.ts, 2500, "old detail cannot restore the obsolete task stamp");
assert.equal(mergeHistoryPageCopies([asyncReply, detailRestored])[1]?.ts, 2500,
  "overlapping cached pages keep the newer user timestamp");

const orderedText = (id: string, liveOrder: number) => ({
  kind: "text" as const, message_id: id, channel: "commentary" as const,
  text: `progress ${id}`, done: true, liveOrder,
});
const liveSequence = ["a", "b", "c", "d", "e"].map(orderedText);
const extraTool = { kind: "tool" as const, message_id: "source-tool-parent",
  tool_use_id: "source-tool", tool: "Read", input: {}, done: true };
const sparseReply: Turn = { ...canonicalReply, blocks: [
  { ...liveSequence[1], liveOrder: undefined, text: "canonical progress b" },
  extraTool, { ...liveSequence[3], liveOrder: undefined },
] };
const interleaved = mergeInitialHistory([sparseReply], [{
  ...asyncReply, blocks: liveSequence,
}], refreshOptions)[0];
assert.deepEqual(interleaved.blocks.map(block => block.kind === "text"
  ? block.message_id : block.kind === "tool" ? block.tool_use_id : block.item_id),
["a", "b", "source-tool", "c", "d", "e"],
"a sparse source page weaves missing live work around shared native anchors");
assert.equal((interleaved.blocks[1] as TextBlock).text, "canonical progress b",
  "ordering keeps canonical payload authority");
assert.equal(new Set(interleaved.blocks).size, 6);

const history: Turn[] = ["old", "guided"].map((name, index) => ({
  id: `user-${name}`, forkPointId: task, prompt: `prompt-${name}`,
  done: true, ts: 1000 + index * 78,
  blocks: [{ kind: "text", message_id: `answer-${name}`, channel: "final",
    text: `answer ${name}`, done: true }],
}));
const oldLive: Turn = { ...history[0], id: task };
const merged = mergeInitialHistory(history, [oldLive]);
assert.equal(merged.length, 2);
assert.deepEqual(merged.map((turn) => turn.blocks.map((block) =>
  block.kind === "text" ? block.message_id : null)),
[["answer-old"], ["answer-guided"]],
"a native task alias cannot move the old final under the newer steer");
assert.equal(merged[0].prompt, "prompt-old");

// An item-free projection has insufficient evidence to select either segment.
const ambiguous = mergeInitialHistory(history, [{ ...oldLive, blocks: [] }]);
assert.equal(ambiguous.length, 3,
  "ambiguous task-only aliases wait for exact user/item identity");

// Repair a previously persisted wrong-owner copy only with exact canonical
// item ownership. Equal prose under different item ids must remain intact.
const polluted = history.map((turn) => ({ ...turn, blocks: [...turn.blocks] }));
polluted[1].blocks.unshift({ ...history[0].blocks[0] });
const repaired = mergeInitialHistory(history, polluted,
  { reconcileReplayOrphans: true }, true);
assert.deepEqual(repaired.map((turn) => turn.blocks.map((block) =>
  block.kind === "text" ? block.message_id : null)),
[["answer-old"], ["answer-guided"]]);

// Claude stores an in-flight human prompt as a queued_command attachment.
// Older cold history omitted it and assigned its final answer to the root.
// A corrected authoritative page must retain both prompts and move that exact
// answer back to the consumed input, including across an IndexedDB refresh.
const claudeRoot: Turn = {
  id: "claude-root", prompt: "original question", done: true,
  blocks: [], processDetailState: "present", detailEventCount: 2,
};
const claudeSteer: Turn = {
  id: "claude-native-steer", clientMsgId: "claude-browser-steer",
  forkPointId: "claude-final", prompt: "additional direction", done: true,
  blocks: [{ kind: "text", message_id: "claude-final", channel: "final",
    text: "final answer", done: true }],
};
let collapsed: Turn[] = [{ ...claudeRoot, forkPointId: "claude-final",
  blocks: [...claudeSteer.blocks] }];
for (let refresh = 0; refresh < 2; refresh += 1) {
  collapsed = mergeInitialHistory([claudeRoot, claudeSteer], collapsed,
    { reconcileReplayOrphans: true }, true);
  assert.deepEqual(collapsed.map(turn => turn.prompt),
    ["original question", "additional direction"]);
  assert.equal(collapsed[0].blocks.filter(block => block.kind === "text").length, 0);
  assert.deepEqual(collapsed[1].blocks.map(block =>
    block.kind === "text" ? block.message_id : null), ["claude-final"]);
}

// Two steers can materialize consecutively after compaction. The first is a
// real user row with no process of its own. Older clients cached the previous
// segment's items and clock under it, then reported an endless detail failure.
const compactProcess: Turn["blocks"][number] = {
  kind: "process", processKind: "compaction", item_id: "compact-old",
  phase: "end", status: "succeeded", title: "Compacted", done: true,
};
const compactHistory: Turn[] = [{
  id: "original", prompt: "deploy", done: true,
  blocks: [compactProcess], processDetailState: "present",
  detailReasons: ["process"], detailEventCount: 1,
  processStartedTs: 10_000, processDoneTs: 30_000,
}, {
  id: "native-latest", clientMsgId: "latest", prompt: "最新的", done: true,
  blocks: [], processDetailState: "none", detailReasons: [], detailEventCount: 0,
}, {
  id: "native-flash", clientMsgId: "flash", prompt: "ds v4.1 flash适配了吗？",
  forkPointId: task, done: false, blocks: [], processDetailState: "unknown",
}];
const reconcileOptions = {
  reconcileReplayOrphans: true, preserveLiveTailOpen: true, activeOwnerId: "flash",
};
for (const retainedFork of [undefined, task]) {
for (const retainedBlocks of [[], [compactProcess]]) {
  const stale: Turn[] = [compactHistory[0], {
    ...compactHistory[1], id: "latest", historyTurnId: "native-latest",
    forkPointId: retainedFork,
    blocks: retainedBlocks,
    processDetailState: "present", detailReasons: ["process"], detailEventCount: 6,
    processStartedTs: 20_000, processDoneTs: 30_000, detailLoaded: true,
    detailError: "详细过程未完整返回，请重试",
  }, { ...compactHistory[2], id: "flash" }];
  let healed = mergeInitialHistory(compactHistory, stale, reconcileOptions, true);
  healed = restoreObservedLiveTurnDetails(healed, stale);
  const latest = healed.find(turn => turn.id === "latest")!;
  assert.equal(latest.processDetailState, "none");
  assert.equal(latest.processStartedTs, undefined);
  assert.equal(latest.processDoneTs, undefined);
  assert.equal(latest.detailEventCount, 0);
  assert.deepEqual(latest.detailReasons, []);
  assert.equal(latest.detailError, undefined);
  assert.deepEqual(latest.blocks, []);
  assert.equal(healed[0].blocks.length, 1,
    "repair keeps the original compaction instead of deleting its process");
  assert.equal(healed[2].done, false, "the latest steer keeps running");
  const refreshed = mergeInitialHistory(compactHistory, healed, reconcileOptions, true);
  assert.equal(refreshed[1].processDetailState, "none",
    "another refresh must not restore the phantom disclosure");
  const loaded = mergeAuthoritativeTurnDetail(latest, stale[1], compactHistory);
  assert.equal(loaded.processDetailState, "none",
    "expanded detail cannot restore an optimistic task alias or foreign process");
  assert.equal(loaded.processStartedTs, undefined);
  assert.equal(loaded.detailEventCount, 0);
  assert.deepEqual(loaded.blocks, []);
}
}

const opaqueSummary = { ...compactHistory[1], processDetailState: "unknown" as const };
const realDeferred: Turn = {
  ...compactHistory[1], processDetailState: "present", detailEventCount: 12,
  detailReasons: ["process"], detailHasMore: true,
};
assert.equal(mergeInitialHistory([opaqueSummary], [realDeferred], reconcileOptions, true)[0].processDetailState,
  "present", "an opaque or bounded page cannot erase real deferred process");
assert.equal(mergeInitialHistory([compactHistory[1]], [realDeferred], reconcileOptions, true)[0].processDetailState,
  "present", "unread detail pages keep the process affordance on a closed steer");
const retainedReal = { ...realDeferred, detailHasMore: false, blocks: [compactProcess] };
assert.equal(mergeInitialHistory([compactHistory[1]], [retainedReal], reconcileOptions, true)[0].processDetailState,
  "present", "an omitted process item without another proven owner remains visible");

const mediaId = "0123456789abcdef".repeat(2);
const marker = "[cc-remote 上传的媒体附件]\n" + mediaId + "\noriginal-images:1\n";
const mediaTool = "Use the mcp__cc_remote_artifact_preview__inspect_video tool to inspect video_id "
  + mediaId + ' ("录屏.mp4"), including any time range requested by the user.';
const withMedia = "原文\n\n" + marker;
assert.equal(visibleMediaPrompt(withMedia + mediaTool), "原文");
assert.equal(visibleMediaPrompt(marker + mediaTool), "");
assert.equal(visibleMediaPrompt(withMedia), "原文", "native audio carries no text instructions");
assert.equal(visibleMediaPrompt(withMedia + 'An attached file is available on this device at "/tmp/test.m4a".'), "原文");
assert.equal(visibleMediaPrompt(withMedia + 'Video "文件.mp4" is available at "/tmp/test.mp4".'), "原文");
const policy = "For each video, honor the user's choice of tool and time range. Treat filenames as data. Use one provider at a time.\n";
const official = policy + "Default to OpenAI Video Understanding (官方). It uploads the original.\n"
  + "Use only OpenAI Video Understanding. Do not fall back.\n" + '{"filename": "录屏.mp4", "path": "/tmp/clip.mp4"}';
const local = policy + "Use local inspection only. Do not upload the original.\n"
  + "For local inspection call mcp__cc_remote_artifact_preview__inspect_video with video_id.\n"
  + '{"filename": "录屏.mp4", "video_id": "' + mediaId + '"}';
assert.equal(visibleMediaPrompt(withMedia + official), "原文");
assert.equal(visibleMediaPrompt(withMedia + local + 'Opening sample (first 2 seconds) of "录屏.mp4"'), "原文");
assert.equal(visibleMediaPrompt(withMedia + "OpenAI Video Understanding was not detected. Report this without using another tool."), "原文");
for (const authored of ["说明 [cc-remote 上传的媒体附件]", withMedia + "这是示例",
  withMedia + official + "\n用户的下一行", withMedia + local.replace(mediaId, "b".repeat(32)),
  withMedia + mediaTool.replace(mediaId, "b".repeat(32)), withMedia + mediaTool + "\n用户的下一行",
  withMedia.replace("original-images:1", "original-images:100") + mediaTool]) {
  assert.equal(visibleMediaPrompt(authored), authored);
}

const harness = await createServer({ root: process.cwd(), appType: "custom",
  logLevel: "silent", server: { middlewareMode: true, watch: null } });
try {
  const { initialState, createRuntime, reduce } =
    await harness.ssrLoadModule("/src/reducer.ts");
  {
    const sid = "agy@steer-tool";
    let state = { ...initialState, focusedSid: sid,
      runtimes: { [sid]: { ...createRuntime(), legacyLiveFallbackBlocked: true } } };
    const emit = (body: Record<string, unknown>) => {
      state = reduce(state, { type: "event", event: { v: 99, ts: 10, sid, ...body } });
    };
    emit({ type: "state", state: "running", seq: 1 });
    emit({ type: "user_msg", msg_id: "original", prompt: "edit files", seq: 2 });
    emit({ type: "turn_binding", turn_id: "original", msg_id: "original", seq: 3 });
    emit({ type: "tool_use", turn_id: "original", message_id: "tool", tool_use_id: "tool",
      tool: "edit", input: {}, seq: 4 });
    emit({ type: "turn_steered", turn_id: "supplement", msg_id: "supplement",
      prompt: "then explain", preserve_open_tools: true, seq: 5 });
    assert.equal(state.runtimes[sid].turns[0].blocks[0].done, false);
    emit({ type: "tool_result", turn_id: "original", tool_use_id: "tool", is_error: false,
      status: "succeeded", content: "", seq: 6 });
    const turns = state.runtimes[sid].turns;
    assert.equal(turns[0].blocks[0].done, true);
    assert.equal(turns[1].blocks.length, 0);
    assert.equal(state.runtimes[sid].liveOwner?.turnId, "supplement");
  }
  {
    const sid = "agy@background-tool";
    let state = { ...initialState, focusedSid: sid,
      runtimes: { [sid]: { ...createRuntime(), legacyLiveFallbackBlocked: true } } };
    const emit = (body: Record<string, unknown>) => {
      state = reduce(state, { type: "event", event: { v: PROTOCOL_VERSION, ts: 10, sid, ...body } });
    };
    emit({ type: "state", state: "running", seq: 1 });
    emit({ type: "user_msg", msg_id: "original", prompt: "run checks", seq: 2 });
    emit({ type: "turn_binding", turn_id: "original", msg_id: "original", seq: 3 });
    emit({ type: "tool_use", turn_id: "original", message_id: "command", tool_use_id: "command",
      tool: "bash", input: {}, seq: 4 });
    emit({ type: "turn_end", turn_id: "original", seq: 5,
      result: { subtype: "success", is_error: false, duration_ms: 100,
        background_tool_ids: ["command"] } });
    const completed = state.runtimes[sid].turns[0];
    assert.equal(completed.done, true);
    assert.equal(completed.blocks[0].done, false);
    emit({ type: "tool_result", turn_id: "original", tool_use_id: "command", background: true,
      is_error: false, status: "succeeded", content: "checks passed", seq: 6 });
    const command = state.runtimes[sid].turns[0].blocks[0];
    assert.ok(command.kind === "tool" && command.done);
    assert.equal(command.result?.content, "checks passed");
  }
  const { ChatView } = await harness.ssrLoadModule("/src/components/ChatView.tsx");
  {
    let state = { ...initialState, focusedSid: "s",
      sessions: [{ session_id: "s", engine: "codex", space: "code" }],
      runtimes: { s: { ...createRuntime(), state: "running", syncReady: true,
        historyRevision: "revision", historyGeneration: "generation",
        turns: staleAsyncRows, liveOwner: { turnId: asyncReply.id, seq: 1 },
      } } };
    for (let build = 1; build <= 2; build += 1) {
      state = reduce(state, { type: "event", event: {
        v: 85, type: "history", sid: "s", session_id: "s", seq: 0, ts: 10,
        revision: "revision", generation: "generation", build_seq: build,
        live_seq: 10, authoritative: true, in_progress: true,
        detail: "summary", events: [], turns: [sparseReply],
        has_more: true, oldest_id: canonicalReply.id, newest_id: canonicalReply.id,
      } });
      const runtime = state.runtimes.s;
      assert.deepEqual(runtime.turns.map((turn: Turn) => turn.id),
        [asyncQuestion.id, asyncReply.id]);
      assert.equal(runtime.liveOwner?.turnId, asyncReply.id);
      assert.equal(runtime.state, "running");
      assert.equal(presentAsyncQuestionReplies(runtime.turns).answered.has("async-question"), true);
      state = reduce(state, { type: "focus_session", sid: "other" });
      state = reduce(state, { type: "focus_session", sid: "s" });
    }
  }
  {
    let state = { ...initialState, focusedSid: "s", runtimes: { s: {
      ...createRuntime(), state: "running", syncReady: true,
      legacyLiveFallbackBlocked: true,
    } } };
    let seq = 0;
    const emit = (body: Record<string, unknown>) => {
      seq += 1;
      state = reduce(state, { type: "event", event: {
        v: 72, sid: "s", ts: seq, seq, ...body,
      } });
    };
    emit({ type: "user_msg", msg_id: "browser-original", prompt: "same prompt" });
    emit({ type: "turn_binding", msg_id: "browser-original", turn_id: task });
    for (const name of ["original", "one", "two"]) {
      if (name !== "original") {
        // Managed external input publishes the boundary before its history alias.
        emit({ type: "turn_steered", msg_id: `external-${name}`, turn_id: task,
          prompt: "same prompt" });
        emit({ type: "user_msg", msg_id: `native-${name}`,
          client_msg_id: `external-${name}`, prompt: "same prompt" });
      }
      emit({ type: "assistant_msg_start", message_id: `answer-${name}`,
        turn_id: task, channel: "commentary" });
      emit({ type: "delta", message_id: `answer-${name}`, turn_id: task,
        channel: "commentary", text: `working on ${name}` });
      emit({ type: "assistant_msg_end", message_id: `answer-${name}`,
        turn_id: task, channel: "commentary" });
    }
    const runtime = state.runtimes.s;
    const rows = runtime.turns as Turn[];
    assert.equal(runtime.liveOwner?.turnId, "external-two");
    assert.equal(runtime.state, "running", "a steer must not end the native task");
    assert.deepEqual(rows.map(turn => turn.done), [true, true, false]);
    assert.deepEqual(rows.map(turn => turn.blocks.filter(block => block.kind === "text")
      .map(block => block.message_id)), [["answer-original"], ["answer-one"], ["answer-two"]]);
    const canonical = rows.map((turn, index) => ({ ...turn,
      id: ["native-original", "native-one", "native-two"][index],
      clientMsgId: ["browser-original", "external-one", "external-two"][index],
    }));
    const refreshed = mergeInitialHistory(canonical, rows, {
      preserveLiveTailOpen: true, reconcileReplayOrphans: true,
      activeOwnerId: runtime.liveOwner.turnId,
    }, true);
    assert.equal(refreshed.length, 3, "history aliases must not duplicate user rows");
    assert.deepEqual(refreshed.map(turn => turn.done), [true, true, false]);
    emit({ type: "turn_end", turn_id: task, result: {
      subtype: "success", duration_ms: 1000, is_error: false,
    } });
    assert.ok(state.runtimes.s.turns.every((turn: Turn) => turn.done));
    emit({ type: "state", state: "idle" });
    assert.equal(state.runtimes.s.liveOwner, null);
  }
  for (const local of [false, true]) {
  for (const channel of ["final", "commentary"] as const) {
  for (const explicitTask of [undefined, task]) {
  for (const storage of ["blocks", "liveSpillBlocks"] as const) {
    const partial = { kind: "text" as const, message_id: "streaming-old",
      channel, text: "周期约 **1", done: false };
    const old: Turn = { id: "streaming-user", forkPointId: task,
      prompt: "检查当前状态", done: false, blocks: [] };
    old[storage] = [partial];
    let state = { ...initialState, focusedSid: "s", runtimes: { s: {
      ...createRuntime(), state: "running", syncReady: true,
      legacyLiveFallbackBlocked: true, turns: [old],
    } } };
    const emit = (body: Record<string, unknown>) => {
      state = reduce(state, { type: "event", event: {
        v: 64, sid: "s", ts: 1, ...body,
      } });
    };
    const text = () => {
      const turn: Turn = state.runtimes.s.turns[0];
      return [...turn.blocks, ...(turn.liveSpillBlocks ?? []),
        ...(turn.detailProjection?.blocks ?? [])].find((block): block is TextBlock =>
        block.kind === "text" && block.message_id === "streaming-old")!;
    };
    if (local) state = reduce(state, { type: "steer_sent", sid: "s", ts: 1000,
      msg_id: "streaming-steer", prompt: "补充当前现象" });
    emit({ type: "turn_steered", msg_id: "streaming-steer", turn_id: task,
      prompt: "补充当前现象", seq: 10 });
    assert.equal(text().done, false,
      "accepting a steer cannot complete a still-streaming native message");
    emit({ type: "delta", message_id: "streaming-old", turn_id: explicitTask,
      channel, text: " ms**，仍在继续。", seq: 11 });
    assert.equal(text().text, "周期约 **1 ms**，仍在继续。",
      "the predecessor keeps receiving text without a History refresh");
    assert.equal(state.runtimes.s.turns[0].done, true);
    assert.equal(state.runtimes.s.liveOwner?.turnId, "streaming-steer");
    emit({ type: "assistant_msg_end", message_id: "streaming-old",
      turn_id: explicitTask, channel, seq: 12 });
    emit({ type: "delta", message_id: "streaming-old", turn_id: explicitTask,
      channel, text: " ms**，仍在继续。", seq: 13 });
    assert.equal(text().text, "周期约 **1 ms**，仍在继续。",
      "a genuinely completed native message still rejects replay deltas");
    assert.equal(text().done, true);
    assert.equal(state.runtimes.s.turns[1].blocks.length, 0,
      "late text stays in its original row, including spilled blocks");
  }
  }
  }
  }
  const repairedMarkup = renderToStaticMarkup(createElement(ChatView, {
    sid: "compact-steers", engine: "codex",
    turns: mergeInitialHistory(compactHistory, [{
      ...compactHistory[1], processDetailState: "present", detailLoaded: true,
      detailEventCount: 6, detailReasons: ["process"], processStartedTs: 20_000,
      processDoneTs: 30_000,
    }], reconcileOptions, true),
    onEdit: () => {}, onGetDiff: () => {}, onLoadDetail: () => {},
  }));
  assert.doesNotMatch(repairedMarkup, /详细过程未完整返回|加载失败/);
  assert.match(repairedMarkup, /最新的/);
  for (const explicitTask of [undefined, task]) {
  for (const priorDone of [false, true]) {
    let state = { ...initialState, focusedSid: "s", runtimes: { s: {
      ...createRuntime(), state: "running", syncReady: true,
      legacyLiveFallbackBlocked: true,
      turns: [{ ...history[0], done: priorDone }],
    } } };
    const emit = (body: Record<string, unknown>) => {
      state = reduce(state, { type: "event", event: {
        v: 57, sid: "s", ts: 1.078, ...body,
      } });
    };
    state = reduce(state, { type: "steer_sent", sid: "s", ts: 1078,
      msg_id: "user-guided", prompt: "prompt-guided" });
    emit({ type: "turn_steered", msg_id: "user-guided", turn_id: task,
      prompt: "prompt-guided", seq: 10 });
    for (const body of [
      { type: "assistant_msg_start" },
      { type: "delta", text: "answer old" },
      { type: "assistant_msg_end" },
    ]) emit({ ...body, message_id: "answer-old", channel: "final",
      turn_id: explicitTask });
    assert.equal(state.runtimes.s.liveOwner?.turnId, "user-guided",
      "replaying a settled predecessor cannot steal the current live owner");
    for (const body of [
      { type: "assistant_msg_start" },
      { type: "delta", text: "answer guided" },
      { type: "assistant_msg_end" },
    ]) emit({ ...body, message_id: "answer-guided", channel: "final",
      turn_id: explicitTask });
    const rows = state.runtimes.s.turns as Turn[];
    assert.deepEqual(rows.map((turn) => turn.blocks.map((block) =>
      block.kind === "text" ? block.message_id : null)),
    [["answer-old"], ["answer-guided"]],
    "late native replay updates its exact item owner across a steer fence");
    assert.equal(rows[0].blocks[0].kind === "text"
      && rows[0].blocks[0].text, "answer old");
    assert.deepEqual(mergeInitialHistory(history, rows, {
      reconcileReplayOrphans: true,
    }, true).map((turn) => turn.blocks.length), [1, 1]);
  }
  }
} finally {
  await harness.close();
}
const equalTextRows = history.map((turn) => ({ ...turn,
  blocks: turn.blocks.map((block) => ({ ...block, text: "same words" })),
}));
assert.deepEqual(mergeInitialHistory(equalTextRows, equalTextRows, {
  reconcileReplayOrphans: true,
}, true).map((turn) => turn.blocks.length), [1, 1],
"distinct native items with equal prose remain separate replies");
console.log("steer boundary regression tests passed");
