import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { createServer } from "vite";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import {
  normalizeAutoCompactSelection,
  parseAutoCompactArgument,
  validAutoCompactThreshold,
} from "../src/auto-compact.ts";
import { clientSlashesFor } from "../src/data.ts";
import { PROTOCOL_VERSION, type ServerEvent, type CodexContext, type ContextReport } from "../src/protocol.ts";
import { codexContextPresentation, codexContextPresets, formatContextTokens } from "../src/codex-context.ts";
import { RelayWs } from "../src/ws.ts";
import { historyContainsTurn, mergeInitialHistory } from "../src/history-merge.ts";
import type { Turn } from "../src/domain/conversation.ts";

function checkCodexRuntimePresentation() {
  const setting: CodexContext = { v: PROTOCOL_VERSION, ts: 1, type: "codex_context", sid: "stack@one",
    model: "gpt-6-astra", max_context_tokens: 400000, applied_max_context_tokens: null,
    applied_threshold_tokens: null, model_max_tokens: 872000, limit_tokens: 828400,
    context_window_tokens: 421053, pending: true, mutable: true, error: null };
  const native: ContextReport = { v: PROTOCOL_VERSION, ts: 2, type: "context_report", sid: setting.sid,
    model: setting.model, total_tokens: 371048, max_tokens: 400000, percentage: 92.762,
    auto_compact_threshold_tokens: 378947, source: "native_estimate", categories: [] };
  const before = JSON.stringify(setting);
  assert.deepEqual(codexContextPresentation(setting, native), {
    capacity: 400000, threshold: 378947, matchesSaved: true,
    status: "原生上限 400,000，与已保存设置一致",
  });
  assert.equal(JSON.stringify(setting), before, "runtime evidence cannot mutate the native configuration receipt");
  const lower = codexContextPresentation({ ...setting, max_context_tokens: 300000 }, native);
  assert.equal(lower.capacity, 400000);
  assert.equal(lower.matchesSaved, false);
  assert.equal(lower.status, "已保存上限 300,000，等待原生确认");
  for (const invalid of [null, { ...native, source: "recent_turn" as const },
    { ...native, available: false }, { ...native, model: "other-model" },
    { ...native, sid: "primary@one" }, { ...native, max_tokens: 0 }]) {
    const presentation = codexContextPresentation(setting, invalid);
    assert.equal(presentation.capacity, null);
    assert.equal(presentation.matchesSaved, false);
    assert.equal(presentation.status, "已保存上限 400,000，等待原生运行数据");
  }
  assert.equal(codexContextPresentation({ ...setting, max_context_tokens: null }, native).status,
    "已保存上限 默认值，等待原生确认", "a matching number cannot prove default inheritance");
  assert.equal(codexContextPresentation({ ...setting, pending: false }, native).status, null);
  const older = { ...setting, applied_max_context_tokens: 300000, applied_threshold_tokens: 284211 };
  assert.equal(codexContextPresentation(older, { ...native, auto_compact_threshold_tokens: null }).threshold, null,
    "do not label a different window's old threshold as the runtime threshold");
  assert.equal(codexContextPresentation(older, null).capacity, 300000);
}
checkCodexRuntimePresentation();
assert.deepEqual(codexContextPresets(null), []);
assert.deepEqual(codexContextPresets(19000), []);
assert.deepEqual(codexContextPresets(300000), [200000]);
assert.deepEqual(codexContextPresets(828400), [200000, 300000, 400000]);
assert.equal(formatContextTokens(400000), "400K");
assert.equal(formatContextTokens(1000000), "1M");
assert.equal(formatContextTokens(828400), "828,400");

// Claude writes the native /compact user UUID after the boundary, while the
// live command can finish without echoing that UUID. Both projections still
// share the exact boundary-derived receipt; identical prose is not identity.
const compactReceipt = "compact-result-0123456789abcdef01234567";
const manualLive: Turn = {
  id: "compact-live", prompt: "/compact", done: true, ts: 1000, doneTs: 126960,
  blocks: [{ kind: "process", processKind: "compaction", item_id: "native-boundary",
    turn_id: "compact-live", phase: "end", status: "succeeded", done: true, title: "压缩上下文" },
  { kind: "text", message_id: compactReceipt, channel: "final", done: true,
    text: "上下文已压缩，可以继续当前会话。" }],
};
const manualHistory: Turn = {
  ...manualLive, id: "native-command", blocks: manualLive.blocks.slice(1),
  historyTurnId: "native-command", detailEventCount: 1,
};
assert.equal(historyContainsTurn([manualHistory], manualLive), true,
  "the native compact receipt binds a live command even without a user UUID echo");
