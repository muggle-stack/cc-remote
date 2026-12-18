import assert from "node:assert/strict";

import {
  CommandOutbox,
  QueryAcceptanceLatch,
  planRecoveryReplay,
  queryAcceptanceDescriptor,
} from "../src/outbox.ts";
import { shouldAcceptSessionList } from "../src/session-list.ts";
import { confirmsSavedQuery, type SavedQuery } from "../src/query-recovery.ts";
import type { History } from "../src/protocol.ts";

{
  const query: SavedQuery = {
    owner: "browser", engine: "codex", space: "code", sid: "current", savedAt: 1,
    msg_id: "pending", prompt: "continue",
    baseline: { newestId: "old", generation: "g", revision: "r", buildSeq: 1, liveSeq: 1 },
  };
  const fields = { v: 104, ts: 2, sid: query.sid };
  const native = { id: "new", prompt: query.prompt, blocks: [], done: true, detailLoaded: false, detailEventCount: 0 };
  const old = { ...native, id: "old" };
  const history: History = { ...fields, type: "history", session_id: query.sid, generation: "g",
    revision: "r", newest_id: native.id, build_seq: 2, live_seq: 2,
    has_more: true, in_progress: false, events: [], turns: [old, native] };
  assert.equal(confirmsSavedQuery(query, { ...fields, type: "command_ack", cmd_id: "cmd", client_id: "page" }), false);
  assert.equal(confirmsSavedQuery(query, history), true);
  assert.equal(confirmsSavedQuery(query, history, true), false, "ambiguous pending inputs require exact aliases");
  assert.equal(confirmsSavedQuery(query, { ...fields, type: "turn_navigation", session_id: query.sid,
    request_id: "r", revision: "r", status: "archive", archive_turns: [{ ...old, clientMsgId: query.msg_id }] }), true);
  const live = new QueryAcceptanceLatch();
  live.begin(query.sid, query.msg_id, queryAcceptanceDescriptor(query.msg_id, query.prompt), query.baseline);
  assert.equal(live.acceptHistory({ ...history, turns: [old, { ...native, clientMsgId: "other" }] }), false);
  assert.equal(live.acceptHistory(history), true);
  for (const patch of [
    { session_id: "other" }, { authoritative: false }, { before: "cursor" },
    { build_seq: 1 }, { live_seq: 1 }, { newest_id: old.id }, { turns: [native] },
    { turns: [old, { ...native, clientMsgId: "another-client" }] },
    { turns: [old, { ...native, id: "intervening" }, native] },
  ]) assert.equal(confirmsSavedQuery(query, { ...history, ...patch }), false);
  assert.equal(confirmsSavedQuery({ ...query, files: [{ filename: "notes", data: "eA==" }] }, history), false);
  assert.equal(confirmsSavedQuery(query, { ...history, before: "cursor",
    turns: [{ ...old, clientMsgId: query.msg_id }] }), true);
  assert.equal(confirmsSavedQuery(query, { ...fields, type: "user_msg", msg_id: "native",
    client_msg_id: query.msg_id, prompt: query.prompt }), true);
  assert.equal(confirmsSavedQuery(query, { ...fields, type: "turn_binding",
    msg_id: query.msg_id, turn_id: "native" }), true);
  assert.equal(confirmsSavedQuery(query, { ...fields, sid: "other", type: "turn_binding",
    msg_id: query.msg_id, turn_id: "native" }), false);
}

const outbox = new CommandOutbox(2, 4096);
const first = outbox.enqueue(
  { v: 10, type: "query", prompt: "one", ts: 1 }, "client-1", "cmd-1");
const second = outbox.enqueue(
  { v: 10, type: "interrupt", ts: 2 }, "client-1", "cmd-2");
assert.equal(first.ok, true);
assert.equal(second.ok, true);
assert.equal(outbox.size, 2);
assert.deepEqual(
  outbox.pendingFrames().map((raw) => JSON.parse(raw).cmd_id),
  ["cmd-1", "cmd-2"],
);

const full = outbox.enqueue(
  { v: 10, type: "set_model", model: "x", ts: 3 }, "client-1", "cmd-3");
assert.equal(full.ok, false);
assert.equal(outbox.size, 2); // never evict an unacknowledged older command

assert.equal(outbox.ack("other-client", "cmd-1"), false);
assert.equal(outbox.ack("client-1", "missing"), false);
assert.equal(outbox.size, 2);
assert.equal(outbox.ack("client-1", "cmd-1"), true);
assert.equal(outbox.size, 1);
assert.deepEqual(
  outbox.pendingFrames().map((raw) => JSON.parse(raw).cmd_id),
  ["cmd-2"],
);

