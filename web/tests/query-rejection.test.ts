import assert from "node:assert/strict";
import { createServer } from "vite";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import type { PendingQuery, Turn } from "../src/reducer.ts";

const harness = await createServer({
  root: process.cwd(), appType: "custom", logLevel: "silent",
  server: { middlewareMode: true, watch: null },
});

try {
  const { presentCommandProblem, presentSidechatOpenProblem, presentTurnProblem } =
    await harness.ssrLoadModule("/src/problem-presentation.ts");
  for (const code of ["busy", "not_running", "internal", "cc_crash", "auth", "dsh_sidechat_unavailable", "unknown"]) {
    const problem = presentSidechatOpenProblem({ code, message: "private-provider-diagnostic" });
    assert.ok(problem && !problem.includes("private-provider-diagnostic"));
  }
  assert.match(presentSidechatOpenProblem({ code: "internal", message: "这个会话还没有上下文,先发一条消息再开 btw" }),
    /先在主会话发送一条消息/);
  assert.match(presentSidechatOpenProblem({ code: "busy", message: "你的侧聊已达到设备设置的上限（3 个），请关闭一个后再新建。" }),
    /已打开 3 个侧聊.*收起面板仍占名额.*关闭一个侧聊标签/);
  for (const code of ["busy", "dsh_sidechat_limit"]) {
    for (const message of ["当前主会话已达到 8 个侧聊的上限，请先关闭其中一个标签。",
      "此设备的侧聊列表已满，请在管理侧聊中关闭不用的标签。"]) {
      assert.equal(presentSidechatOpenProblem({ code, message }), message);
      assert.ok(!presentSidechatOpenProblem({ code, message: message + "SECRET" }).includes("SECRET"));
    }
  }
  assert.match(presentSidechatOpenProblem({ code: "dsh_sidechat_limit", message: "设备只允许一个会话，请调高 MAX_CONCURRENT_SESSIONS。" }),
    /至少 2/);
  for (const [code, message] of [
    ["auth", "主会话已归档，请取消归档后再打开侧聊。"],
    ["auth", "无法确认主会话的工作区归属，未打开侧聊。"],
    ["auth", "无法确认主会话的执行权限，请检查权限配置后重试。"],
    ["cc_crash", "无法恢复 Codex 主会话，请检查设备上的 Codex 服务后重试。"],
    ["bad_prompt", "无法恢复主会话的模型设置，请检查模型和账号后重试。"],
    ["internal", "主会话恢复失败，请重新打开主会话后重试。"],
    ["invalid_cwd", "主会话的工作目录不可用，请恢复目录后重试。"],
  ]) {
    assert.equal(presentSidechatOpenProblem({ code, message }), message);
    assert.notEqual(presentSidechatOpenProblem({ code: "unknown", message }), message);
    assert.ok(!presentSidechatOpenProblem({ code, message: message + "SECRET" }).includes("SECRET"));
  }
  assert.match(presentSidechatOpenProblem({ code: "busy", message: "设备的会话池已满，请关闭一个侧聊或等一个正在运行的会话结束。" }),
    /会话已满/);
  const providerMismatch = "当前模型服务商与此会话保存的服务商不同，本次未发送。"
    + "历史仍可查看；请切回原服务商继续，或使用分支功能在当前服务商下创建新会话。";
  assert.equal(presentCommandProblem({ code: "cc_crash", message: providerMismatch }), providerMismatch);
  assert.equal(presentSidechatOpenProblem({ code: "cc_crash", message: providerMismatch }), providerMismatch);
  assert.equal(presentCommandProblem({ code: "not_steerable", message: providerMismatch }), providerMismatch);
  assert.equal(presentTurnProblem({ code: "cc_crash", message: providerMismatch }), providerMismatch);
  assert.ok(!presentCommandProblem({ code: "cc_crash", message: "modelProviderMismatch SECRET" }).includes("SECRET"));
  const { initialState, createRuntime, reduce } = await harness.ssrLoadModule("/src/reducer.ts");
  const { QueuedQueryChip } = await harness.ssrLoadModule("/src/components/QueuedQueryChip.tsx");
  const sid = "claude-session";
  const original: Turn = { id: "original-task", prompt: "keep working", done: false,
    blocks: [{ kind: "text", message_id: "response", text: "working",
      channel: "commentary", done: false }] };
  const pendingQuestion = { ask_id: "question", question: "continue?", options: [] };
  const initial = {
    ...initialState, focusedSid: sid,
    runtimes: { [sid]: { ...createRuntime(), state: "running", turns: [original],
      liveOwner: { turnId: original.id, seq: 2542 }, pendingQuestion } },
  };
  const rejection = { v: 72, type: "error", sid, ts: 1790596023.95201,
    code: "busy", message: "该会话正忙,先 interrupt", msg_id: "rejected-message" };
  const images = [{ media_type: "image/png", data: "aW1hZ2U=" }];
  const files = [{ filename: "notes.txt", data: "bm90ZXM=" }];
  const sent = reduce(initial, { type: "query_sent", sid, msg_id: rejection.msg_id,
    prompt: "new instruction", images, files, ts: 1790596023950 });
  const { cacheableTurns } = await harness.ssrLoadModule("/src/cache.ts");
  const projected = (rt: typeof sent.runtimes[string]) => cacheableTurns(rt.turns, rt.acceptanceQuery);
  assert.deepEqual(projected(sent.runtimes[sid]), [original], "only the unconfirmed direct query is excluded");

  // The same event as the production replay: another browser must not acquire
  // an empty failed turn, a notice, or a different live owner from this error.
  const observer = reduce(initial, { type: "event", event: { ...rejection, seq: 2543 } });
  assert.deepEqual(observer.runtimes[sid].turns, [original]);
  assert.deepEqual(observer.runtimes[sid].liveOwner, initial.runtimes[sid].liveOwner);
  assert.equal(observer.runtimes[sid].state, "running");
  assert.equal(observer.banner, initial.banner);

  for (const error of [
    { ...rejection, seq: 2543 }, // compatibility with the old broadcast ring
    { ...rejection, request_id: "send-command", to: "sender" },
    { ...rejection, code: "not_running", request_id: "send-command", to: "sender" },
    { ...rejection, code: "bad_prompt", request_id: "send-command", to: "sender" },
    { ...rejection, code: "internal", request_id: "send-command", to: "sender" },
  ]) {
    const rejected = reduce(sent, { type: "event", event: error });
    const rt = rejected.runtimes[sid];
    assert.deepEqual(rt.turns, [original], "unaccepted optimistic row is not engine history");
    assert.equal(rt.state, "running");
    assert.deepEqual(rt.liveOwner, initial.runtimes[sid].liveOwner);
    assert.deepEqual(rt.pendingQuestion, pendingQuestion);
    assert.equal(rt.acceptancePending, null);
    assert.equal(rt.acceptanceQuery, null);
    assert.equal(rt.failedDeferred.length, 1);
    assert.equal(rt.failedDeferred[0].prompt, "new instruction");
    assert.deepEqual(rt.failedDeferred[0].images, images);
    assert.deepEqual(rt.failedDeferred[0].files, files, "keep full attachment bytes for manual retry");
    assert.equal(rt.failedDeferred[0].queueState, "failed");
    assert.match(rt.failedDeferred[0].queueError, /未发送|无法发送/);
    assert.equal(rt.queue.length, 0, "rejection must not automatically enqueue or resubmit");
    assert.equal(rt.pendingSend, null);
    const html = renderToStaticMarkup(createElement(QueuedQueryChip, {
      query: rt.failedDeferred[0], onOpen() {}, onRemove() {},
    }));
    assert.match(html, /未发送/);
    assert.match(html, /new instruction/);
    const repeated = reduce(rejected, { type: "event", event: error });
    assert.deepEqual(repeated.runtimes[sid].failedDeferred, rt.failedDeferred);
    assert.deepEqual(repeated.runtimes[sid].turns, rt.turns);
  }

  const unrelated = reduce(sent, { type: "event", event: { ...rejection, msg_id: "other-message" } });
  const maintenance = reduce(sent, { type: "event", event: {
    ...rejection, code: "update_in_progress", request_id: "send-command", to: "sender",
  } });
  assert.equal(maintenance.banner, sent.banner, "maintenance is shown in update status, not a failure banner");
  assert.equal(maintenance.runtimes[sid].failedDeferred[0].prompt, "new instruction");
  assert.deepEqual(maintenance.runtimes[sid].failedDeferred[0].images, images);
  assert.deepEqual(maintenance.runtimes[sid].failedDeferred[0].files, files);
  assert.equal(maintenance.runtimes[sid].queue.length, 0, "never resubmit a maintenance-rejected message");
  assert.equal(maintenance.runtimes[sid].acceptancePending, null);
  assert.deepEqual(unrelated.runtimes[sid].acceptanceQuery, sent.runtimes[sid].acceptanceQuery);
  const rekeyed = reduce({ ...sent, runtimes: {
    ...sent.runtimes, "real-session": createRuntime(),
  } }, { type: "event", event: {
    v: 72, type: "session_rekey", ts: 1790596024, old_key: sid, session_id: "real-session",
  } });
  const rejectedAfterRekey = reduce(rekeyed, { type: "event", event: {
    ...rejection, sid: "real-session", to: "sender", request_id: "send-command",
  } });
  assert.deepEqual(rejectedAfterRekey.runtimes["real-session"].failedDeferred[0].files, files);

  // Exact native acceptance wins over a delayed rejection, and releases the
  // private retry payload. Real execution errors must still render as failures.
  const accepted = reduce(sent, { type: "event", event: {
    v: 72, ts: 1790596024, type: "user_msg", sid,
    msg_id: rejection.msg_id, prompt: "new instruction", seq: 2543,
  } });
  assert.equal(accepted.runtimes[sid].acceptanceQuery, null);
  assert.equal(projected(accepted.runtimes[sid]).at(-1).id, rejection.msg_id, "restore real replies normally");
  const late = reduce(accepted, { type: "event", event: {
    ...rejection, request_id: "send-command", to: "sender",
  } });
  assert.deepEqual(late.runtimes[sid].turns, accepted.runtimes[sid].turns);
  assert.equal(late.runtimes[sid].failedDeferred.length, 0);
  const failed = reduce(accepted, { type: "event", event: {
    ...rejection, code: "cc_crash", message: "请求超时，请重新尝试。", seq: 2544,
  } });
  const failedTurn = failed.runtimes[sid].turns.find((t: { id: string }) => t.id === rejection.msg_id);
  assert.equal(failedTurn.done, true);
  assert.equal(failedTurn.terminalSource, "failed");
  assert.equal(failedTurn.error, "请求超时，请重新尝试。");
  const receiptFrame = (frame: object) => ({ v: 72, ts: 40, ...frame });
  for (const acknowledgmentLost of [false, true]) {
    const sid = "receipt-race";
    const nativeTurn = "native-receipt-turn";
    const messageId = "original-direct-send";
    const prompt = "Include this in your reply";
    const files = [{ filename: "context.txt", data: "file-body" }];
    let collision = reduce({
      ...initialState,
      focusedSid: sid,
      runtimes: { [sid]: { ...createRuntime(), syncReady: true } },
    }, { type: "query_sent", sid, msg_id: messageId, prompt, files, ts: 40_000 });
    for (const frame of [
      receiptFrame({ type: "turn_binding", sid, msg_id: nativeTurn, turn_id: nativeTurn, seq: 1 }),
      receiptFrame({ type: "state", sid, state: "running", msg_id: nativeTurn, seq: 2 }),
      receiptFrame({ type: "user_msg", sid, msg_id: nativeTurn, prompt: "", seq: 3 }),
      receiptFrame({ type: "process", sid, turn_id: nativeTurn, item_id: "receipt-item",
        kind: "task", phase: "end", status: "succeeded", title: "Background test", seq: 4 }),
    ]) collision = reduce(collision, { type: "event", event: frame });
    if (acknowledgmentLost) {
      collision = reduce(collision, { type: "event", event: receiptFrame({
        type: "error", sid, msg_id: messageId, code: "steer_outcome_unknown",
        message: "awaiting native confirmation",
      }) });
      const waiting = collision.runtimes[sid];
      assert.equal(waiting.acceptancePending, messageId);
      assert.equal(waiting.acceptanceKind, "steer_unknown");
      assert.deepEqual(waiting.acceptanceQuery?.files, files);
      assert.deepEqual(waiting.turns.slice(-2).map((turn: Turn) => turn.id), [nativeTurn, messageId]);
    }
    collision = reduce(collision, { type: "event", event: receiptFrame({
      type: "turn_steered", sid, msg_id: messageId, turn_id: nativeTurn, prompt,
      files: [{ filename: "context.txt" }], seq: 5,
    }) });
    const runtime = collision.runtimes[sid];
    assert.equal(runtime.acceptancePending, null);
    assert.equal(runtime.queue.length, 0);
    assert.deepEqual(runtime.turns.map((turn: Turn) => [turn.id, turn.prompt, turn.done]), [
      [nativeTurn, "", true], [messageId, prompt, false],
    ]);
    assert.equal(runtime.turns[1].liveTaskId, nativeTurn);
    assert.deepEqual(runtime.turns[1].files, [{ filename: "context.txt", data: "" }]);
    collision = reduce(collision, { type: "event", event: receiptFrame({
      type: "turn_end", sid, turn_id: nativeTurn, seq: 6,
      result: { subtype: "success", duration_ms: 15, is_error: false },
    }) });
    assert.equal(collision.runtimes[sid].turns[1].done, true);
  }

  // A rejected steer was never written to the engine. The composer is already
  // empty, so the words and attachments must stay retrievable.
  for (const concurrent of [false, true]) {
    const images = [{ media_type: "image/png", data: "aW1hZ2U=" }];
    const files = [{ filename: "notes.txt", data: "bm90ZXM=" }];
    const reject = (state: typeof initialState, msg_id: string, code = "not_steerable") =>
      reduce(state, { type: "event", event: { v: 72, type: "error", sid, ts: 50_001,
        code, message: "Claude 当前无法接收引导，本次未发送；请稍后重试或排队。", msg_id } });
    let running = {
      ...initialState, focusedSid: sid,
      runtimes: { [sid]: { ...createRuntime(), state: "running", syncReady: true } },
    };
    if (concurrent) running = reduce(running, { type: "steer_sent", concurrent, sid,
      msg_id: "earlier", prompt: "earlier input", ts: 50_000 });
    const sent = reduce(running, { type: "steer_sent", concurrent, sid, msg_id: "guide",
      prompt: "look at this too", images, files, ts: 50_000 });

    const rejected = reject(sent, "guide").runtimes[sid];
    assert.deepEqual(rejected.failedDeferred.map((query: PendingQuery) => [
      query.msg_id, query.prompt, query.images, query.files, query.queueState, query.queueKind,
    ]), [["guide", "look at this too", images, files, "failed", "queue"]]);
    assert.ok(rejected.failedDeferred[0].queueError);
    assert.ok(!rejected.turns.some((turn: Turn) => turn.id === "guide"));
    assert.equal(rejected.acceptancePending, concurrent ? "earlier" : null);
    assert.deepEqual(Object.keys(rejected.steerInputs ?? {}), concurrent ? ["earlier"] : []);

    // Not a rejection: the engine may already have the input.
    const unknown = reject(sent, "guide", "steer_outcome_unknown").runtimes[sid];
    assert.equal(unknown.failedDeferred.length, 0);

    // Accepted input is released, and another browser has nothing to restore.
    const accepted = reduce(sent, { type: "event", event: { v: 72, type: "turn_steered",
      sid, ts: 50_002, msg_id: "guide", turn_id: "native", prompt: "look at this too" } });
    assert.ok(!accepted.runtimes[sid].steerInputs?.guide);
    assert.equal(reject(accepted, "guide").runtimes[sid].failedDeferred.length, 0);
    assert.equal(reject(running, "guide").runtimes[sid].failedDeferred.length, 0);

    const video = { filename: "missing.mp4", upload_id: "a".repeat(32), size: 48, media_type: "video/mp4" };
    const withMedia = reduce(running, { type: "steer_sent", concurrent, sid, msg_id: "media",
      prompt: "inspect video", images, files: [...files, video], ts: 50_010 });
    for (const code of ["bad_prompt", "not_steerable"]) {
      const error = { type: "error", sid, msg_id: "media", request_id: "cmd-1", ts: 50_011,
        code, message: "附件上传未完成或不属于该会话，请重新选择文件。" };
      const once = reduce(withMedia, { type: "event", event: error });
      const rt = reduce(once, { type: "event", event: error }).runtimes[sid];
      assert.equal(rt.acceptancePending, concurrent ? "earlier" : null);
      assert.equal(rt.state, "running");
      assert.ok(!rt.steerInputs?.media && !rt.turns.some((turn: Turn) => turn.id === "media"));
      assert.equal(rt.failedDeferred.length, 1);
      const saved = rt.failedDeferred[0];
      assert.equal(saved.prompt, "inspect video");
      assert.deepEqual(saved.images, images);
      assert.deepEqual(saved.files, [...files, video]);
      assert.equal(saved.reselectMedia, true);
      assert.match(saved.queueError, /重新选择/);
    }
    const uncertain = reject(withMedia, "media", "steer_outcome_unknown").runtimes[sid];
    assert.ok(uncertain.steerInputs?.media);
    assert.deepEqual(uncertain.failedDeferred, []);
    assert.equal(reject(withMedia, "media").runtimes[sid].failedDeferred[0].reselectMedia, undefined);
  }

  console.log("query rejection tests passed");
} finally {
  await harness.close();
}
