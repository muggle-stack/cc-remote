import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

import type { Notice, ServerEvent, StatusReport } from "../src/protocol.ts";
import {
  resetCreditConfirmation, resetCreditPresentation,
} from "../src/rate-limit-reset.ts";

const harness = await createServer({
  root: process.cwd(),
  appType: "custom",
  logLevel: "silent",
  server: { middlewareMode: true, watch: null },
});

try {
  const {
    createRuntime, initialState, reduce, MAX_SESSION_NOTICES,
  } = await harness.ssrLoadModule("/src/reducer.ts");
  const { NoticeStack } = await harness.ssrLoadModule(
    "/src/components/NoticeStack.tsx");
  const { StatusSheet } = await harness.ssrLoadModule(
    "/src/components/StatusSheet.tsx");
  const { UsageMeter } = await harness.ssrLoadModule(
    "/src/components/UsageMeter.tsx");
  const {
    accountQuotaWindows, activeRateLimits, quotaTone, quotaWindowLabel,
    quotaWindowsForLimits, remainingPercent, nextRateLimitReset,
  } = await harness.ssrLoadModule("/src/rate-limit-usage.ts");
  const { conversationNotices, statusNotices } = await harness.ssrLoadModule(
    "/src/notice-presentation.ts");
  const {
    ReconnectBanner, TRANSIENT_BANNER_TTL_MS,
  } = await harness.ssrLoadModule("/src/components/ReconnectBanner.tsx");
  const { ErrorBoundary } = await harness.ssrLoadModule(
    "/src/ErrorBoundary.tsx");
  const {
    presentCommandProblem, presentHistoricalTurnProblem, presentTurnProblem,
    presentTurnOutcome,
  } = await harness.ssrLoadModule("/src/problem-presentation.ts");
  const { mergeInitialHistory, restoreCachedTurnDetails } = await harness.ssrLoadModule("/src/history-merge.ts");
  const compactNotice = {
    type: "notice", v: 1, ts: 1, notice_id: "compact-completed", severity: "info",
    category: "runtime", title: "上下文压缩完成", message: "native compact boundary",
  } as Notice;
  for (const title of ["上下文压缩已启动", "上下文压缩完成"]) {
    const notices = [{ ...compactNotice, title }];
    assert.deepEqual(conversationNotices(notices), [],
      "routine compaction receipts must not duplicate inline progress");
    assert.equal(renderToStaticMarkup(createElement(NoticeStack, {
      notices, onDismiss: () => {},
    })), "", "hidden compaction receipts must not leave an empty banner");
  }
  const compactWarning = { ...compactNotice, notice_id: "compact-failed",
    severity: "warning", title: "上下文压缩失败", message: "请稍后重试。" } as Notice;
  const compactWarnings = conversationNotices([compactNotice, compactWarning]);
  assert.equal(compactWarnings.length, 1);
  assert.equal(compactWarnings[0].notice_id, compactWarning.notice_id);
  assert.equal(compactWarnings[0].message, compactWarning.message);
  const compactWarningHtml = renderToStaticMarkup(createElement(NoticeStack, {
    notices: [compactNotice, compactWarning], onDismiss: () => {},
  }));
  assert.match(compactWarningHtml, /上下文压缩失败/);
  assert.doesNotMatch(compactWarningHtml, /上下文压缩完成|压缩进度和结果/);
  const { default: ContextPopover } = await harness.ssrLoadModule("/src/components/ContextPopover.tsx");
  const contextHtml = renderToStaticMarkup(createElement(ContextPopover, {
    report: { total_tokens: 54_459, max_tokens: 1_000_000, percentage: 5.4,
      categories: [], model: "claude-fable-5-1[1m]" },
    autoCompact: { mode: "custom", threshold_tokens: 500_000, applied_mode: "custom",
      applied_threshold_tokens: 500_000, pending: false },
  }));
  assert.ok(contextHtml.includes("1,000,000"));
  assert.ok(contextHtml.includes("生效压缩阈值") && contextHtml.includes("500,000"));
  const nativeReport = {
    total_tokens: 181_318, max_tokens: 400_000, percentage: 45.33,
    categories: [], auto_compact_threshold_tokens: 367_000,
  };
  const restoredWindow = reduce({
    ...initialState, focusedSid: "restored",
    runtimes: { restored: { ...createRuntime(), contextReport: nativeReport } },
  }, { type: "event", event: {
    v: 1, ts: 12, type: "auto_compact", sid: "restored",
    mode: "custom", threshold_tokens: 400_000, applied_mode: "custom",
    applied_threshold_tokens: 400_000, pending: false,
  } }).runtimes.restored;
  assert.equal(restoredWindow.contextReport, nativeReport,
    "restoring a matching window must retain the CLI's lower compaction trigger");
  const nativeWindowHtml = renderToStaticMarkup(createElement(ContextPopover, {
    report: restoredWindow.contextReport, autoCompact: restoredWindow.autoCompact,
  }));
  assert.match(nativeWindowHtml, /181,318 \/ 400,000/);
  assert.match(nativeWindowHtml, /生效压缩阈值.*367,000/);
  const pendingHtml = renderToStaticMarkup(createElement(ContextPopover, {
    report: null, autoCompact: { mode: "custom", threshold_tokens: 500_000,
      applied_mode: "inherit", applied_threshold_tokens: null, pending: true },
  }));
  assert.ok(pendingHtml.includes("等待生效") && pendingHtml.includes("Claude 默认值"));
  const repairedHistory = reduce({
    ...initialState, focusedSid: "compact-session",
    runtimes: { "compact-session": { ...createRuntime(),
      historyRevision: "previous-wrapper", hydratedCacheTurnIds: ["internal-caveat"],
      turns: [{ id: "internal-caveat", prompt: "<local-command-caveat>internal</local-command-caveat>",
        blocks: [], done: true, error: "该轮未正常结束" }],
    } },
  }, { type: "event", event: {
    v: 1, ts: 12, type: "history", sid: "compact-session", session_id: "compact-session",
    events: [], detail: "summary", revision: "repaired-wrapper", has_more: false,
    in_progress: false, turns: [{ id: "real-user", prompt: "inspect", blocks: [],
      done: true, doneTs: 5, durationMs: 4_000 }],
  } });
  assert.deepEqual(repairedHistory.runtimes["compact-session"].turns.map((turn: { id: string }) => turn.id),
    ["real-user"], "canonical compact history removes the old cached disclaimer/error turn");
  const sid = "notice-session";
  const event = (body: Record<string, unknown>): ServerEvent => ({
    v: 10, ts: 10, sid, ...body,
  } as ServerEvent);
  let state = {
    ...initialState,
    banner: "machine reconnected — syncing…",
    focusedSid: sid,
    runtimes: { [sid]: createRuntime() },
  };

  // Per-session retention is bounded and duplicate ids replace/move instead of
  // growing the list.  Notice reduction must not mutate the reconnect banner.
  for (let index = 0; index < MAX_SESSION_NOTICES + 3; index += 1) {
    state = reduce(state, { type: "event", event: event({
      type: "notice",
      notice_id: `notice-${index}`,
      severity: "warning",
      category: "runtime",
      title: `warning ${index}`,
      message: "bounded message",
    }) });
  }
  assert.equal(state.runtimes[sid].notices.length, MAX_SESSION_NOTICES);
  assert.equal(state.runtimes[sid].notices[0].notice_id, "notice-3");
  state = reduce(state, { type: "event", event: event({
    type: "notice",
    notice_id: "notice-3",
    severity: "info",
    category: "deprecation",
    title: "updated",
    message: "same id",
  }) });
  assert.equal(state.runtimes[sid].notices.length, MAX_SESSION_NOTICES);
  assert.equal(state.runtimes[sid].notices.at(-1)?.title, "updated");
  assert.equal(state.banner, "machine reconnected — syncing…");

  state = reduce(state, {
    type: "dismiss_notice", sid, noticeId: "notice-3",
  });
  assert.equal(state.runtimes[sid].notices.some(
    (notice: Notice) => notice.notice_id === "notice-3"), false);

  state = reduce(state, {
    type: "command_error", detail: "详细过程已过期，请刷新会话后重试",
  });
  const staleDismiss = reduce(state, {
    type: "dismiss_banner", banner: "older warning",
  });
  assert.equal(staleDismiss.banner, "详细过程已过期，请刷新会话后重试",
    "an old timer must not dismiss a newer banner");
  state = reduce(state, {
    type: "dismiss_banner", banner: "详细过程已过期，请刷新会话后重试",
  });
  assert.equal(state.banner, undefined);

  const report = event({
    type: "status_report",
    thread: { thread_id: sid, status: "idle", active_flags: [] },
    runtime: {},
    context: {},
    account: null,
    rate_limits: [{
      limit_id: "codex", limit_name: "Codex", plan_type: "pro",
      primary: { used_percent: 40, resets_at: 900, window_duration_mins: 300 },
    }],
    usage: null,
    component_errors: [],
  }) as StatusReport;
  state = reduce(state, { type: "event", event: report });
  state = reduce(state, { type: "event", event: event({
    type: "rate_limit_update",
    limit_id: "codex",
    name: null,
    plan_type: null,
    reached_type: null,
    primary: { used_percent: 0, resets_at: 901, window_duration_mins: null },
    secondary: null,
  }) });
  let merged = state.runtimes[sid].statusReport?.rate_limits[0];
  assert.equal(merged?.primary?.used_percent, 40,
    "same-period live updates must not regress an authoritative percentage");
  assert.equal(merged?.primary?.resets_at, 901,
    "one-second provider reset jitter still belongs to the current period");
  state = reduce(state, { type: "event", event: event({
    type: "rate_limit_update",
    limit_id: "codex",
    name: null,
    plan_type: null,
    reached_type: null,
    primary: {
      used_percent: 0, resets_at: 18_900, window_duration_mins: 300,
    },
    secondary: null,
  }) });
  merged = state.runtimes[sid].statusReport?.rate_limits[0];
  assert.equal(merged?.primary?.used_percent, 0,
    "a confirmed new quota period may lower the used percentage");
  assert.equal(merged?.primary?.resets_at, 18_900);
  state = reduce(state, { type: "event", event: event({
    type: "rate_limit_update",
    limit_id: "codex",
    name: null,
    plan_type: null,
    reached_type: null,
    primary: { used_percent: 100, resets_at: 900, window_duration_mins: 300 },
    secondary: null,
  }) });
  merged = state.runtimes[sid].statusReport?.rate_limits[0];
  assert.equal(merged?.primary?.used_percent, 0,
    "a late snapshot from the previous period must be ignored");
  assert.equal(merged?.primary?.resets_at, 18_900);
  state = reduce(state, { type: "event", event: report });
  state = reduce(state, { type: "event", event: event({
    type: "rate_limit_update",
    limit_id: "codex",
    name: null,
    plan_type: null,
    reached_type: "rate_limit_reached",
    primary: { used_percent: 100, resets_at: null, window_duration_mins: null },
    secondary: null,
  }) });
  merged = state.runtimes[sid].statusReport?.rate_limits[0];
  assert.equal(merged?.limit_name, "Codex");
  assert.equal(merged?.plan_type, "pro");
  assert.equal(merged?.primary?.used_percent, 100);
  assert.equal(merged?.primary?.resets_at, 900);
  assert.equal(merged?.rate_limit_reached_type, "rate_limit_reached");
  assert.equal(Object.hasOwn(merged ?? {}, "credits"), false);
  assert.equal(Object.hasOwn(merged ?? {}, "individualLimit"), false);
  state = reduce(state, { type: "event", event: event({
    type: "rate_limit_update",
    limit_id: "codex",
    name: null,
    plan_type: null,
    reached_type: "",
    primary: { used_percent: 10, resets_at: null, window_duration_mins: 300 },
    secondary: null,
  }) });
  merged = state.runtimes[sid].statusReport?.rate_limits[0];
  assert.equal(merged?.rate_limit_reached_type, "");
  assert.equal(merged?.primary?.used_percent, 10,
    "an explicit allowed transition replaces exhausted usage without reset proof");
  assert.equal(merged?.primary?.resets_at, null,
    "an explicit allowed transition clears the exhausted period's old reset");

  // A delayed status response must not replace the newest in-flight read.
  state = reduce(state, {
    type: "begin_status_request", sid, requestId: "status-new",
  });
  const staleStatus = {
    ...report, request_id: "status-old",
    rate_limits: [{
      limit_id: "codex", primary: { used_percent: 100 },
    }],
  } as StatusReport;
  state = reduce(state, { type: "event", event: staleStatus });
  assert.equal(state.runtimes[sid].statusRequestId, "status-new");
  assert.equal(state.runtimes[sid].statusReport?.rate_limits[0]?.primary?.used_percent, 10,
    "stale status response must not replace the installed report");
  const uncorrelatedStatus = { ...staleStatus, request_id: undefined } as StatusReport;
  state = reduce(state, { type: "event", event: uncorrelatedStatus });
  assert.equal(state.runtimes[sid].statusRequestId, "status-new");
  assert.equal(state.runtimes[sid].statusReport?.rate_limits[0]?.primary?.used_percent, 10,
    "uncorrelated status response must not replace an in-flight request");
  const currentStatus = {
    ...report, request_id: "status-new",
    rate_limits: [{
      limit_id: "codex", primary: { used_percent: 0 },
    }],
  } as StatusReport;
  state = reduce(state, { type: "event", event: currentStatus });
  assert.equal(state.runtimes[sid].statusRequestId, null);
  assert.equal(state.runtimes[sid].statusReport?.rate_limits[0]?.primary?.used_percent, 0,
    "the matching status response installs and completes the request");

  const resetStatus = {
    ...currentStatus,
    request_id: "reset-status",
    reset_credits: {
      available_count: 2,
      credits: [{
        id: "credit/one",
        granted_at: 1_700_000_000,
        expires_at: 1_800_000_000,
        reset_type: "codexRateLimits" as const,
        status: "available" as const,
        title: "Launch reset",
        description: "Reset an eligible Codex limit window",
      }],
    },
  } satisfies StatusReport;
  state = reduce(state, { type: "event", event: resetStatus });
  state = reduce(state, {
    type: "begin_status_request", sid, requestId: "reset-current",
  });
  state = reduce(state, { type: "event", event: event({
    type: "rate_limit_reset_result",
    to: "browser",
    request_id: "reset-stale",
    outcome: "reset",
    credit_id: "credit/one",
  }) });
  assert.equal(state.runtimes[sid].statusRequestId, "reset-current");
  assert.equal(state.runtimes[sid].resetCreditResult, null,
    "a stale coupon result must not settle a newer click");
  state = reduce(state, { type: "event", event: event({
    type: "rate_limit_reset_result",
    to: "browser",
    request_id: "reset-current",
    outcome: "reset",
    credit_id: "credit/one",
  }) });
  assert.equal(state.runtimes[sid].statusRequestId, null);
  assert.equal(state.runtimes[sid].resetCreditResult?.outcome, "reset");
  assert.equal(state.runtimes[sid].statusReport?.reset_credits, null,
    "coupon inventory must stay hidden until the authoritative refresh arrives");
  state = reduce(state, { type: "event", event: {
    ...resetStatus,
    request_id: "reset-current",
    reset_credits: { available_count: 1, credits: null },
  } });
  assert.equal(state.runtimes[sid].statusReport?.reset_credits?.available_count, 1);

  state = reduce(state, {
    type: "begin_status_request", sid, requestId: "reset-error",
  });
  state = reduce(state, { type: "event", event: event({
    type: "error", code: "internal", message: "provider secret detail",
    request_id: "reset-error",
  }) });
  assert.equal(state.runtimes[sid].statusRequestId, null);
  assert.equal(state.runtimes[sid].resetCreditResult, null);
  assert.equal(state.runtimes[sid].statusError,
    "操作未完成，请稍后重试。");
  assert.equal(state.runtimes[sid].statusReport?.reset_credits, null,
    "an ambiguous status operation must hide stale coupon inventory");

  const claudeSid = "claude-rate-session";
  let claudeState = {
    ...initialState,
    focusedSid: claudeSid,
    runtimes: { [claudeSid]: createRuntime() },
  };
  for (const update of [{
    limit_id: "claude", name: "Claude", primary: {
      used_percent: 35, resets_at: 1_800_000_000,
      window_duration_mins: 300,
    },
  }, {
    limit_id: "claude", name: "Claude", secondary: {
      used_percent: 70, resets_at: 1_800_500_000,
      window_duration_mins: 10_080,
    },
  }, {
    limit_id: "claude-seven-day-opus", name: "Opus", primary: {
      used_percent: 80, resets_at: 1_800_500_000,
      window_duration_mins: 10_080,
    },
  }]) {
    claudeState = reduce(claudeState, { type: "event", event: event({
      type: "rate_limit_update", sid: claudeSid,
      plan_type: null, reached_type: null,
      primary: null, secondary: null, ...update,
    }) });
  }
  assert.equal(claudeState.runtimes[claudeSid].statusReport, null,
    "Claude quota must not fabricate a Codex StatusReport");
  assert.equal(claudeState.runtimes[claudeSid].rateLimits.length, 2);
  const claudeQuotas = quotaWindowsForLimits(
    claudeState.runtimes[claudeSid].rateLimits, "claude",
  );
  assert.equal(remainingPercent(claudeQuotas.fiveHour), 65);
  assert.equal(remainingPercent(claudeQuotas.weekly), 30);
  assert.equal(activeRateLimits([{
    limit_id: "claude", primary: {
      used_percent: 99, resets_at: 999, window_duration_mins: 300,
    },
  }], 1_000).length, 0,
  "elapsed SDK windows must disappear without waiting for another event");

  const unifiedReset = Math.floor(Date.now() / 1000) + 3_600;
  for (const rejected of [false, true]) {
    const unifiedState = reduce({
      ...initialState, focusedSid: claudeSid,
      runtimes: { [claudeSid]: createRuntime() },
    }, { type: "event", event: event({
      type: "rate_limit_update", sid: claudeSid,
      limit_id: "claude", name: "Claude",
      reached_type: rejected ? "five_hour" : "",
      primary: { used_percent: rejected ? 100 : 1,
        resets_at: unifiedReset, window_duration_mins: 300 },
      secondary: { used_percent: 0,
        resets_at: unifiedReset + 86_400, window_duration_mins: 10_080 },
    }) });
    const unifiedLimits = unifiedState.runtimes[claudeSid].rateLimits;
    assert.equal(unifiedLimits[0].rate_limit_reached_type, rejected ? "five_hour" : "");
    const unifiedHtml = renderToStaticMarkup(createElement(UsageMeter, {
      engine: "claude", open: true, rateLimits: unifiedLimits,
      onToggle: () => {}, onRefresh: () => {}, onOpenStatus: () => {},
    }));
    assert.ok(unifiedHtml.includes(`剩余 ${rejected ? 0 : 99}%`));
    assert.ok(unifiedHtml.includes("剩余 100%"),
      "zero utilization in a unified weekly window must remain visible");
  }

  const officialDiagnostic = event({
    type: "notice", notice_id: "codex-notice-private-diagnostic",
    severity: "warning", category: "runtime",
    title: "Codex runtime warning",
    message: "provider crash at /private/token; see wrapper logs",
    detail: "Traceback: secret",
  }) as Notice;
  const officialConversationMarkup = renderToStaticMarkup(createElement(
    NoticeStack, { notices: [officialDiagnostic], onDismiss: () => {} }));
  assert.equal(officialConversationMarkup, "",
    "official app-server diagnostics must not interrupt the transcript");
  const safeStatusNotices = statusNotices([officialDiagnostic]);
  assert.equal(safeStatusNotices.length, 1);
  assert.doesNotMatch(safeStatusNotices.map((notice: Notice) =>
    [notice.title, notice.message, notice.detail ?? ""].join(" ")).join(" "),
    /crash|warning|wrapper|private|traceback|secret/i);
  const recognizedDiagnostic = {
    ...officialDiagnostic, notice_id: "codex-notice-diagnostic-notify",
    category: "config" as const, title: "项目通知配置被忽略",
    message: "notify 需要配置在当前账号的用户级 config.toml。",
  };
  assert.deepEqual(statusNotices([recognizedDiagnostic]), [
    { ...recognizedDiagnostic, detail: null },
  ]);

  const hiddenDiagnostic = "provider crash at /private/token; see wrapper logs";
  const stopTimeoutMessage = "停止确认超时，本轮未确认完成。";
  const stopTimeout = { code: "drain_timeout", message: hiddenDiagnostic };
  assert.equal(presentTurnProblem(stopTimeout), stopTimeoutMessage);
  assert.equal(presentCommandProblem(stopTimeout), stopTimeoutMessage);
  for (const message of [stopTimeoutMessage, "停止操作未及时完成，会话正在恢复。"]) {
    assert.equal(presentHistoricalTurnProblem(message), stopTimeoutMessage,
      "stop timeouts must survive live-to-history presentation and old caches");
    assert.equal(presentTurnOutcome("failed", message), "停止确认超时");
  }
  const stopSid = "claude-stop-timeout";
  const stopping = { ...initialState, focusedSid: stopSid,
    sessions: [{ session_id: stopSid, engine: "claude", space: "code" }],
    runtimes: { [stopSid]: { ...createRuntime(), state: "interrupting",
      turns: [{ id: "stop-message", prompt: "inspect", blocks: [], done: false }],
    } },
  };
  const timedOut = reduce(stopping, { type: "event", event: event({
    type: "error", sid: stopSid, msg_id: "stop-message", ...stopTimeout,
  }) });
  const failedStop = timedOut.runtimes[stopSid].turns[0];
  assert.equal(failedStop.done, true);
  assert.equal(failedStop.error, stopTimeoutMessage);
  assert.notEqual(failedStop.interrupted, true,
    "a stop timeout cannot invent a confirmed native interruption");
  const { default: TurnProblem } = await harness.ssrLoadModule("/src/components/TurnProblem.tsx");
  const stopMarkup = renderToStaticMarkup(createElement(TurnProblem, {
    message: failedStop.error, continuing: false,
  }));
  assert.match(stopMarkup, /停止确认超时，本轮未确认完成/);
  assert.doesNotMatch(stopMarkup, /该轮未正常结束|正在恢复|private|crash/);
  const confirmedStop = reduce(stopping, { type: "event", event: event({
    type: "turn_end", sid: stopSid, turn_id: "stop-message",
    result: { subtype: "error_during_execution", is_error: true, duration_ms: 1 },
  }) }).runtimes[stopSid].turns[0];
  assert.equal(confirmedStop.interrupted, true);
  assert.equal(confirmedStop.error, undefined);
  assert.equal(presentTurnOutcome("interrupted"), "已打断");
  const quotaFailure = "本轮使用的 Codex 账号额度已用完。可切换账号、补充额度，或等待恢复后重试。";
  const quotaRetry = quotaFailure + "官方提示可于 2026-09-15 09:24（设备当地时间）重试。";
  const policyFailure = "上游模型因安全策略拒绝了本次请求（cyber_policy）。"
    + "这不是本地权限或网络错误；请核实并说明任务背景与授权范围，"
    + "若属误判请向服务提供方反馈。";
  assert.equal(presentTurnProblem({ code: "cc_crash", message: policyFailure }),
    policyFailure);
  assert.equal(presentHistoricalTurnProblem(policyFailure), policyFailure);
  for (const message of [policyFailure + " secret-token", "cyber_policy private diagnostic"]) {
    assert.equal(presentTurnProblem({ code: "cc_crash", message }),
      "本次回复未完成，请重试。");
    assert.equal(presentHistoricalTurnProblem(message), null);
  }
  assert.equal(presentTurnProblem({ code: "cc_crash", message: hiddenDiagnostic }),
    "本次回复未完成，请重试。");
  for (const safeMessage of [
    "网络异常，连接失败，请重新尝试。",
    "网络连接异常，请检查网络后重试。",
    "模型服务认证已失效或当前账号无权限，请检查当前服务的凭据或账号权限后重试。",
    "请求过于频繁或当前额度受限，请稍后重试。",
    "请求超时，请重新尝试。",
    "Codex 上游服务暂时不可用，请稍后重试。",
    "当前模型繁忙，请稍后重试或切换模型。",
    "Codex 无法读取音频，可能来自历史录屏。请更换附件，或在新会话中继续。",
    quotaFailure,
    quotaRetry,
  ]) {
    assert.equal(
      presentTurnProblem({ code: "cc_crash", message: safeMessage }),
      safeMessage,
    );
    assert.equal(presentHistoricalTurnProblem(safeMessage), safeMessage);
  }
  assert.equal(presentTurnOutcome("failed", quotaRetry), "账号额度已用完");
  const audioFailure = "Codex 无法读取音频，可能来自历史录屏。请更换附件，或在新会话中继续。";
  assert.equal(presentTurnOutcome("failed", audioFailure), "音频读取失败");
  assert.equal(presentHistoricalTurnProblem(audioFailure + " private detail"), null);
  assert.equal(presentTurnOutcome("interrupted", quotaRetry), "已打断");
  for (const unsafe of [
    quotaRetry + " PRIVATE_SECRET",
    quotaFailure + "官方提示可于 2026-02-30 09:24（设备当地时间）重试。",
    quotaFailure + "官方提示可于 2026-09-15 25:24（设备当地时间）重试。",
    quotaFailure + "官方提示可于 0000-09-15 09:24（设备当地时间）重试。",
  ]) {
    assert.equal(presentTurnProblem({ code: "cc_crash", message: unsafe }), "本次回复未完成，请重试。");
    assert.equal(presentHistoricalTurnProblem(unsafe), null);
  }
  assert.equal(presentCommandProblem({ code: "internal", message: hiddenDiagnostic }),
    "操作未完成，请稍后重试。");
  assert.equal(presentCommandProblem({ code: "dsh_session/migration-required", message: hiddenDiagnostic }),
    "此旧版 DSH 会话需要先在官方客户端打开并完成格式升级；也可以新建会话。");
  for (const [raw, expected, heading] of [
    ["Codex 已自动更新，当前回合在更新时中断；为避免重复执行工具，"
      + "本次任务未自动重试。请确认已有结果后重新发送。",
    "Codex 自动更新时连接中断，本轮未确认完成。请检查已有结果后继续。",
    "Codex 自动升级，本轮中断"],
    ["Codex 共享通道意外断开；为避免重复执行工具，本次任务未自动重试。"
      + "请确认已有结果后重新发送。",
    "与 Codex 的连接中断，本轮未确认完成。请检查已有结果后继续。",
    "连接中断，回复未完成"],
  ]) {
    assert.equal(presentTurnProblem({ code: "cc_crash", message: raw }), expected);
    assert.equal(presentHistoricalTurnProblem(raw), expected);
    assert.equal(presentHistoricalTurnProblem(expected), expected,
      "a cached transport cause must survive the history presentation pass");
    for (const message of [raw, expected]) {
      for (const outcome of ["failed", "interrupted"] as const) {
        assert.equal(presentTurnOutcome(outcome, message), heading);
      }
      const cached = { id: "transport-message", forkPointId: "transport-native",
        prompt: "work", blocks: [], done: true, error: message };
      const native = { id: "transport-message", forkPointId: "transport-native",
        prompt: "work", blocks: [], done: true, interrupted: true };
      const restored = mergeInitialHistory([native], [cached], {}, true)[0];
      assert.equal(restored.interrupted, true);
      assert.equal(restored.error, message,
        "an authoritative interrupted outcome must retain its observed transport cause");
      const hydrated = restoreCachedTurnDetails([native], [cached], "idle")[0];
      assert.equal(hydrated.interrupted, true);
      assert.equal(hydrated.error, message,
        "a cache arriving after native history must restore the same observed cause");
      assert.equal(restoreCachedTurnDetails([{ ...native, forkPointId: "another-native" }], [cached], "idle")[0].error,
        undefined, "late cache cannot transfer the cause to another task");
      assert.equal(restoreCachedTurnDetails([{ ...native, interrupted: false }], [cached], "idle")[0].error,
        undefined, "late cache cannot change a successful outcome");
      assert.equal(mergeInitialHistory([{ ...native, interrupted: false }], [cached], {}, true)[0].error,
        undefined, "a successful native terminal clears the earlier transport failure");
      assert.equal(mergeInitialHistory([{ ...native, forkPointId: "another-native" }], [cached], {}, true)[0].error,
        undefined, "a different native task cannot inherit an upgrade cause via a visible alias");
      assert.equal(mergeInitialHistory([{ ...native, forkPointId: undefined }], [cached], {}, true)[0].error,
        undefined, "without exact native identity, an interrupted row cannot infer an upgrade");
      for (const cacheFirst of [true, false]) {
        const recoverySid = "transport-history-refresh";
        let recovered = { ...initialState, focusedSid: recoverySid,
          sessions: [{ session_id: recoverySid, engine: "codex", space: "code" }],
          runtimes: { [recoverySid]: createRuntime() } };
        const cache = { type: "hydrate_cache", sid: recoverySid,
          turns: [cached], revision: "transport-r1", generation: "transport-g1" };
        const refresh = () => {
          recovered = reduce(recovered, { type: "event", event: event({
            type: "history", sid: recoverySid, session_id: recoverySid,
            revision: "transport-r1", generation: "transport-g1",
            events: [], turns: [native], detail: "summary", has_more: false,
            in_progress: false, authoritative: true,
          }) });
        };
        if (cacheFirst) recovered = reduce(recovered, cache);
        refresh();
        if (!cacheFirst) recovered = reduce(recovered, cache);
        refresh();
        refresh();
        assert.equal(recovered.runtimes[recoverySid].turns[0].error, message,
          "repeated native refreshes must preserve a cause regardless of cache/history arrival order");
      }
    }
  }
  assert.equal(presentTurnOutcome("interrupted"), "已打断");
  assert.equal(presentTurnOutcome("interrupted", "Codex updated; private diagnostic"), "已打断");
  assert.equal(presentTurnOutcome("failed", hiddenDiagnostic), "回复未完成");
  assert.equal(presentCommandProblem({ code: "steer_outcome_unknown", message: hiddenDiagnostic }),
    "引导已发出，尚未确认是否生效。请先查看后续结果。");
  assert.equal(presentCommandProblem({ code: "not_steerable", message: "当前没有可引导的 Codex 任务" }),
    "当前没有可引导的任务，本次未发送。请在会话空闲后重试。");
  assert.equal(presentCommandProblem({ code: "not_steerable", message: "Codex 任务已结束，本次引导未发送。" }),
    "当前任务已结束，本次引导未发送。请重试以开始新一轮对话。");
  for (const stage of ["自动压缩", "Review", "当前阶段"]) {
    const message = `Codex ${stage}不支持引导，或任务已经切换；本次未发送。`;
    assert.equal(presentCommandProblem({ code: "not_steerable", message }), message);
  }
  assert.equal(presentCommandProblem({ code: "not_steerable", message: hiddenDiagnostic }),
    "本次引导未发送，请稍后重试。", "only authored rejection reasons reach the dialog");
  assert.doesNotMatch(
    presentCommandProblem({ code: "protocol", message: hiddenDiagnostic }),
    /crash|wrapper|private|protocol/i);
  assert.equal(presentHistoricalTurnProblem("error"), null);
  assert.equal(presentHistoricalTurnProblem(
    "当前模型繁忙，请稍后重试或切换模型。", true), "当前模型繁忙，这次请求未完成。");
  assert.equal(
    presentHistoricalTurnProblem(
      "provider crash at /private/token; Authorization: Bearer secret",
    ),
    null,
  );
  assert.equal(
    presentHistoricalTurnProblem("网络连接异常，请检查网络后重试。"),
    "网络连接异常，请检查网络后重试。",
  );
  assert.equal(
    presentHistoricalTurnProblem(
      "Codex 登录已失效或当前账号无权限，请重新登录后重试。",
    ),
    "模型服务认证已失效或当前账号无权限，请检查当前服务的凭据或账号权限后重试。",
    "a cached pre-upgrade auth failure is migrated to provider-neutral copy",
  );

  const markup = renderToStaticMarkup(createElement(NoticeStack, {
    notices: state.runtimes[sid].notices,
    onDismiss: () => {},
  }));
  assert.match(markup, /notice-stack/);
  assert.equal((markup.match(/notice-dismiss/g) ?? []).length,
    state.runtimes[sid].notices.length);
  assert.doesNotMatch(markup, /\bwarning\b|crash|traceback/i,
    "conversation notices must use product copy instead of diagnostics");

  const statusMarkup = renderToStaticMarkup(createElement(StatusSheet, {
    open: true, report, notices: [officialDiagnostic], error: null,
    onClose: () => {}, onRefresh: () => {}, onDismissNotice: () => {},
  }));
  assert.match(statusMarkup, /需要关注/);
  assert.match(statusMarkup, /运行状态/);
  assert.match(statusMarkup, /剩余 60%/);
  assert.match(statusMarkup, /5 小时窗口/);
  assert.match(statusMarkup, /width:60%/);
  assert.doesNotMatch(statusMarkup, /40% 已用/);
  assert.doesNotMatch(statusMarkup,
    /crash|warning|wrapper|private|traceback|secret|rate_limit_reached/i,
    "the status sheet must not expose provider diagnostics or raw enums");

  const quotaReport = {
    ...report,
    account: {
      auth_type: "chatgpt", plan_type: "plus", requires_openai_auth: true,
    },
    rate_limits: [{
      limit_id: "codex", limit_name: "Codex", plan_type: "plus",
      primary: {
        used_percent: 40, resets_at: 1_800_000_000,
        window_duration_mins: 300,
      },
      secondary: {
        used_percent: 75, resets_at: 1_800_500_000,
        window_duration_mins: 10_080,
      },
    }],
  } satisfies StatusReport;
  const quotas = accountQuotaWindows(quotaReport);
  assert.equal(remainingPercent(quotas.fiveHour), 60);
  assert.equal(remainingPercent(quotas.weekly), 25);
  // The monthly cycle is explicit, not inferred from an arbitrary duration.
  // Exercise every supported combination without filling absent windows.
  for (let mask = 1; mask < 8; mask++) {
    const rate = { limit_id: "claude",
      primary: mask & 1 ? { used_percent: 28, resets_at: 1_900_000_000,
        window_duration_mins: 300 } : null,
      secondary: mask & 2 ? { used_percent: 42, resets_at: 1_901_000_000,
        window_duration_mins: 10_080 } : null,
      monthly: mask & 4 ? { used_percent: 16, resets_at: 1_902_000_000 } : null,
    };
    const monthlyReport: StatusReport = { ...quotaReport, account: null,
      rate_limits: [rate], quota_query_state: "enabled" };
    const rows = quotaWindowsForLimits([rate], "claude");
    assert.equal(rows.monthly, rate.monthly);
    const html = renderToStaticMarkup(createElement(UsageMeter, {
      engine: "claude", open: true, report: monthlyReport, onToggle: () => {},
    }));
    for (const [bit, label, percent] of [[1, "5 小时额度", 72],
      [2, "每周额度", 58], [4, "每月额度", 84]] as const) {
      assert.equal(html.includes(label), !!(mask & bit));
      assert.equal(html.includes(`剩余 ${percent}%`), !!(mask & bit));
    }
    assert.equal((html.match(/class="usage-meter-line"/g) ?? []).length,
      [1, 2, 4].filter(bit => mask & bit).length);
    assert.doesNotMatch(html, /总额度|30 天|43200|Kimi|GLM/);
  }
  const monthlyOnly = [{ limit_id: "claude", monthly: { used_percent: 0, resets_at: 2000 } }];
  assert.equal(nextRateLimitReset(monthlyOnly, 1000), 2000);
  assert.equal(activeRateLimits(monthlyOnly, 1000).length, 1);
  assert.equal(activeRateLimits(monthlyOnly, 2000).length, 0);
  assert.equal(quotaWindowsForLimits([
    { limit_id: "claude", primary: { used_percent: 28, window_duration_mins: 300 } },
    { limit_id: "other-account", monthly: { used_percent: 99 } },
  ], "claude").monthly, null, "monthly quota must not cross account buckets");
  for (const [queryState, note] of [
    ["disabled", "主动查询已关闭"], ["unconfigured", "未配置额度查询来源"],
    ["enabled", "主动查询已开启"],
  ] as const) {
    const html = renderToStaticMarkup(createElement(UsageMeter, {
      engine: "claude", open: true, onToggle: () => {},
      report: { ...quotaReport, quota_query_state: queryState,
        rate_limits: [{ limit_id: "claude", monthly: { used_percent: 16 } }] },
    }));
    assert.match(html, new RegExp(note));
    assert.match(html, /剩余 84%/);
    assert.doesNotMatch(html, /刷新失败/);
  }
  let monthState = { ...initialState, focusedSid: claudeSid,
    runtimes: { [claudeSid]: createRuntime() } };
  monthState = reduce(monthState, { type: "event", event: event({
    type: "rate_limit_update", sid: claudeSid, limit_id: "claude",
    monthly: { used_percent: 16, resets_at: 1_902_000_000 },
  }) });
  monthState = reduce(monthState, { type: "event", event: event({
    type: "rate_limit_update", sid: claudeSid, limit_id: "claude",
    primary: { used_percent: 28, window_duration_mins: 300 },
  }) });
  assert.equal(monthState.runtimes[claudeSid].rateLimits[0].monthly.used_percent, 16,
    "native 5-hour updates must preserve a helper's monthly observation");
  monthState = reduce(monthState, { type: "event", event: event({
    ...quotaReport, type: "status_report", sid: claudeSid,
    rate_limits: [{ limit_id: "claude", primary: { used_percent: 28,
      window_duration_mins: 300 }, monthly: null }],
  }) });
  assert.equal(monthState.runtimes[claudeSid].rateLimits[0].monthly, null,
    "an authoritative refresh can clear the month without stale rows");
  assert.equal(quotaTone(51), "good");
  assert.equal(quotaTone(50), "warn");
  assert.equal(quotaTone(21), "warn");
  assert.equal(quotaTone(20), "critical");
  assert.equal(quotaWindowLabel(300), "5 小时窗口");
  assert.equal(quotaWindowLabel(10_080), "一周窗口");
  assert.equal(quotaWindowLabel(1_440), "1440 分钟窗口");
  const separateQuotaLimits = accountQuotaWindows({
    ...quotaReport,
    rate_limits: [{
      limit_id: null, primary: {
        used_percent: 10, resets_at: 1_800_000_000,
        window_duration_mins: 300,
      }, secondary: null,
    }, {
      limit_id: null, primary: null, secondary: {
        used_percent: 90, resets_at: 1_800_500_000,
        window_duration_mins: 10_080,
      },
    }],
  });
  assert.equal(separateQuotaLimits.limit?.limit_id, null);
  assert.equal(remainingPercent(separateQuotaLimits.fiveHour), 90);
  assert.equal(separateQuotaLimits.weekly, null,
    "weekly quota from a different limit must not be combined");
  const pairedQuotaLimit = accountQuotaWindows({
    ...quotaReport,
    rate_limits: [{
      limit_id: null, primary: {
        used_percent: 10, resets_at: 1_800_000_000,
        window_duration_mins: 300,
      }, secondary: null,
    }, {
      limit_id: null, primary: {
        used_percent: 40, resets_at: 1_800_000_000,
        window_duration_mins: 300,
      }, secondary: {
        used_percent: 75, resets_at: 1_800_500_000,
        window_duration_mins: 10_080,
      },
    }],
  });
  assert.equal(pairedQuotaLimit.limit?.limit_id, null,
    "a complete quota pair takes precedence over an earlier partial limit");
  assert.equal(remainingPercent(pairedQuotaLimit.fiveHour), 60);
  assert.equal(remainingPercent(pairedQuotaLimit.weekly), 25);
  const competingQuotaBuckets = [{
    limit_id: "codex_bengalfox", limit_name: "GPT-5.3-Codex-Spark",
    plan_type: "pro", primary: {
      used_percent: 0, resets_at: 1_800_500_000,
      window_duration_mins: 10_080,
    }, secondary: null,
  }, {
    limit_id: "codex", limit_name: null, plan_type: "pro",
    primary: {
      used_percent: 2, resets_at: 1_800_500_000,
      window_duration_mins: 10_080,
    }, secondary: null,
  }];
  for (const rateLimits of [
    competingQuotaBuckets,
    [...competingQuotaBuckets].reverse(),
  ]) {
    const accountQuota = accountQuotaWindows({
      ...quotaReport, rate_limits: rateLimits,
    });
    assert.equal(accountQuota.limit?.limit_id, "codex",
      "model-specific bucket ordering must not replace the account quota");
    assert.equal(remainingPercent(accountQuota.weekly), 98,
      "cached updates and explicit reads must show the same account quota");
  }
  const completeStatusMarkup = renderToStaticMarkup(createElement(StatusSheet, {
    open: true,
    report: { ...quotaReport, rate_limits: competingQuotaBuckets },
    notices: [],
    error: null,
    onClose: () => {},
    onRefresh: () => {},
  }));
  assert.match(completeStatusMarkup, /GPT-5.3-Codex-Spark/,
    "complete status must render every model-specific bucket returned upstream");
  assert.match(completeStatusMarkup, /剩余 100%/);
  assert.match(completeStatusMarkup, /剩余 98%/);
  assert.match(completeStatusMarkup, /一周窗口/);
  assert.doesNotMatch(completeStatusMarkup, /10080 分钟窗口|% 已用/);
  const specializedQuotaOnly = accountQuotaWindows({
    ...quotaReport, rate_limits: [competingQuotaBuckets[0]],
  });
  assert.equal(specializedQuotaOnly.limit, null,
    "a model-specific quota must not masquerade as the account quota");
  assert.equal(specializedQuotaOnly.weekly, null);
  const freeQuotaReport = {
    ...quotaReport,
    account: {
      auth_type: "chatgpt", plan_type: "pro", requires_openai_auth: true,
    },
    rate_limits: [{
      limit_id: "codex", limit_name: "codex", plan_type: "free",
      primary: {
        used_percent: 11, resets_at: 1_800_500_000,
        window_duration_mins: 43_200,
      },
      secondary: null,
    }],
  } satisfies StatusReport;
  const freeQuota = accountQuotaWindows(freeQuotaReport);
  assert.equal(freeQuota.limit?.limit_id, "codex",
    "the authoritative account bucket must survive non-Plus window shapes");
  assert.equal(remainingPercent(freeQuota.overall), 89);
  assert.equal(freeQuota.fiveHour, null);
  assert.equal(freeQuota.weekly, null);
  const freeStatusMarkup = renderToStaticMarkup(createElement(StatusSheet, {
    open: true, report: freeQuotaReport, onClose: () => {}, onRefresh: () => {},
  }));
  assert.match(freeStatusMarkup, /订阅计划<\/span><b class="">Free<\/b>/);
  const unknownWindows = accountQuotaWindows({
    ...quotaReport,
    rate_limits: [{
      limit_id: "other", limit_name: "Other", plan_type: "plus",
      primary: {
        used_percent: 10, resets_at: null, window_duration_mins: null,
      },
      secondary: {
        used_percent: 20, resets_at: null, window_duration_mins: 1_440,
      },
    }],
  });
  assert.equal(unknownWindows.fiveHour, null,
    "unknown windows must not be relabeled as five-hour quota");
  assert.equal(unknownWindows.weekly, null,
    "unknown windows must not be relabeled as weekly quota");
  const usageMarkup = renderToStaticMarkup(createElement(UsageMeter, {
    open: true,
    report: quotaReport,
    error: null,
    loading: false,
    onToggle: () => {},
    onRefresh: () => {},
    onOpenStatus: () => {},
  }));
  assert.match(usageMarkup, /5 小时额度/);
  assert.match(usageMarkup, /每周额度/);
  assert.match(usageMarkup, /剩余 60%/);
  assert.match(usageMarkup, /剩余 25%/);
  assert.match(usageMarkup, /width:60%/);
  assert.match(usageMarkup, /width:25%/);
  assert.doesNotMatch(usageMarkup, /used_percent|rate_limit_reached/i);
  assert.match(usageMarkup, /aria-haspopup="true"/);
  assert.doesNotMatch(usageMarkup, /role="dialog"/);
  const resetStatusMarkup = renderToStaticMarkup(createElement(StatusSheet, {
    open: true,
    report: { ...quotaReport, reset_credits: resetStatus.reset_credits },
    notices: [],
    error: null,
    resetCreditLoading: false,
    resetCreditDisabled: false,
    resetCreditResult: null,
    onClose: () => {},
    onRefresh: () => {},
    onConsumeResetCredit: () => true,
  }));
  assert.match(resetStatusMarkup, /重置券/);
  assert.match(resetStatusMarkup, /<b>2<\/b> 张可用/);
  assert.match(resetStatusMarkup, /Launch reset/);
  assert.match(resetStatusMarkup, /Reset an eligible Codex limit window/);
  assert.match(resetStatusMarkup, /使用下一张/,
    "a capped detail list must retain the backend-selects-next action");
  assert.doesNotMatch(resetStatusMarkup, /SECRET|paidCredits|balance/);
  const localizedCredit = {
    ...resetStatus.reset_credits.credits[0],
    title: "Full reset",
    description: "Thanks for using Codex! You've been granted one free rate limit reset.",
  };
  const originalCredit = JSON.stringify(localizedCredit);
  assert.deepEqual(resetCreditPresentation(localizedCredit), {
    title: "完整额度重置券",
    description: "感谢使用 Codex！你已获赠一次免费的额度重置机会。",
  });
  const confirmation = resetCreditConfirmation(localizedCredit);
  assert.match(confirmation, /确定使用完整额度重置券吗/);
  assert.match(confirmation, /感谢使用 Codex！你已获赠一次免费的额度重置机会。/);
  assert.match(confirmation, /消耗一张重置券，并重置当前符合条件的额度窗口/);
  assert.doesNotMatch(confirmation, /Full reset|Thanks for using|You've been granted/);
  assert.deepEqual(resetCreditPresentation(), {
    title: "Codex 额度重置券", description: "",
  });
  assert.match(resetCreditConfirmation(), /确定使用一张 Codex 额度重置券吗/);
  assert.deepEqual(resetCreditPresentation({ title: " ", description: null }), {
    title: "Codex 额度重置券", description: "",
  });
  for (const copy of [
    { title: "中文券名", description: "仅用于符合条件的窗口。" },
    { title: "Future credit", description: "Only resets the weekly window." },
    { title: "constructor", description: "__proto__" },
  ]) {
    assert.deepEqual(resetCreditPresentation(copy), copy,
      "Chinese copy and unknown upstream conditions must not be overwritten");
  }
  const localizedMarkup = renderToStaticMarkup(createElement(StatusSheet, {
    open: true,
    report: { ...quotaReport, reset_credits: {
      available_count: 1, credits: [localizedCredit],
    } },
    onClose: () => {}, onRefresh: () => {}, onConsumeResetCredit: () => true,
  }));
  assert.match(localizedMarkup, /<b>完整额度重置券<\/b>/);
  assert.match(localizedMarkup, /感谢使用 Codex！你已获赠一次免费的额度重置机会。/);
  assert.match(localizedMarkup, /到期/);
  assert.match(localizedMarkup, />使用<\/button>/);
  assert.doesNotMatch(localizedMarkup, /Full reset|Thanks for using|You've been granted/);
  assert.equal(JSON.stringify(localizedCredit), originalCredit,
    "localization must not mutate upstream coupon data or its redemption id");
  const claudeUsageMarkup = renderToStaticMarkup(createElement(UsageMeter, {
    engine: "claude",
    open: true,
    report: null,
    rateLimits: claudeState.runtimes[claudeSid].rateLimits,
    error: null,
    loading: false,
    onToggle: () => {},
    onRefresh: () => {},
  }));
  assert.match(claudeUsageMarkup, /5 小时额度/);
  assert.match(claudeUsageMarkup, /每周额度/);
  const claudeFableMarkup = renderToStaticMarkup(createElement(UsageMeter, {
    engine: "claude",
    open: true,
    report: null,
    rateLimits: [
      { limit_id: "claude", plan_type: "Ultra" },
      { limit_id: "claude-seven-day-fable", limit_name: "Fable", primary: {
        used_percent: 15, resets_at: 1_900_000_000, window_duration_mins: 10_080,
      } },
    ],
    onToggle: () => {},
  }));
  assert.match(claudeFableMarkup, /<em>Ultra<\/em>/);
  assert.match(claudeFableMarkup, /Fable 专项周额度/);
  assert.match(claudeFableMarkup, /剩余 85%/);
  assert.match(claudeUsageMarkup, /Opus 专项周额度/);
  assert.match(claudeUsageMarkup, /剩余 65%/);
  assert.match(claudeUsageMarkup, /剩余 30%/);
  assert.match(claudeUsageMarkup, /剩余 20%/);
  assert.match(claudeUsageMarkup, /来自当前 Claude 账户/);
  assert.match(claudeUsageMarkup, />刷新</);
  assert.doesNotMatch(claudeUsageMarkup, /完整状态/);
  for (const failure of [null, "usage request failed", "usage helper unavailable"]) {
    const report = { ...quotaReport, account: null,
      rate_limits: claudeState.runtimes[claudeSid].rateLimits,
      component_errors: failure ? [`rate_limits: ${failure}`] : [] };
    const markup = renderToStaticMarkup(createElement(UsageMeter, {
      engine: "claude", open: true, report,
      onToggle: () => {}, onRefresh: () => {},
    }));
    assert.match(markup, /剩余 65%/);
    if (failure) assert.match(markup, /当前显示上次同步数据/);
    else assert.doesNotMatch(markup, /刷新失败|暂不支持/);
    const empty = renderToStaticMarkup(createElement(UsageMeter, {
      engine: "claude", open: true, report: { ...report, rate_limits: [] },
      onToggle: () => {}, onRefresh: () => {},
    }));
    assert.doesNotMatch(empty, /剩余 0%|已用尽|先发送/);
    assert.match(empty, failure === "usage helper unavailable" ? /未配置主动额度查询/
      : failure ? /额度刷新失败/ : /额度尚未同步/);
  }
  const compactUsageMarkup = renderToStaticMarkup(createElement(UsageMeter, {
    open: false,
    report: quotaReport,
    error: null,
    loading: false,
    onToggle: () => {},
    onRefresh: () => {},
  }));
  assert.doesNotMatch(compactUsageMarkup, /<small>60%<\/small>|<small>25%<\/small>/,
    "the compact meter must keep percentages accessible but visually hidden");
  const failedUsageMarkup = renderToStaticMarkup(createElement(UsageMeter, {
    open: true,
    report: quotaReport,
    error: "账户额度暂不可用",
    loading: false,
    onToggle: () => {},
    onRefresh: () => {},
  }));
  assert.match(failedUsageMarkup, /账户额度暂不可用/);
  assert.doesNotMatch(failedUsageMarkup, /剩余 60%|剩余 25%|width:60%|width:25%/,
    "a failed account-switch refresh must quarantine the previous report");
  const authenticatedWithoutQuotaMarkup = renderToStaticMarkup(
    createElement(UsageMeter, {
      open: true,
      report: {
        ...quotaReport,
        account: {
          auth_type: "chatgpt",
          plan_type: "free",
          requires_openai_auth: true,
        },
        rate_limits: [],
      },
      error: null,
      loading: false,
      onToggle: () => {},
      onRefresh: () => {},
    }),
  );
  assert.match(
    authenticatedWithoutQuotaMarkup,
    /账户已登录；本次额度读取失败，请刷新重试。/,
  );
  assert.doesNotMatch(
    authenticatedWithoutQuotaMarkup,
    /暂未提供账户额度/,
    "an authenticated account must not be presented as missing",
  );
  const freeUsageMarkup = renderToStaticMarkup(createElement(UsageMeter, {
    open: true,
    report: freeQuotaReport,
    error: null,
    loading: false,
    onToggle: () => {},
    onRefresh: () => {},
    onOpenStatus: () => {},
  }));
  assert.match(freeUsageMarkup, /Codex 总额度/);
  assert.match(freeUsageMarkup, /<em>Free<\/em>/);
  assert.match(freeUsageMarkup, /剩余 89%/);
  assert.match(freeUsageMarkup, /43200 分钟窗口/);
  assert.doesNotMatch(
    freeUsageMarkup,
    /读取失败|5 小时额度|每周额度/,
    "a valid Free quota must not be rendered as a failed Plus-style pair",
  );

  assert.equal(TRANSIENT_BANNER_TTL_MS, 6_000);
  const transientBanner = renderToStaticMarkup(createElement(ReconnectBanner, {
    banner: "详细过程已过期，请刷新会话后重试",
    replaying: false,
    truncated: false,
    busy: false,
    onDismiss: () => {},
  }));
  assert.match(transientBanner, /banner-dismiss/);
  assert.match(transientBanner, /关闭提示/);
  const connectionBanner = renderToStaticMarkup(createElement(ReconnectBanner, {
    banner: "machine offline — waiting for reconnect",
    replaying: false,
    truncated: false,
    busy: true,
    onDismiss: () => {},
  }));
  assert.match(connectionBanner, /banner-dismiss/,
    "every persistent banner remains explicitly dismissible");
  const reconnectBannerSource = readFileSync(resolve(
    process.cwd(), "src/components/ReconnectBanner.tsx"), "utf8");
  assert.match(reconnectBannerSource,
    /window\.setTimeout\([\s\S]*TRANSIENT_BANNER_TTL_MS/,
    "transient banners must schedule their own dismissal");
  assert.match(reconnectBannerSource, /window\.clearTimeout\(timer\)/,
    "a changed or unmounted banner must cancel its stale timer");

  const appSource = readFileSync(resolve(process.cwd(), "src/App.tsx"), "utf8");
  assert.match(appSource, /<HeaderFeedback[\s\S]*notices=\{rt\.notices\.filter\(isHeaderNotice\)\}/,
    "conversation notices must reach the compact status entry");
  assert.doesNotMatch(appSource, /<(?:ReconnectBanner|NoticeStack|DshConnectionNotice)\b/,
    "global feedback must not duplicate the status entry above the transcript");
  assert.match(appSource,
    /msg\.type === "state" && msg\.state === "idle"[\s\S]*sendGetStatusTo\(msg\.sid\)/,
    "Codex quota must refresh after the authoritative idle boundary");
  assert.match(appSource,
    /deferredStatusRefreshRef\.current\.add\(msg\.sid\)/,
    "an in-flight old-generation read must schedule an idle follow-up");
  assert.match(appSource,
    /focusedEngine !== "codex"[\s\S]*refreshStatus\(\)/,
    "focused Codex sessions must load quota without opening /status");
  assert.match(appSource, /statusReport=\{rt\.statusReport\}/);
  const statusSheetSource = readFileSync(resolve(
    process.cwd(), "src/components/StatusSheet.tsx"), "utf8");
  assert.match(statusSheetSource, /window\.confirm\(/,
    "redeeming an earned reset credit must keep an explicit user confirmation");
  assert.match(statusSheetSource, /resetLaunchRef\.current/,
    "the lazy reset-credit UI must reject double clicks before React rerenders");
  const composerSource = readFileSync(resolve(
    process.cwd(), "src/components/Composer.tsx"), "utf8");
  assert.match(composerSource, /<UsageMeter/);

  const boundary = new ErrorBoundary({ children: createElement("div") });
  boundary.state = { error: new Error(hiddenDiagnostic) };
  const boundaryMarkup = renderToStaticMarkup(boundary.render());
  assert.match(boundaryMarkup, /页面需要重新载入/);
  assert.match(boundaryMarkup, /重新载入/);
  assert.doesNotMatch(boundaryMarkup, /crash|wrapper|private|stack/i,
    "the recovery screen must not expose the render exception");
} finally {
  await harness.close();
}

console.log("notice and live rate-limit tests passed");