const compactMerged = mergeInitialHistory([manualHistory], [manualLive]);
assert.equal(compactMerged.length, 1);
assert.equal(compactMerged[0].id, "compact-live");
assert.equal(compactMerged[0].historyTurnId, "native-command");
assert.equal(compactMerged[0].blocks.filter(b => b.kind === "text").length, 1);
assert.equal(mergeInitialHistory([manualHistory], [manualHistory, manualLive]).length, 1,
  "already cached canonical + live duplicates heal on the next history merge");
assert.equal(mergeInitialHistory([], [manualHistory, manualLive]).length, 1,
  "restoring a cached duplicate also uses exact receipt identity");
const secondCompact: Turn = { ...manualLive, id: "compact-second", blocks: [
  { kind: "text", message_id: "compact-result-fedcba9876543210fedcba98",
    channel: "final", done: true, text: "上下文已压缩，可以继续当前会话。" },
] };
assert.equal(mergeInitialHistory([manualHistory], [manualLive, secondCompact]).length, 2,
  "two real compactions remain distinct even with equal prompts, text and clocks");
assert.equal(mergeInitialHistory([manualHistory], [{ ...manualLive, prompt: "explain compact" }]).length, 2,
  "only a manual command can use the manual receipt alias");
assert.equal(mergeInitialHistory([manualHistory], [{ ...manualLive, blocks: [] }]).length, 2,
  "an unproven pending command cannot be guessed from its prompt or timestamp");
assert.equal(mergeInitialHistory([{ ...manualHistory, blocks: manualLive.blocks.slice(0, 1) }],
  [{ ...manualLive, blocks: manualLive.blocks.slice(0, 1) }]).length, 1,
  "full history can prove identity from the native completed boundary alone");


assert.equal(clientSlashesFor("claude").has("autocompact"), true);
assert.equal(clientSlashesFor("codex").has("autocompact"), true,
  "Codex must intercept the shared Work command and reject it locally");
assert.deepEqual(parseAutoCompactArgument("inherit"), {
  ok: true,
  selection: { mode: "inherit", thresholdTokens: null },
});
assert.deepEqual(parseAutoCompactArgument("auto"), {
  ok: true,
  selection: { mode: "auto", thresholdTokens: null },
});
assert.deepEqual(parseAutoCompactArgument("250k"), {
  ok: true,
  selection: { mode: "custom", thresholdTokens: 250_000 },
});
assert.deepEqual(parseAutoCompactArgument("0.5m"), {
  ok: true,
  selection: { mode: "custom", thresholdTokens: 500_000 },
});
assert.equal(parseAutoCompactArgument("99999").ok, false);
assert.equal(parseAutoCompactArgument("100.0005k").ok, false);
assert.equal(validAutoCompactThreshold(100_000), true);
assert.equal(validAutoCompactThreshold(1_000_001), false);
assert.equal(validAutoCompactThreshold(200_000, 200_000), true);
assert.equal(validAutoCompactThreshold(500_000, 200_000), false);
assert.equal(parseAutoCompactArgument("500k", 200_000).ok, false);
assert.equal(parseAutoCompactArgument("200k", 200_000).ok, true);
assert.deepEqual(normalizeAutoCompactSelection("custom", null), {
  mode: "inherit", thresholdTokens: null,
});

const composerSource = readFileSync(resolve(
  process.cwd(), "src/components/Composer.tsx"), "utf8");
const contextPopoverSource = readFileSync(resolve(
  process.cwd(), "src/components/ContextPopover.tsx"), "utf8");
const cssSource = readFileSync(resolve(process.cwd(), "src/index.css"), "utf8");
const appSource = readFileSync(resolve(process.cwd(), "src/App.tsx"), "utf8");
const newChatSource = readFileSync(resolve(
  process.cwd(), "src/components/NewChatView.tsx"), "utf8");
const btwSource = readFileSync(resolve(
  process.cwd(), "src/components/BtwPanel.tsx"), "utf8");
assert.doesNotMatch(composerSource, /hint-auto-compact/,
  "autocompact must not occupy a persistent main-composer control");
assert.doesNotMatch(composerSource, /<span>自动压缩<\/span><b>/,
  "Work settings must not expose a persistent autocompact row");
