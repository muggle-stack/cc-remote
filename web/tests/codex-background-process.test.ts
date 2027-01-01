import assert from "node:assert/strict";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";
import { presentAsyncQuestionReplies } from "../src/async-question-presentation.ts";
import { sessionQuestions } from "../src/claude-question-history.ts";
import type { Block, ProcessBlock, TextBlock, ToolBlock, Turn } from "../src/domain/conversation.ts";
import { PROTOCOL_VERSION, type ServerEvent } from "../src/protocol.ts";
import { installAuthoritativeTurnDetailPage, mergeDetailWithLiveTail, mergeInitialHistory } from "../src/history-merge.ts";
import { sanitizeHistoryPageForCache } from "../src/history-page-cache.ts";
import { projectAgentEvents } from "../src/agent-detail.ts";
import { taskAlertKey } from "../src/background-task-alerts.ts";

{
  const tool: ToolBlock = { kind: "tool", message_id: "m", tool_use_id: "native", category: "tool",
    tool: "request_user_input", input: { questions: [
      { id: "first", question: "名称？" }, { id: "second", question: "名称？", options: ["导出"] },
    ] }, result: { content: JSON.stringify({ answers: { second: { answers: ["导出"] } } }), is_error: false },
    done: true };
  const asyncBlock: TextBlock = { kind: "text", message_id: "async", delivery: "async", channel: "final",
    questions: [{ title: "格式？", options: ["Markdown", "PDF"] }], text: "格式？", done: true };
  const mcp: ToolBlock = { ...tool, tool: "ask_user", tool_use_id: "ask", server: "cc_remote_ask",
    category: "mcp", input: { question: "打包？" }, result: { content: "一起打包", is_error: false } };
  const first: Turn = { id: "one", done: true, prompt: "文档", blocks: [
    tool, asyncBlock, mcp, { ...mcp, server: "elsewhere", tool_use_id: "foreign" },
    { ...tool, tool_use_id: "private", input: { questions: [{ id: "a", question: "密码", isSecret: true }] } },
    { ...tool, tool_use_id: "child", parent_id: "agent" }, { ...mcp, tool_use_id: "masked", input: { secret: true } },
  ], claudeQuestions: [{ toolUseId: "ask", kind: "single", questions: ["打包？"], reply: "一起打包" }] };
  const reply = { id: "two", prompt: "补充回答：\n\n问题：格式？\n回答：PDF", blocks: [], done: true };
  const turns = [first, { ...first, id: "alias", blocks: [asyncBlock], claudeQuestions: null }, reply];
  const links = sessionQuestions(turns, presentAsyncQuestionReplies(turns));
  assert.equal(links.length, 4);
  const onlySpill = { ...first, blocks: [], claudeQuestions: null, liveSpillBlocks: [mcp] };
  assert.equal(sessionQuestions([onlySpill])[0].answers[0], "一起打包");
  const wrongId = { ...tool, result: { content: JSON.stringify({ answers: { "名称？": ["错误归属"] } }), is_error: false } };
  assert.deepEqual(sessionQuestions([{ ...onlySpill, liveSpillBlocks: [wrongId] }]).map(q => q.answers), [[], []]);
  const spoof = { ...mcp, server: "elsewhere", tool: "mcp__cc-remote-ask__ask_user" };
  assert.equal(sessionQuestions([{ ...onlySpill, liveSpillBlocks: [spoof] }]).length, 0);
  assert.equal(links.every(link => link.turnId === "one"), true);
  assert.deepEqual(links.find(link => link.key === "native/0")!.answers, []);
  assert.deepEqual(links.find(link => link.key === "native/1")!.answers, ["导出"]);
  assert.deepEqual(links.find(link => link.toolId === "ask")!.answers, ["一起打包"]);
  assert.deepEqual(links.find(link => link.toolId === "async/async")!.answers, ["PDF"]);
  assert.equal(presentAsyncQuestionReplies(turns, "two").recordedAnswers.size, 0);
  assert.equal(presentAsyncQuestionReplies([first, { ...reply, detailReasons: ["prompt_truncated"] }])
    .recordedAnswers.size, 0);

  const desktopRow = { questionItemId: JSON.stringify(["request_user_input_async", "async", 0]),
    question: "格式？", answer: '包含 "引号"\n和换行' };
  const tag = (rows: unknown[]) =>
    `<send_user_message_question_reply>\n${JSON.stringify(rows)}\n</send_user_message_question_reply>\n`;
  const desktop = { ...reply, prompt: tag([desktopRow]) };
  const other = { ...first, id: "other", blocks: [{ ...asyncBlock, message_id: "other-id" }] };
  const presentation = presentAsyncQuestionReplies([first, other, desktop]);
  assert.deepEqual([...presentation.answered], ["async"]);
  assert.equal(presentation.recordedAnswers.get("async")?.get(0), desktopRow.answer);
  assert.deepEqual(presentAsyncQuestionReplies([desktop]).replies.get("two"),
    [{ question: desktopRow.question, answer: desktopRow.answer }]);
  assert.equal(presentAsyncQuestionReplies([other, desktop]).recordedAnswers.size, 0);
  assert.equal(presentAsyncQuestionReplies([first, desktop], "two").recordedAnswers.size, 0);
  for (const invalid of [
    { ...desktop, detailReasons: ["prompt_truncated" as const] }, { ...desktop, prompt: desktop.prompt + "继续" },
    { ...desktop, prompt: tag([desktopRow, desktopRow]) },
    { ...desktop, prompt: tag([{ ...desktopRow, questionItemId: "[]" }]) },
    { ...desktop, prompt: tag([{ ...desktopRow, questionItemId: "{" }]) },
  ]) {
    assert.equal(presentAsyncQuestionReplies([first, invalid]).replies.size, 0);
  }
  assert.equal(presentAsyncQuestionReplies([first, { ...desktop, interrupted: true }]).answered.size, 0);
  assert.equal(presentAsyncQuestionReplies([first,
    { ...desktop, prompt: tag([{ ...desktopRow, question: "同名其他问题" }]) }]).answered.size, 0);
}