const byteBounded = new CommandOutbox(10, 8);
assert.equal(byteBounded.enqueue(
  { v: 10, type: "query", prompt: "too large", ts: 1 }, "c", "x").ok, false);
assert.equal(byteBounded.size, 0);
assert.equal(byteBounded.byteSize, 0);

const updateReads = new CommandOutbox(8, 4096);
const disposable = new Set(["list_sessions", "get_models"]);
updateReads.enqueue({ type: "list_sessions" }, "client", "list");
updateReads.enqueue({ type: "get_models" }, "client", "models");
const retainedReadBytes = updateReads.byteSize;
assert.equal(updateReads.hasPendingExcept(disposable), false);
assert.equal(updateReads.size, 2, "ignoring a read for updates must retain its reconnect replay");
assert.equal(updateReads.byteSize, retainedReadBytes);
for (const [id, frame] of [
  ["save", { type: "save_markdown", content: "edits" }],
  ["query", { type: "query", prompt: "unsent" }],
  ["future", { type: "get_future_command" }],
  ["unknown", {}],
] as const) {
  updateReads.enqueue(frame, "client", id);
  assert.equal(updateReads.hasPendingExcept(disposable), true,
    "only explicit disposable reads may be excluded; new command names are protected");
  updateReads.ack("client", id);
  assert.equal(updateReads.hasPendingExcept(disposable), false);
}

const frameBounded = new CommandOutbox(10, 4096, 160);
const smallFrame = frameBounded.enqueue(
  { v: 10, type: "query", prompt: "small", ts: 1 }, "client", "small");
assert.equal(smallFrame.ok, true);
const oversizedFrame = frameBounded.enqueue(
  { v: 10, type: "query", prompt: "x".repeat(200), ts: 1 }, "client", "oversized");
assert.equal(oversizedFrame.ok, false);
assert.match(oversizedFrame.ok ? "" : oversizedFrame.reason, /command too large/);
assert.equal(frameBounded.size, 1); // reject before mutating aggregate accounting
assert.equal(frameBounded.byteSize, smallFrame.ok ? new TextEncoder().encode(smallFrame.raw).byteLength : -1);

const rekeyed = new CommandOutbox(10, 4096);
assert.equal(rekeyed.enqueue(
  { v: 10, type: "query", sid: "tmp-old", prompt: "x", msg_id: "m", ts: 1 },
  "c", "rekey-cmd").ok, true);
assert.deepEqual(rekeyed.pendingSessionIds(), ["tmp-old"]);
assert.deepEqual(rekeyed.pendingFramesWithSessionIds().map((item) => ({
  cmd_id: JSON.parse(item.raw).cmd_id,
  sid: item.sid,
})), [{ cmd_id: "rekey-cmd", sid: "tmp-old" }]);
rekeyed.rekeySession("tmp-old", "real-id");
assert.deepEqual(rekeyed.pendingSessionIds(), ["real-id"]);
assert.equal(rekeyed.pendingFramesWithSessionIds()[0].sid, "real-id");
assert.equal(JSON.parse(rekeyed.pendingFrames()[0]).sid, "real-id");

const protectedTargets = new CommandOutbox(10, 4096);
assert.equal(protectedTargets.enqueue(
  { v: 10, type: "query", sid: "query-target", prompt: "x", msg_id: "m", ts: 1 },
  "c", "query-cmd").ok, true);
assert.equal(protectedTargets.enqueue(
  { v: 10, type: "switch_session", session_id: "switch-target", ts: 1 },
  "c", "switch-cmd").ok, true);
assert.deepEqual(protectedTargets.pendingSessionIds(), ["query-target", "switch-target"]);

const acceptance = new QueryAcceptanceLatch();
assert.equal(acceptance.begin("session-a", "message-a"), true);
assert.equal(acceptance.begin("session-a", "message-a-duplicate"), false,
  "one session cannot have two direct queries awaiting acceptance");
assert.equal(acceptance.begin("session-b", "message-b"), true,
  "another session has an independent acceptance lane");
assert.equal(acceptance.pendingMessageId("session-a"), "message-a");

const acceptanceOutbox = new CommandOutbox(10, 4096);
assert.equal(acceptanceOutbox.enqueue({
  v: 10, type: "query", sid: "session-a", prompt: "one",
  msg_id: "message-a", ts: 1,
}, "client", "query-command").ok, true);
assert.equal(acceptanceOutbox.ack("client", "query-command"), true);
assert.equal(acceptance.pendingMessageId("session-a"), "message-a",
  "transport ACK is not authoritative query acceptance");