assert.match(composerSource,
  /if \(slash === "autocompact"\) \{[\s\S]{0,120}setInput\("\/autocompact "\)/,
  "choosing the command suggestion must wait for an explicit send");
assert.doesNotMatch(newChatSource, /auto-compact-chip/,
  "new-chat autocompact must remain command-only");
assert.doesNotMatch(btwSource, /压缩 ·/,
  "BTW autocompact must remain command-only");
assert.match(appSource,
  /const requestContext = \(\) => \{[\s\S]{0,1000}sendContextRequestTo\(focusedSid, true\)/,
  "opening the context popover must explicitly request the native reading");
assert.doesNotMatch(appSource,
  /runtime\?\.contextRequestId\s*\|\|\s*runtime\?\.contextRefreshDeferred/,
  "reopening an idle popover must retry a previously deferred native read");
assert.match(composerSource, /contextExactReport/,
  "the popover must retain its last exact report while a native refresh loads");
assert.doesNotMatch(contextPopoverSource, /正在读取真实上下文/,
  "native context reads must refresh without a loading notice");
assert.doesNotMatch(composerSource + contextPopoverSource,
  /最近一轮|最近一次|容量未知/,
  "transcript estimates must not masquerade as the popover's real context");
assert.doesNotMatch(composerSource + contextPopoverSource, /capacity-unknown/,
  "unknown capacity must not add a permanent pseudo-context ring state");
assert.doesNotMatch(cssSource, /\.hint-ring\.capacity-unknown/,
  "removed pseudo-context states must not leave dead styling behind");
assert.match(appSource,
  /if \(eventEngine === "claude"\)[\s\S]{0,500}scheduleDeferredClaudeContextRefresh\(msg\.sid, "claude"\)/,
  "a deferred user refresh must retry after the authoritative idle boundary");
assert.match(appSource,
  /function handleSnapshot[\s\S]{0,700}e\.state === "idle"[\s\S]{0,500}scheduleDeferredClaudeContextRefresh/,
  "an idle replacement-wrapper Snapshot must also resume a deferred refresh");
assert.match(appSource,
  /msg\.code === "busy"[\s\S]{0,520}scheduleDeferredClaudeContextRefresh\([\s\S]{0,120}true\)/,
  "an idle/finalizer busy race must receive a bounded compensating retry");
assert.match(appSource,
  /const delays = \[100, 300, 750\] as const;[\s\S]{0,180}attempt >= delays\.length/,
  "finalizer catch-up must be bounded rather than poll a stuck session forever");
assert.match(appSource,
  /runtime\?\.contextRequestId[\s\S]{0,120}contextRequestLaunchesRef\.current\.has\(sid\)/,
  "context requests need a synchronous launch latch in addition to reducer state");
assert.match(appSource,
  /msg\.type === "turn_end"[\s\S]{0,300}!runtime\?\.contextRefreshDeferred[\s\S]{0,160}sendContextRequestTo\(msg\.sid, false, ws\)/,
  "TurnEnd cache reads must not overtake a deferred native refresh");
assert.match(composerSource, /if \(!ctxOpen\) p\.onContext\(\);/,
  "closing a context popover must not issue another native control request");
for (const [source, argument, condition] of [
  [newChatSource, "args", /slash === "autocompact"/],
  [btwSource, "command.args", /command\?\.slash === "autocompact"/],
] as const) {
  assert.match(source, condition,
    "secondary composers must intercept autocompact before model submission");
  assert.match(source,
    new RegExp(`if \\(!${argument.replace(".", "\\.")}\\) \\{[\\s\\S]{0,160}setAutoCompactOpen\\(true\\)`),
    "a bare autocompact command must open its hidden editor");
  assert.ok(source.includes(`parseAutoCompactArgument(${argument}`),
    "a parameterized autocompact command must apply directly");
}


class FakeWebSocket {
  static readonly OPEN = 1;
  static readonly instances: FakeWebSocket[] = [];

  readonly sent: string[] = [];
  readyState = FakeWebSocket.OPEN;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: ((event: { code: number }) => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(readonly url: string) {
    FakeWebSocket.instances.push(this);
  }

  send(raw: string): void {
    this.sent.push(raw);
  }

  close(): void {
    this.readyState = 3;
  }
}

Object.assign(globalThis, {
  window: Object.assign(new EventTarget(), {
    location: { protocol: "http:", host: "relay.test" },
  }),
  document: Object.assign(new EventTarget(), { hidden: false }),
  WebSocket: FakeWebSocket,
});

const relay = new RelayWs({
  onEvent: () => {},
  onConnState: () => {},
});
relay.start();
const socket = FakeWebSocket.instances.at(-1);
assert.ok(socket);
socket.onopen?.();

relay.setFocusedSid("claude-autocompact", "claude", "code");
relay.sendGetContext();
const automaticContextFrame = JSON.parse(socket.sent.at(-1) ?? "{}");
assert.equal(automaticContextFrame.refresh, false,
  "automatic context reads must not request a forced refresh");
relay.sendGetContext(true);
assert.equal(JSON.parse(socket.sent.at(-1) ?? "{}").refresh, true,
  "an explicit context read must request a fresh native value");

assert.equal(relay.sendSetAutoCompact("custom", 250_000), true);
const autoCompactFrame = JSON.parse(socket.sent.at(-1) ?? "{}");
assert.equal(autoCompactFrame.type, "set_auto_compact");
assert.equal(autoCompactFrame.sid, "claude-autocompact");
assert.equal(autoCompactFrame.mode, "custom");
assert.equal(autoCompactFrame.threshold_tokens, 250_000);
assert.equal(typeof autoCompactFrame.cmd_id, "string");
assert.equal(typeof autoCompactFrame.client_id, "string");

assert.equal(relay.sendSetAutoCompactTo("btw-pinned", "auto"), true);
const btwAutoCompactFrame = JSON.parse(socket.sent.at(-1) ?? "{}");
assert.equal(btwAutoCompactFrame.type, "set_auto_compact");
assert.equal(btwAutoCompactFrame.sid, "btw-pinned");
assert.equal(btwAutoCompactFrame.mode, "auto");
assert.equal("threshold_tokens" in btwAutoCompactFrame, false);

const beforeInvalidAutoCompact = socket.sent.length;
assert.equal(relay.sendSetAutoCompact("custom", null), false);
assert.equal(relay.sendSetAutoCompactTo(
  "btw-pinned", "custom", 99_999), false);
assert.equal(socket.sent.length, beforeInvalidAutoCompact,
  "invalid custom thresholds must never enter the reliable outbox");

assert.equal(relay.sendNewSession(
  "/tmp/project", "claude", null, null,
  { prompt: "custom compact", msg_id: "autocompact-create-message" },
  undefined, undefined, undefined, undefined, undefined,
  "code", null, null,
  { mode: "custom", thresholdTokens: 250_000 },
), true);
const autoCompactSessionFrame = JSON.parse(socket.sent.at(-1) ?? "{}");
assert.equal(autoCompactSessionFrame.type, "new_session");
assert.equal(autoCompactSessionFrame.auto_compact_mode, "custom");
assert.equal(
  autoCompactSessionFrame.auto_compact_threshold_tokens, 250_000);
assert.equal(autoCompactSessionFrame.prompt, "custom compact");

const beforeInvalidAutoCompactSession = socket.sent.length;
assert.equal(relay.sendNewSession(
  "/tmp/project", "claude", null, null,
  { prompt: "invalid compact", msg_id: "invalid-autocompact-create" },
  undefined, undefined, undefined, undefined, undefined,
  "code", null, null,
  { mode: "custom", thresholdTokens: null },
), false);
assert.equal(socket.sent.length, beforeInvalidAutoCompactSession,
  "an invalid create request must not reserve focus ownership or send a frame");
relay.stop();


const reducerHarness = await createServer({
  root: process.cwd(),
  appType: "custom",
  logLevel: "silent",
  server: { middlewareMode: true, watch: null },
});
try {
  const { default: CodexContextControl } = await reducerHarness.ssrLoadModule(
    "/src/components/CodexContextControl.tsx");
  const defaultContext: CodexContext = {
    v: PROTOCOL_VERSION, ts: 2, type: "codex_context", sid: "context-ui", model: "fixture",
    max_context_tokens: null, applied_max_context_tokens: 475000,
    applied_threshold_tokens: 450000, model_max_tokens: 872000, limit_tokens: 828400,
    context_window_tokens: null, pending: false, mutable: true, error: null,
  };
  const controls = renderToStaticMarkup(createElement(CodexContextControl, {
    state: defaultContext, onChange: () => true,
  }));
  assert.match(controls, /auto-compact-options/);
  assert.match(controls, /跟随 Codex/);
  assert.match(controls, /生效上限 475K/);
  assert.match(controls, /实际阈值 450K/);
  assert.match(controls, /模型最大窗口/);
  assert.match(controls, /828,400/);
  assert.doesNotMatch(controls, /<form|等待会话|等待原生/);
  assert.match(controls, /aria-pressed="true"/);
  const unknownModel = renderToStaticMarkup(createElement(CodexContextControl, {
    state: { ...defaultContext, limit_tokens: null }, onChange: () => true,
  }));
  assert.doesNotMatch(unknownModel, />200K<|>300K<|>400K</);
  const { default: ContextPopover } = await reducerHarness.ssrLoadModule(
    "/src/components/ContextPopover.tsx");
  const contextDetails = renderToStaticMarkup(createElement(ContextPopover, {
    codex: true, codexContext: defaultContext,
    report: { v: PROTOCOL_VERSION, ts: 2, type: "context_report", sid: defaultContext.sid,
      model: defaultContext.model, source: "native_estimate", total_tokens: 171528,
      max_tokens: 475000, percentage: 36.11, categories: [], auto_compact_threshold_tokens: 450000 },
  }));
  assert.match(contextDetails, /303,472/);
  assert.match(contextDetails, /25,000/);
  assert.doesNotMatch(contextDetails, /<button|设置上下文/);
  const { default: AutoCompactControl } = await reducerHarness.ssrLoadModule(
    "/src/components/AutoCompactControl.tsx");
  const claudeControls = renderToStaticMarkup(createElement(AutoCompactControl, {
    value: { mode: "inherit", thresholdTokens: null }, modelMaxTokens: 200000,
    effectiveThresholdTokens: 167000, rawMaxTokens: 200000, onChange: () => {},
  }));
  assert.match(claudeControls, /模型最大窗口 200K/);
  assert.match(claudeControls, /实际阈值 167K/);
  assert.match(claudeControls, /disabled="">500K/);
  assert.match(claudeControls, /disabled="">1M/);
  assert.doesNotMatch(claudeControls, /disabled="">200K/);
  const { createRuntime, initialState, reduce } =
    await reducerHarness.ssrLoadModule("/src/reducer.ts");
  const event = (body: Record<string, unknown>): ServerEvent => ({
    v: PROTOCOL_VERSION,
    ts: 10,
    ...body,
  } as ServerEvent);

  const codexContextSid = "codex-applied-context";
  const codexOldReport = event({ type: "context_report", sid: codexContextSid,
    total_tokens: 142_045, max_tokens: 258_400, percentage: 55, categories: [] });
  let codexContextState = reduce({
    ...initialState,
    focusedSid: codexContextSid,
    runtimes: { [codexContextSid]: createRuntime() },
  }, { type: "event", event: codexOldReport });
  const codexSetting = event({ type: "codex_context", sid: codexContextSid,
    max_context_tokens: 400_000, applied_max_context_tokens: null,
    applied_threshold_tokens: null, pending: true });
  codexContextState = reduce(codexContextState, { type: "event", event: codexSetting });
  assert.equal(codexContextState.runtimes[codexContextSid].contextReport, codexOldReport);
  codexContextState = reduce(codexContextState, { type: "event", event: {
    ...codexSetting, applied_max_context_tokens: 400_000,
    applied_threshold_tokens: 378_947, pending: false,
  } as ServerEvent });
  assert.equal(codexContextState.runtimes[codexContextSid].contextReport, null,
    "accepted Codex settings clear the previous configuration's capacity");
  const codexFreshReport = event({ ...codexOldReport, max_tokens: 400_000, percentage: 35.51 });
  codexContextState = reduce(codexContextState, { type: "event", event: codexFreshReport });
  assert.equal(codexContextState.runtimes[codexContextSid].contextReport, codexFreshReport);
  codexContextState = reduce(codexContextState, { type: "event", event: {
    ...codexSetting, max_context_tokens: null, applied_max_context_tokens: 400_000,
    applied_threshold_tokens: 378_947, pending: true,
  } as ServerEvent });
  assert.equal(codexContextState.runtimes[codexContextSid].contextReport, codexFreshReport,
    "a pending reset retains the still-applied capacity");
  codexContextState = reduce(codexContextState, { type: "event", event: {
    ...codexSetting, max_context_tokens: 300_000, applied_max_context_tokens: 300_000,
    applied_threshold_tokens: 284_211, pending: false,
  } as ServerEvent });
  assert.equal(codexContextState.runtimes[codexContextSid].contextReport, null,
    "lowering Codex capacity must clear the old larger window too");
  const coldState = reduce({ ...initialState,
    focusedSid: codexContextSid,
    runtimes: { [codexContextSid]: { ...createRuntime(), contextReport: codexFreshReport } },
  }, { type: "event", event: event({ ...codexSetting,
    max_context_tokens: 300_000, applied_max_context_tokens: 300_000,
    applied_threshold_tokens: 284_211, pending: false }) });
  assert.equal(coldState.runtimes[codexContextSid].contextReport, null,
    "the first accepted Codex capacity invalidates a larger cached report");

  assert.equal(createRuntime().autoCompact, null,
    "a session must not claim a mode before the wrapper reports it");
  const sid = "claude-autocompact-state";
  const state = reduce({
    ...initialState,
    focusedSid: sid,
    runtimes: { [sid]: createRuntime() },
  }, {
    type: "event",
    event: event({
      type: "auto_compact",
      sid,
      mode: "custom",
      threshold_tokens: 250_000,
      applied_mode: "inherit",
      pending: true,
      phase: "waiting_terminal",
      mutable: true,
    }),
  });
  assert.equal(state.runtimes[sid].autoCompact.mode, "custom");
  assert.equal(state.runtimes[sid].autoCompact.threshold_tokens, 250_000);
  assert.equal(state.runtimes[sid].autoCompact.applied_mode, "inherit");
  assert.equal(state.runtimes[sid].autoCompact.pending, true);
  assert.equal(state.runtimes[sid].autoCompact.phase, "waiting_terminal");

  let contextState = reduce({
    ...initialState,
    focusedSid: sid,
    runtimes: { [sid]: createRuntime() },
  }, {
    type: "begin_context_request",
    sid,
    requestId: "context-request-b",
  });
  contextState = reduce(contextState, {
    type: "event",
    event: event({
      type: "context_report",
      sid,
      request_id: "context-request-a",
      total_tokens: 120,
      max_tokens: 1_000,
      percentage: 12,
      categories: [],
    }),
  });
  assert.equal(contextState.runtimes[sid].contextReport?.total_tokens, 120,
    "every valid broadcast report should refresh the visible reading");
  assert.equal(contextState.runtimes[sid].contextRequestId, "context-request-b",
    "an older report must not settle a newer explicit context request");
  contextState = reduce(contextState, {
    type: "event",
    event: event({
      type: "context_report",
      sid,
      request_id: "context-request-b",
      total_tokens: 140,
      max_tokens: 1_000,
      percentage: 14,
      categories: [],
    }),
  });
  assert.equal(contextState.runtimes[sid].contextRequestId, null,
    "only the matching report may settle the pending context request");
  assert.equal(contextState.runtimes[sid].contextExactReport?.total_tokens, 140,
    "a successful native report must become the durable exact reading");

  contextState = reduce(contextState, {
    type: "event",
    event: event({
      type: "model",
      sid,
      model: "claude-opus-5[1m]",
    }),
  });
  assert.equal(contextState.runtimes[sid].model, "claude-opus-5[1m]");
  assert.equal(contextState.runtimes[sid].contextReport, null,
    "a model change must retire the previous model's visible context total");
  assert.equal(contextState.runtimes[sid].contextExactReport, null,
    "a model change must retire the previous model's exact breakdown");

  contextState = reduce(contextState, {
    type: "event",
    event: event({
      type: "context_report",
      sid,
      total_tokens: 160,
      max_tokens: 2_000,
      percentage: 8,
      model: "claude-opus-5[1m]",
      categories: [],
    }),
  });
  contextState = reduce(contextState, {
    type: "event",
    event: event({
      type: "model",
      sid,
      model: "claude-opus-5[1m]",
    }),
  });
  assert.equal(contextState.runtimes[sid].contextExactReport?.total_tokens, 160,
    "a repeated announcement for the report's model must retain exact context");

  contextState = reduce(contextState, {
    type: "event",
    event: event({
      type: "context_report",
      sid,
      total_tokens: 180,
      max_tokens: 1_000,
      percentage: 18,
      source: "recent_turn",
      categories: [],
    }),
  });
  assert.equal(contextState.runtimes[sid].contextReport?.total_tokens, 180,
    "the lightweight ring may track the latest turn estimate");
  assert.equal(contextState.runtimes[sid].contextExactReport?.total_tokens, 180,
    "newer Claude usage must replace the older control reading in the popover");

  contextState = reduce(contextState, {
    type: "begin_context_request",
    sid,
    requestId: "context-busy",
  });
  contextState = reduce(contextState, {
    type: "event",
    event: event({
      type: "error",
      sid,
      code: "busy",
      message: "busy",
      request_id: "context-busy",
    }),
  });
  assert.equal(contextState.runtimes[sid].contextRequestId, null);
  assert.equal(contextState.runtimes[sid].contextRefreshDeferred, true,
    "a busy native read must remain queued for the next terminal boundary");
  assert.equal(contextState.runtimes[sid].contextError, null,
    "a deferred refresh is not a user-visible failure");
  assert.equal(contextState.runtimes[sid].contextExactReport?.total_tokens, 180,
    "deferral must preserve the latest usable report");

  contextState = reduce(contextState, {
    type: "event",
    event: event({
      type: "context_report",
      sid,
      total_tokens: 190,
      max_tokens: 1_000,
      percentage: 19,
      source: "recent_turn",
      categories: [],
    }),
  });
  assert.equal(contextState.runtimes[sid].contextRefreshDeferred, true,
    "a recent-turn broadcast must not consume an exact refresh intent");
  contextState = reduce(contextState, {
    type: "event",
    event: event({
      type: "context_report",
      sid,
      total_tokens: 195,
      max_tokens: 1_000,
      percentage: 19.5,
      source: "cached_control",
      categories: [],
    }),
  });
  assert.equal(contextState.runtimes[sid].contextRefreshDeferred, true,
    "a cached old-generation report must not consume an exact refresh intent");

  let pollingDeferred = reduce(contextState, {
    type: "begin_context_request", sid, requestId: "cache-poll", refresh: false,
  });
  assert.equal(pollingDeferred.runtimes[sid].contextRefreshDeferred, true);
  pollingDeferred = reduce(pollingDeferred, {
    type: "event", event: event({
      type: "context_report", sid, request_id: "cache-poll",
      total_tokens: 198, max_tokens: 1_000, percentage: 19.8,
      source: "recent_turn", categories: [],
    }),
  });
  assert.equal(pollingDeferred.runtimes[sid].contextRequestId, null);
  assert.equal(pollingDeferred.runtimes[sid].contextRefreshDeferred, true,
    "a matching cache-only poll must not cancel an idle-only native refresh");
  assert.equal(pollingDeferred.runtimes[sid].contextExactReport?.total_tokens, 198);

  const deferredSatisfied = reduce(contextState, {
    type: "event",
    event: event({
      type: "context_report",
      sid,
      total_tokens: 200,
      max_tokens: 1_000,
      percentage: 20,
      source: "control",
      categories: [],
    }),
  });
  assert.equal(deferredSatisfied.runtimes[sid].contextRefreshDeferred, false,
    "another fresh native control report may satisfy the deferred intent");

  contextState = reduce(contextState, {
    type: "begin_context_request",
    sid,
    requestId: "context-failed",
  });
  contextState = reduce(contextState, {
    type: "event",
    event: event({
      type: "error",
      sid,
      code: "internal",
      message: "context unavailable",
      request_id: "context-failed",
    }),
  });
  assert.equal(contextState.runtimes[sid].contextRefreshDeferred, false);
  assert.match(contextState.runtimes[sid].contextError ?? "", /操作未完成/);
  assert.equal(contextState.runtimes[sid].contextExactReport?.total_tokens, 195,
    "a failed refresh must preserve the last exact report");

  const unrequestedContextState = reduce({
    ...initialState,
    focusedSid: sid,
    runtimes: {
      [sid]: {
        ...createRuntime(),
        contextError: "stale context error",
      },
    },
  }, {
    type: "event",
    event: event({
      type: "context_report",
      sid,
      total_tokens: 160,
      max_tokens: 1_000,
      percentage: 16,
      categories: [],
    }),
  });
  assert.equal(unrequestedContextState.runtimes[sid].contextError, null,
    "an unrequested broadcast should clear an obsolete local error");
  assert.equal(unrequestedContextState.runtimes[sid].contextReport?.total_tokens,
    160);

  let compactState = {
    ...initialState, focusedSid: "compact-session",
    runtimes: { "compact-session": createRuntime() },
  };
  const compactEvent = (body: Record<string, unknown>) => ({
    type: "event", event: event({ sid: "compact-session", ...body }),
  });
  compactState = reduce(compactState, compactEvent({
    type: "context_report", source: "control", total_tokens: 600_000,
    max_tokens: 800_000, percentage: 75, categories: [],
  }));
  compactState = reduce(compactState, compactEvent({
    type: "context_report", source: "recent_turn", total_tokens: 8_000,
    max_tokens: 800_000, percentage: 1, categories: [],
  }));
  compactState = reduce(compactState, compactEvent({
    type: "context_report", available: false, total_tokens: 0,
    max_tokens: 0, percentage: 0, categories: [],
  }));
  assert.equal(compactState.runtimes["compact-session"].contextExactReport.total_tokens, 8_000,
    "a transient read failure retains the new post-compact count, never the old control sample");
  compactState = reduce(compactState, compactEvent({
    type: "context_report", source: "recent_turn", total_tokens: 9_000,
    max_tokens: 0, percentage: 0, categories: [],
  }));
  assert.equal(compactState.runtimes["compact-session"].contextExactReport.total_tokens, 8_000,
    "temporary capacity loss keeps the complete last reading until native summary recovers");

  const start = { type: "process", kind: "compaction", item_id: "compact-status",
    phase: "start", status: "running", turn_id: "compact-turn", title: "压缩上下文" };
  compactState = reduce(compactState, compactEvent(start));
  const { ProcessActivity } = await reducerHarness.ssrLoadModule(
    "/src/components/ProcessTimeline.tsx");
  const getCompactBlock = () => compactState.runtimes["compact-session"].turns
    .flatMap((turn: { blocks: unknown[] }) => turn.blocks)[0];
  const runningMarkup = renderToStaticMarkup(createElement(ProcessActivity, {
    block: getCompactBlock(),
  }));
  assert.match(runningMarkup, /process-compaction-running/);
  assert.match(runningMarkup, /正在压缩上下文/);
  const end = { ...start, item_id: "native-boundary", phase: "end", status: "succeeded",
    summary: "手动压缩 · 600,000 → 8,000 tokens", duration_ms: 20_000,
    input: { compaction_started_id: "compact-status" } };
  // A detail response can finish the live placeholder before the final
  // native id is bound. The late receipt must keep the full reading.
  let late = reduce(compactState, compactEvent({ ...end, item_id: "compact-status", input: undefined }));
  late = reduce(late, compactEvent({ ...end, summary: "手动压缩", duration_ms: null }));
  const bound = late.runtimes["compact-session"].turns[0].blocks;
  assert.equal(bound.length, 1);
  assert.equal(bound[0].item_id, end.item_id);
  assert.equal(bound[0].summary, end.summary);
  assert.equal(bound[0].duration_ms, 20_000);
  compactState = reduce(compactState, compactEvent(end));
  compactState = reduce(compactState, compactEvent(end));
  assert.equal(compactState.runtimes["compact-session"].turns.length, 1);
  assert.equal(compactState.runtimes["compact-session"].turns[0].blocks.length, 1,
    "a completed native boundary replaces its exact status placeholder once");
  const compactBlock = getCompactBlock() as { item_id: string; done: boolean; input?: unknown };
  assert.equal(compactBlock.item_id, "native-boundary");
  assert.equal(compactBlock.done, true);
  assert.equal(compactBlock.input, undefined, "internal binding metadata stays out of the UI");
  const completedMarkup = renderToStaticMarkup(createElement(ProcessActivity, { block: compactBlock }));
  assert.doesNotMatch(completedMarkup, /process-compaction-running/);
  assert.match(completedMarkup, /600,000 → 8,000 tokens/);

  const defaultNewChat = reduce(initialState, {
    type: "enter_new_chat",
    cwd: "/repo",
  });
  assert.equal(defaultNewChat.newChat?.autoCompactMode, "inherit");
  assert.equal(defaultNewChat.newChat?.autoCompactThresholdTokens, null,
    "new Claude chats must not override the native autocompact window");

  const newChat = reduce(defaultNewChat, {
    type: "set_new_chat_auto_compact",
    mode: "custom",
    thresholdTokens: 500_000,
  });
  assert.equal(newChat.newChat?.autoCompactMode, "custom");
  assert.equal(newChat.newChat?.autoCompactThresholdTokens, 500_000);
} finally {
  await reducerHarness.close();
}

console.log("Claude autocompact tests passed");