const childText = projectAgentEvents([
  { v: PROTOCOL_VERSION, ts: 1, type: "assistant_msg_start", message_id: "child", channel: "final" },
  { v: PROTOCOL_VERSION, ts: 2, type: "delta", message_id: "child", text: "partial" },
  { v: PROTOCOL_VERSION, ts: 3, type: "delta", message_id: "child", text: "complete", replace: true },
  { v: PROTOCOL_VERSION, ts: 4, type: "delta", message_id: "child", text: " answer" },
  { v: PROTOCOL_VERSION, ts: 5, type: "assistant_msg_end", message_id: "child" },
]);
assert.equal(childText.length, 1);
assert.equal(childText[0].kind === "text" && childText[0].text, "complete answer",
  "agent snapshots replace their previous prefix before later deltas append");

const harness = await createServer({ root: process.cwd(), appType: "custom",
  logLevel: "silent", server: { middlewareMode: true, watch: null } });
try {
  const { assistantContinuations } = await harness.ssrLoadModule("/src/assistant-continuations.ts") as
    typeof import("../src/assistant-continuations.ts");
  const codexTaskContinuations = (blocks: Block[], answers: TextBlock[]) =>
    assistantContinuations(blocks, answers, "codex");

  const answer = (id: string, text: string): TextBlock => ({
    kind: "text", message_id: id, text, channel: "final", done: true,
  });
  const receipt = (id: string): ProcessBlock => ({
    kind: "process", item_id: id, processKind: "task", phase: "end",
    status: "succeeded", title: "Background verification", summary: "任务已完成",
    server: "cc_remote_tasks", tool: "task_result", done: true, startedTs: 20_000,
  });
  const before = answer("before", "Before callback.");
  const after = answer("after", "After callback.");
  const later = answer("later", "Second callback.");
  const thinking: ProcessBlock = {
    kind: "process", item_id: "thinking", processKind: "reasoning",
    phase: "end", status: "succeeded", title: "思考", summary: "Check result", done: true,
  };
  const blocks: Block[] = [before, receipt("callback-1"), thinking, after,
    receipt("callback-2"), later];
  const answers = [before, after, later];
  const split = codexTaskContinuations(blocks, answers);
  assert.deepEqual(split.answers, [before]);
  assert.deepEqual(split.original, [before]);
  assert.deepEqual(split.continuations.map(segment => segment.answers), [[after], [later]]);
  assert.equal(split.continuations[0]?.startedTs, 20_000);
  assert.equal(codexTaskContinuations([receipt("a"), receipt("b"), after], [after])
    .continuations.length, 1, "coalesced receipts share one continuation boundary");
  assert.equal(codexTaskContinuations([answer("normal", "I received a background message.")], [])
    .continuations.length, 0, "assistant prose cannot fabricate a native task receipt");
  assert.equal(codexTaskContinuations([{ ...receipt("foreign"), server: "other" }], [])
    .continuations.length, 0);

  const merged = mergeDetailWithLiveTail(
    [before, { ...receipt("callback-1"), detail: "Actual result" }, thinking, after],
    [before, receipt("callback-1"), after], true,
  );
  assert.equal(codexTaskContinuations(merged, [before, after]).continuations.length, 1,
    "expanding history detail cannot duplicate the compact receipt boundary");

  const { ChatView } = await harness.ssrLoadModule("/src/components/ChatView.tsx");
  const { default: BackgroundTaskControl } = await harness.ssrLoadModule(
    "/src/components/BackgroundTaskControl.tsx");
  const { initialState, createRuntime, reduce } = await harness.ssrLoadModule("/src/reducer.ts");
  const receiptState = { ...initialState, focusedSid: "receipt-only", runtimes: {
    "receipt-only": { ...createRuntime(), turns: [{ id: "parent", prompt: "Review",
      blocks: [before], done: false, processDetailState: "none", detailEventCount: 0 }] },
  } };
  const received = reduce(receiptState, { type: "event", event: {
    v: PROTOCOL_VERSION, ts: 1, type: "process", sid: "receipt-only", turn_id: "parent",
    item_id: "return-native-child", kind: "agent", phase: "end", status: "succeeded",
    title: "Review", server: "cc_remote", tool: "agent_return", background: true,
    input: { agent_run_id: "native-child" },
  } });
  assert.equal(received.runtimes["receipt-only"].turns[0].processDetailState, "none",
    "a live return receipt must not create an empty process disclosure");
  assert.equal(received.runtimes["receipt-only"].turns[0].detailEventCount, 0);
  const renderChat = (items: Block[], prompt = "Run check") => renderToStaticMarkup(createElement(ChatView, {
    sid: "codex-session", engine: "codex", turns: [{ id: "turn", prompt,
      done: true, blocks: items, processDetailState: "present", detailEventCount: 3 }],
  }));
  const markup = renderChat(blocks);
  assert.match(markup, /Before callback\.[\s\S]*Codex 收到后台消息，继续处理[\s\S]*After callback\./);
  assert.equal(markup.split("Codex 收到后台消息，继续处理").length - 1, 2);
  assert.doesNotMatch(markup, /Claude 继续处理/);
  assert.equal(markup.split("After callback.").length - 1, 1);
  const batch = Array.from({ length: 32 }, (_, index): Block[] => [
    { ...receipt("job-" + index), turn_id: "one", status: index < 5 ? "failed" : "succeeded" },
    { ...thinking, item_id: "step-" + index, processKind: index % 2 ? "command" : "reasoning" },
  ]).flat();
  const groupedBatch = codexTaskContinuations([...batch, after], [after]).continuations;
  assert.equal(groupedBatch.length, 1);
  assert.deepEqual(groupedBatch[0].blocks, [...batch, after], "retain each result and intervening step");
  assert.equal(renderChat([before, ...batch, after]).split("Codex 收到后台消息，继续处理").length - 1, 1);
  assert.equal(codexTaskContinuations([...batch, { ...receipt("separate"), turn_id: "two" }], [])
    .continuations.length, 2, "do not combine different native turns");

  const working = { id: "user-id", prompt: "Run check", blocks: batch, done: false };
  for (const turn of [working, { ...working, forkPointId: "one", done: true },
    { ...working, prompt: "", detailReasons: ["image_deferred" as const], liveTaskId: "one" }]) {
    for (const timeline of [batch, [batch[0]], [receipt("legacy")]]) {
      const items = [...timeline, after];
      const flow = assistantContinuations(items, [after], "codex", turn);
      assert.deepEqual(flow.original, items, "a busy turn retains all result details, including failures");
      assert.deepEqual(flow.answers, [after], "the final answer remains available to pins");
      assert.equal(flow.continuations.length, 0, "a receipt cannot split a user turn before its answer");
    }
  }
  const separately = { ...receipt("separate"), turn_id: "two" };
  const mid = { ...receipt("mid"), input: { task_origin: "in_turn" }, turn_id: "one" };
  const goal = { id: "one", prompt: "", done: true, forkPointId: "one", blocks: [mid, after] };
  const goalCache = sanitizeHistoryPageForCache({ pageKey: "latest", turns: [goal],
    isLatest: true, hasOlder: false, olderCursor: null }).turns[0]!;
  const comment: TextBlock = { ...before, channel: "commentary" };
  const detail = mergeDetailWithLiveTail([comment, thinking, receipt("mid"), after], goalCache.blocks, true);
  for (const items of [goal.blocks, goalCache.blocks, detail]) {
    const flow = assistantContinuations(items, [after], "codex", goal);
    assert.deepEqual(flow.answers, [after], "Goal answer stays available to pins");
    assert.deepEqual(flow.original, items);
    assert.equal(flow.continuations.length, 0);
    const html = renderChat(items, "");
    assert.equal(html.split("turn-process-head").length - 1, 1);
    assert.doesNotMatch(html, /Codex 收到后台消息|Before callback/);
  }
  assert.match(renderChat([{ ...mid, input: { task_origin: "callback" } }, after], ""), /Codex 收到后台消息/);
  assert.equal(assistantContinuations([before, mid, after], [before, after], "codex", goal).continuations.length, 1);
  assert.equal(assistantContinuations([{ ...mid, turn_id: "two" }], [], "codex", goal).continuations.length, 1);
  for (const resumed of [
    { ...goal, forkPointId: "continuation" },
    { ...goal, id: "browser-id", historyTurnId: "one", forkPointId: "continuation" },
  ]) {
    const flow = assistantContinuations([comment, mid, after], [after], "codex", resumed);
    assert.equal(flow.continuations.length, 0, "the terminal fork must not disown the original task");
    assert.deepEqual(flow.answers, [after]);
    for (const foreign of [{ ...mid, turn_id: "unrelated" }, { ...mid, input: { task_origin: "callback" } }]) {
      assert.equal(assistantContinuations([foreign, after], [after], "codex", resumed).continuations.length, 1);
    }
  }
  const different = assistantContinuations([...batch, separately], [], "codex", working);
  assert.deepEqual(different.continuations.map(segment => segment.blocks), [[separately]]);
  assert.equal(assistantContinuations([separately], [], "codex",
    { ...working, liveTaskId: "one" }).continuations.length, 1);
  assert.equal(assistantContinuations([batch[0]], [], "codex",
    { ...working, prompt: "", forkPointId: "one" }).continuations.length, 1);
  assert.doesNotMatch(renderChat([thinking, ...batch, after]), /background-followup/);
  assert.equal(renderChat([thinking, ...batch, after]).split("turn-process-head").length - 1, 1);

  const inTurn = [1, 2, 3].map(n => ({ ...receipt("in-turn-" + n), turn_id: "one",
    input: { task_origin: "in_turn" } }));
  const complete = { id: "one", prompt: "Review", done: true, blocks: [...inTurn, after] };
  const smaller = { ...complete, blocks: complete.blocks.slice(1) };
  const refreshed = mergeInitialHistory([smaller], [complete])[0]!;
  assert.deepEqual(refreshed.blocks.map(b => b.kind === "process" ? b.item_id : b.kind),
    ["in-turn-1", "in-turn-2", "in-turn-3", "text"]);
  assert.doesNotMatch(renderChat(refreshed.blocks), /Codex 收到后台消息/);
  const restored = renderChat([before, receipt("callback-1"), after]);
  assert.match(restored, /Before callback\.[\s\S]*Codex 收到后台消息，继续处理[\s\S]*After callback\./,
    "compact history shows the source label before process details load");

  for (const engine of ["claude", "codex"] as const) {
    const agent: ProcessBlock = { ...receipt("return-native-child"), processKind: "agent",
      server: "cc_remote", tool: "agent_return", title: "界面审查", summary: undefined,
      input: { agent_run_id: "native-child" } };
    const render = (items: Block[]) => renderToStaticMarkup(createElement(ChatView, {
      sid: "parent", engine, onOpenAgent: () => {}, turns: [{ id: "turn", prompt: "Review",
        done: true, blocks: items, processDetailState: "present", detailEventCount: 3 }],
    }));
    assert.doesNotMatch(render([before, agent]), /agent-return-link|继续处理/,
      "a child return alone cannot create a parent continuation row");
    assert.doesNotMatch(render([before, agent, after]), /agent-return-link|继续处理/,
      "a return during foreground work cannot segment or collapse that work");
    const resumedAnswer = { ...after, background: true };
    const nativeBoundary: Block[] = engine === "codex" ? [receipt("native-callback")] : [];
    const baseline = assistantContinuations([before, ...nativeBoundary, resumedAnswer], [before, resumedAnswer], engine);
    const enhanced = assistantContinuations([before, agent, ...nativeBoundary, resumedAnswer], [before, resumedAnswer], engine);
    assert.deepEqual(enhanced, { ...baseline,
      continuations: baseline.continuations.map(segment => ({ ...segment, returns: [agent] })) },
      "only the link metadata changes; native segment IDs, clocks, blocks and answers remain identical");
    assert.match(render([before, agent, ...nativeBoundary, resumedAnswer]),
      /代理返回 · 界面审查[\s\S]*继续处理[\s\S]*After callback/);
    const task = { ...agent, processKind: "task" as const, tool: "task_return", input: undefined };
    assert.deepEqual(assistantContinuations([before, task, ...nativeBoundary, resumedAnswer], [before, resumedAnswer], engine), baseline);
    assert.doesNotMatch(render([before, task, ...nativeBoundary, resumedAnswer]), /任务返回|agent-return-link/);
    const second = { ...agent, item_id: "return-second", input: { agent_run_id: "other-child" } };
    const grouped = assistantContinuations([before, agent, second, ...nativeBoundary, resumedAnswer], [before, resumedAnswer], engine);
    assert.equal(grouped.continuations.length, 1);
    assert.deepEqual(grouped.continuations[0]?.returns, [agent, second]);
    if (engine === "codex") {
      const together = codexTaskContinuations([agent, receipt("early"), thinking, second,
        receipt("late"), resumedAnswer], [resumedAnswer]);
      assert.equal(together.continuations.length, 1);
      assert.deepEqual(together.continuations[0].returns, [agent, second]);
    }
    const consumed = assistantContinuations([before, agent, after, ...nativeBoundary, resumedAnswer], [before, after], engine);
    assert.equal(consumed.continuations[0]?.returns.length, 0,
      "an in-flight result cannot be attributed to a later unrelated continuation");
  }

  // Refresh restores lightweight narrative first; detail can be a later source
  // window which no longer contains the child return that caused this reply.
  const returned: ProcessBlock = { ...receipt("return-restored-child"),
    processKind: "agent", server: "cc_remote", tool: "agent_return", title: "检查结构",
    input: { agent_run_id: "restored-child", private: "do not cache" },
    output: "private child output", detail: "private child detail" };
  const resumed = { ...after, background: true, startedTs: 21_000 };
  const summary = { id: "restore-parent", prompt: "Inspect", done: true,
    blocks: [before, returned, resumed] };
  const cached = sanitizeHistoryPageForCache({ pageKey: "latest", turns: [summary],
    isLatest: true, hasOlder: false, olderCursor: null }).turns[0]!;
  assert.equal(assistantContinuations(cached.blocks, [before, resumed]).continuations[0]?.returns.length, 1,
    "page-cache hydration must retain the native child link");
  assert.doesNotMatch(JSON.stringify(cached), /private child|do not cache/,
    "return links keep identity and display metadata without child output");
  for (const pageBlocks of [[resumed], [{ ...thinking, background: true, startedTs: 20_500 }, resumed],
    [before, returned, { ...thinking, background: true, startedTs: 20_500 }, resumed]]) {
    const projection = { segments: [], blocks: pageBlocks, capped: false,
      hasMore: true, oldestCursor: "older", hasNewer: false, newerCursor: null };
    const installed = installAuthoritativeTurnDetailPage(cached,
      { ...summary, blocks: pageBlocks }, projection, projection);
    const timeline = mergeDetailWithLiveTail(projection.blocks, installed.blocks, true);
    const restored = assistantContinuations(timeline, [before, resumed]);
    assert.equal(restored.continuations[0]?.returns[0]?.input?.agent_run_id, "restored-child",
      "a detail page after the receipt must keep its link beside the continuation");
    assert.equal(restored.continuations.length, 1);
    assert.deepEqual(mergeDetailWithLiveTail(projection.blocks, installed.blocks, true), timeline,
      "repeat rendering cannot mutate or duplicate return metadata");
    assert.equal(timeline.filter(block => block.kind === "process"
      && block.item_id === returned.item_id).length, 1);
  }

  const alreadyWorking = { ...thinking, background: true, startedTs: 19_000 };
  const alreadyWorkingTimeline = mergeDetailWithLiveTail([alreadyWorking, resumed], cached.blocks, true);
  assert.equal(assistantContinuations(alreadyWorkingTimeline, [before, resumed])
    .continuations[0]?.returns.length, 0,
    "a receipt cannot move ahead of native parent work which started before it");
  const liveSummary = { ...cached, done: false };
  const liveProjection = { segments: [], blocks: [returned, resumed], capped: false,
    hasMore: true, oldestCursor: "older", hasNewer: false, newerCursor: null };
  const liveInstalled = installAuthoritativeTurnDetailPage(liveSummary,
    { ...liveSummary, blocks: liveProjection.blocks }, liveProjection, liveProjection);
  assert.equal(liveInstalled.blocks.filter(block => block.kind === "process"
    && block.item_id === returned.item_id).length, 1,
    "an open parent must not retain the same receipt in both live and narrative blocks");

  // A and B finish before the parent has answered A. Legacy live state placed
  // both links before A; native consumption history places B before its reply.
  const returnA = { ...returned, item_id: "return-A", title: "Review A",
    input: { agent_run_id: "child-A" }, startedTs: 30_000 };
  const returnB = { ...returned, item_id: "return-B", title: "Review B",
    input: { agent_run_id: "child-B" }, startedTs: 40_000 };
  const replyA = { ...after, background: true, startedTs: 35_000 };
  const replyB = { ...later, background: true, startedTs: 45_000 };
  const canonical = { id: "overlapping-returns", prompt: "Review", done: true,
    blocks: [before, returnA, replyA, returnB, replyB] };
  const legacy = { ...canonical, blocks: [before,
    { ...returnA, title: "Running last command" }, returnB, replyA, replyB]
    .map((block, index) => ({ ...block, liveOrder: index })) };
  const corrected = mergeInitialHistory([canonical], [legacy])[0]!;
  const cachedCorrection = sanitizeHistoryPageForCache({ pageKey: "latest", turns: [corrected],
    isLatest: true, hasOlder: false, olderCursor: null }).turns[0]!;
  for (const restored of [corrected, cachedCorrection,
    mergeInitialHistory([canonical], [cachedCorrection])[0]!]) {
    // A stale detail/spill page must not override the corrected source anchor,
    // even when its complete liveOrder still puts both links before reply A.
    for (const detail of [[], legacy.blocks]) {
      const timeline = mergeDetailWithLiveTail(detail, restored.blocks, true);
      const segments = assistantContinuations(timeline, [before, replyA, replyB]).continuations;
      assert.deepEqual(segments.map(segment => segment.returns.map(item => item.title)),
        [["Review A"], ["Review B"]]);
      assert.deepEqual(segments.map(segment => segment.answers.map(item => item.message_id)),
        [[replyA.message_id], [replyB.message_id]], "correction does not re-segment parent replies");
    }
  }
  assert.equal(legacy.blocks[1]?.kind === "process" && legacy.blocks[1].title,
    "Running last command", "history correction must not mutate the retained live input");
  const pendingAnchor = corrected.blocks.find(block => block.kind === "process"
    && block.item_id === "return-B")!;
  assert.equal(assistantContinuations([before, pendingAnchor, replyA], [before, replyA])
    .continuations[0]?.returns.length, 0,
    "a missing source anchor cannot fall back to a different visible reply");

  const sid = "codex-session", otherSid = "another-account-session";
  let state = { ...initialState, focusedSid: sid, runtimes: {
    [sid]: { ...createRuntime(), state: "idle", controlGeneration: "generation" },
    [otherSid]: { ...createRuntime(), state: "idle", controlGeneration: "generation" },
  } };
  const send = (body: Record<string, unknown>) => {
    state = reduce(state, { type: "event", event: {
      v: PROTOCOL_VERSION, ts: 20, sid, ...body,
    } as ServerEvent });
  };
  const items = [{ item_id: "async-task:one", kind: "task", status: "running",
    title: "Background verification", summary: "后台执行中", started_at: 10, updated_at: 11 }];
  send({ type: "background_process_sync", generation: "generation", items });
  assert.equal(state.runtimes[sid].state, "idle", "background execution is not a busy main turn");
  assert.equal(state.runtimes[sid].backgroundProcesses.length, 1);
  assert.equal(state.runtimes[otherSid].backgroundProcesses.length, 0);
  const dock = renderToStaticMarkup(createElement(BackgroundTaskControl, {
    processes: state.runtimes[sid].backgroundProcesses,
  }));
  assert.match(dock, /后台任务 · 1/);
  assert.match(dock, /aria-haspopup="dialog"/);
  send({ type: "background_process_sync", generation: "old-generation", items: [] });
  assert.equal(state.runtimes[sid].backgroundProcesses.length, 1,
    "an old wrapper snapshot cannot clear the current task");
  send({ type: "user_msg", msg_id: "human-turn", prompt: "another question" });
  send({ type: "turn_end", turn_id: "human-turn", result: { status: "completed" } });
  assert.equal(state.runtimes[sid].backgroundProcesses.length, 1,
    "finishing a main response does not finish the detached task");
  send({ type: "process", item_id: "live-receipt", kind: "task", phase: "end",
    status: "succeeded", title: "Background verification", turn_id: "callback-turn",
    server: "cc_remote_tasks", tool: "task_result" });
  const projected = state.runtimes[sid].turns.flatMap((turn: { blocks: Block[] }) => turn.blocks)
    .find((block: Block) => block.kind === "process" && block.item_id === "live-receipt");
  assert.equal(projected?.startedTs, 20_000);
  send({ type: "background_process_sync", generation: "generation", items: [] });
  assert.equal(state.runtimes[sid].backgroundProcesses.length, 0);

  state = { ...initialState, focusedSid: sid, runtimes: { [sid]: createRuntime() } };
  send({ type: "background_process_sync", generation: "generation", items });
  assert.equal(state.runtimes[sid].backgroundProcesses.length, 1,
    "a fresh page restores ongoing work without replaying task-start tools");
  send({ type: "background_process_sync", generation: "generation", items: [{
    ...items[0], status: "failed", summary: "Codex 未能处理通知，任务结果已保留",
  }] });
  assert.equal(state.runtimes[sid].backgroundProcesses[0].status, "failed");
  assert.equal(state.runtimes[sid].state, "idle");
  const failedDock = renderToStaticMarkup(createElement(BackgroundTaskControl, {
    processes: state.runtimes[sid].backgroundProcesses,
  }));
  assert.match(failedDock, /1 项需要查看/);
  assert.match(failedDock, /background-task-indicator attention/);
  assert.doesNotMatch(failedDock, /进行中/);
  assert.match(failedDock, /需查看 · 1/);
  const alert: ProcessBlock = state.runtimes[sid].backgroundProcesses[0];
  const reviewedKey = taskAlertKey(sid, alert);
  assert.ok(reviewedKey);
  assert.doesNotMatch(reviewedKey, /Background verification|任务结果|通知/);
  assert.notEqual(taskAlertKey(otherSid, alert), reviewedKey);
  assert.equal(taskAlertKey(sid, { ...alert, updatedTs: 99999 }), reviewedKey);
  assert.equal(taskAlertKey(sid, { ...alert, task_notification: "pending" }), null);
  assert.equal(taskAlertKey(sid, { ...alert, status: "running" }), null);
  assert.equal(taskAlertKey(sid, { ...alert, status: "unknown" }), null);
  assert.equal(taskAlertKey(sid, { ...alert, processKind: "agent" }), null);
  assert.equal(taskAlertKey(sid, { ...alert, item_id: "dsh-job-1" }), null);
  const queued = { ...items[0], item_id: "async-task:queued", status: "pending" };
  const delivery = { ...queued, item_id: "async-task:waiting", task_notification: "pending" };
  const accepted = { ...queued, item_id: "async-task:accepted", turn_id: "callback" };
  const warning = { ...accepted, item_id: "async-task:failed", status: "failed" };
  const renderDock = () => renderToStaticMarkup(createElement(BackgroundTaskControl, {
    processes: state.runtimes[sid].backgroundProcesses,
  }));
  send({ type: "background_process_sync", items: [accepted, delivery, queued, warning, ...items] });
  assert.match(renderDock(), /后台任务 · 2/);
  assert.match(renderDock(), /2 项进行中，1 项需要查看，1 项等待通知/);
  send({ type: "background_process_sync", items: [delivery] });
  assert.match(renderDock(), /待通知 · 1/);
  send({ type: "background_process_sync", items: [accepted, { ...queued, task_notification: "accepted" }] });
  assert.equal(renderDock(), "");

  const agent = { item_id: "codex-agent:native-child", kind: "agent", status: "running",
    title: "/root/finish_release", summary: "协作代理运行中" };
  send({ type: "background_process_sync", generation: "generation", items: [agent] });
  send({ type: "process", item_id: "spawn-call", kind: "agent", phase: "end",
    status: "succeeded", title: "协作代理已启动",
    input: { agent_run_id: agent.item_id } });
  assert.equal(state.runtimes[sid].backgroundProcesses[0].item_id, agent.item_id,
    "a successful spawn tool is not the native agent's completion");
  send({ type: "user_msg", msg_id: "parent-turn", prompt: "continue" });
  send({ type: "turn_end", turn_id: "parent-turn", result: { status: "completed" } });
  const agentDock = renderToStaticMarkup(createElement(BackgroundTaskControl, {
    processes: state.runtimes[sid].backgroundProcesses,
  }));
  assert.match(agentDock, /后台任务 · 1/);
  assert.equal(state.runtimes[sid].backgroundProcesses[0].status, "running");
  send({ type: "background_process_sync", generation: "generation", items: [] });
  assert.equal(state.runtimes[sid].backgroundProcesses.length, 0,
    "the child's own native terminal clears the agent");
  console.log("Codex background tasks: activity, narrative order, replay and rendering passed");
} finally {
  await harness.close();
}