assert.equal(acceptance.accept({
  type: "error", sid: "session-a", msg_id: "other-message",
  code: "busy",
}), false);
assert.equal(acceptance.pendingMessageId("session-a"), "message-a",
  "an unrelated correlated error cannot release the session latch");
assert.equal(acceptance.accept({
  type: "error", sid: "session-a", msg_id: "message-a",
  code: "wrapper_offline",
}), false);
assert.equal(acceptance.pendingMessageId("session-a"), "message-a",
  "relay offline is retryable and must preserve acceptance through reconnect");

const offlineReplay = new CommandOutbox(10, 4096);
assert.equal(offlineReplay.enqueue({
  v: 10, type: "query", sid: "offline-session", prompt: "retry",
  msg_id: "offline-message", ts: 2,
}, "client", "offline-command").ok, true);
assert.equal(acceptance.begin("offline-session", "offline-message"), true);
assert.deepEqual(planRecoveryReplay(
  offlineReplay.pendingFramesWithSessionIds(), "session-b"), [
  { type: "switch", sid: "offline-session" },
  { type: "command", raw: offlineReplay.pendingFrames()[0] },
  { type: "switch", sid: "session-b" },
]);
assert.equal(acceptance.pendingMessageId("offline-session"), "offline-message");
const archiveReads = new CommandOutbox(10, 4096);
for (const type of ["get_turn_file_changes", "get_diff"]) {
  assert.equal(archiveReads.enqueue({ v: 57, type, sid: "cold-background", ts: 2,
    turn_id: "historical", revision: "immutable", engine: "codex", file: "src/code.py", offset: 64,
  }, "client", type).ok, true);
}
assert.deepEqual(planRecoveryReplay(archiveReads.pendingFramesWithSessionIds(), "foreground"), [
  ...archiveReads.pendingFrames().map((raw) => ({ type: "command", raw })),
  { type: "switch", sid: "foreground" },
], "archive file pagination and historical diffs must not resume a cold engine on replay");

const focusedReads = new CommandOutbox(32, 16_384);
const residentReads = [
  { type: "get_diff", file: "README.md" },
  { type: "get_context" }, { type: "get_status" }, { type: "get_goal" },
  { type: "get_queued_query", msg_id: "pending-message" },
  { type: "get_file_preview", path: "README.md" },
  { type: "get_preview_asset", path: "image.png" },
  { type: "browse_files", path: "." },
  { type: "get_permission_profiles" },
];
const independentReads = [
  { type: "get_diff", turn_id: "historical", revision: "immutable" },
  { type: "get_diff", turn_id: "historical" }, // invalid history never becomes a live read
  { type: "get_turn_file_changes", turn_id: "historical" },
  { type: "get_history", session_id: "visible" },
  { type: "get_claude_plan" },
  { type: "get_permission_profiles", cwd: "/new-session" },
  { type: "get_session_artifacts" },
  { type: "get_future_read" },
];
for (const [i, frame] of [...residentReads, ...independentReads].entries()) {
  assert.ok(focusedReads.enqueue({ ...frame, sid: "visible" }, "client", `read-${i}`).ok);
}
const focusedPlan = planRecoveryReplay(focusedReads.pendingFramesWithSessionIds("visible"), "visible");
let step = 0;
for (const [i, raw] of focusedReads.pendingFrames().entries()) {
  if (i < residentReads.length) assert.deepEqual(focusedPlan[step++], { type: "switch", sid: "visible" });
  assert.deepEqual(focusedPlan[step++], { type: "command", raw });
}
assert.deepEqual(focusedPlan.slice(step), [{ type: "switch", sid: "visible" }]);
assert.ok(focusedReads.pendingFramesWithSessionIds("other-session").every(item => !item.sid),
  "changing focus must not resume old read targets, including live diffs");
assert.ok(focusedReads.pendingFramesWithSessionIds(null).every(item => !item.sid),
  "no selected session means no read preparation");
const privateRead = new CommandOutbox(2, 4096);
privateRead.enqueue({ type: "get_context", sid: "btw-private" }, "client", "private-read");
assert.deepEqual(planRecoveryReplay(privateRead.pendingFramesWithSessionIds("btw-private"), "btw-private"),
  privateRead.pendingFrames().map(raw => ({ type: "command", raw })), "private side chats are never cold-resumed");

assert.equal(acceptance.accept({
  type: "user_msg", sid: "offline-session", msg_id: "offline-message",
}), true);
assert.equal(acceptance.pendingMessageId("offline-session"), null);

assert.equal(acceptance.accept({
  type: "turn_binding", sid: "session-a", msg_id: "message-a",
}), true);
assert.equal(acceptance.pendingMessageId("session-a"), null);
assert.equal(acceptance.pendingMessageId("session-b"), "message-b",
  "accepting session A cannot unlock session B");
acceptance.rekeySession("session-b", "session-b-real");
assert.equal(acceptance.pendingMessageId("session-b"), null);
assert.equal(acceptance.pendingMessageId("session-b-real"), "message-b",
  "temp-session capture preserves the pending query identity");
assert.deepEqual(acceptance.pendingSessionIds(), ["session-b-real"]);

assert.deepEqual(planRecoveryReplay([
  { raw: "command-a", sid: "session-a" },
  { raw: "command-global" },
  { raw: "command-b", sid: "session-b" },
  { raw: "command-btw", sid: "btw-private" },
], "focused"), [
  { type: "switch", sid: "session-a" },
  { type: "command", raw: "command-a" },
  { type: "command", raw: "command-global" },
  { type: "switch", sid: "session-b" },
  { type: "command", raw: "command-b" },
  { type: "command", raw: "command-btw" },
  { type: "switch", sid: "focused" },
]);

assert.equal(shouldAcceptSessionList("claude", "code", {
  v: 10, type: "session_list", ts: 1, engine: "claude", sessions: [],
}), true);
assert.equal(shouldAcceptSessionList("codex", "code", {
  v: 10, type: "session_list", ts: 1, engine: "claude", sessions: [],
}), false);

{
  const replies = new QueryAcceptanceLatch();
  replies.begin("question-session", "reply-1");
  let settled = false;
  const receipt = replies.receiptFor("question-session", "reply-1")!;
  void receipt.then(() => { settled = true; });
  assert.equal(replies.receiptFor("other-session", "reply-1"), null);
  assert.equal(replies.receiptFor("question-session", "other-reply"), null);
  for (const event of [
    { type: "user_msg" as const, sid: "other-session", msg_id: "reply-1" },
    { type: "turn_binding" as const, sid: "question-session", msg_id: "older-reply" },
    { type: "error" as const, sid: "question-session", msg_id: "reply-1", code: "wrapper_offline" },
  ]) assert.equal(replies.accept(event), false);
  await Promise.resolve();
  assert.equal(settled, false, "unrelated frames and a reconnect are not acceptance");
  const error = { code: "not_steerable", message: "Codex 任务已结束，本次引导未发送。" };
  replies.accept({ type: "error", sid: "question-session", msg_id: "reply-1", ...error });
  assert.deepEqual(await receipt, { accepted: false, error }, "keep the correlated rejection reason");
  replies.begin("question-session", "reply-2");
  const retry = replies.receiptFor("question-session", "reply-2")!;
  replies.rekeySession("question-session", "native-session");
  assert.equal(replies.receiptFor("native-session", "reply-2"), retry);
  assert.equal(replies.accept({ type: "error", sid: "native-session", msg_id: "reply-1", ...error }), false);
  assert.equal(replies.accept({ type: "turn_steered", sid: "native-session", msg_id: "reply-2" }), true);
  assert.deepEqual(await retry, { accepted: true });
  replies.begin("native-session", "reply-3",
    queryAcceptanceDescriptor("reply-3", "same prompt"), {
      revision: "revision", generation: "generation", buildSeq: 1, liveSeq: 10,
      newestId: "previous-native-message",
    });
  const unknown = replies.receiptFor("native-session", "reply-3")!;
  replies.accept({ type: "error", sid: "native-session", msg_id: "reply-3",
    code: "steer_outcome_unknown", message: "still reconciling" });
  assert.equal((await unknown).accepted, false, "an unknown native outcome is never success");
  assert.equal(replies.pendingMessageId("native-session"), "reply-3",
    "a direct query with an uncertain steer outcome still awaits confirmation");
  assert.equal(replies.acceptHistory({
    v: 72, ts: 10, type: "history", session_id: "native-session", revision: "revision",
    generation: "generation", build_seq: 2, live_seq: 11, newest_id: "other-message", has_more: false,
    events: [{ v: 72, ts: 10, type: "user_msg", msg_id: "other-message", prompt: "same prompt" }],
  }), false, "matching text from another native message cannot resolve uncertainty");
  assert.equal(replies.accept({
    type: "turn_steered", sid: "native-session", msg_id: "other-message",
  }), false);
  assert.equal(replies.accept({
    type: "turn_steered", sid: "native-session", msg_id: "reply-3",
  }), true);
  assert.equal(replies.pendingMessageId("native-session"), null);
}

console.log("command outbox tests passed");
