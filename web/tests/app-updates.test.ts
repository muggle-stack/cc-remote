import assert from "node:assert/strict";
import { deviceInstallCommand } from "../src/device-install.ts";
import { AppUpdateClient, appUpdateFeedback, cleanupNotice, currentUpdateJob, newerVersion, parseAppUpdate, parseUpdateJob,
  UpdateIntentStore, updateReason, releaseHighlights, parseUpdateReceipt, preferServerUpdate } from "../src/app-updates.ts";

const template = "bash install.sh @ARGS@";
assert.equal(deviceInstallCommand(template, "https://relay.example:8443", false),
  "bash install.sh wrapper --relay 'https://relay.example:8443'");
assert.equal(deviceInstallCommand(template, "http://localhost:8765", true),
  "python -m cc_remote.device pair 'http://localhost:8765'");
for (const origin of ["https://bad.example/'", "https://a'b.example", "http://example.test",
  "https://me:secret@example.test", "https://$(id)", "https://example.test?token=secret", "file:///tmp/a"]) {
  assert.equal(deviceInstallCommand(template, origin, false), "");
}

assert(newerVersion("5.10.0", "5.9.99"));
const legacy = { managed: false, enabled: false, reason: "update_failed", current: null, online: true, job: null };
assert.equal(parseAppUpdate(legacy).reason, "unsupported");
assert.equal(parseAppUpdate({ ...legacy, reason: "permission_required" }).reason, "permission_required");
assert.equal(parseAppUpdate({ ...legacy, managed: true }).reason, "update_failed");
assert.equal(parseAppUpdate({ ...legacy, current: "6.0.2" }).reason, "update_failed");
for (const target of ["5.3.14", "5.3.13", "05.3.15", "5.3.15-beta", "$(id)"]) {
  assert.equal(newerVersion(target, "5.3.14"), false);
}
const job = { id: "a".repeat(32), version: "5.3.15", previous: "5.3.14", phase: "waiting", secret: "redacted" };
assert.equal(parseAppUpdate({ ...legacy, job }).reason, "update_failed");
assert.match(cleanupNotice("dependencies"), /仍在使用/);
assert.match(cleanupNotice("macos_scan_authorization"), /管理员授权/);
assert.match(cleanupNotice("permission_required"), /读取权限/);
assert.match(cleanupNotice("waiting_connection"), /自动重试/);
assert.match(cleanupNotice("review_required"), /依赖需要管理员核对/);
assert.equal(parseUpdateJob({ ...job, cleanup_reason: "dependencies" })?.cleanup_reason, "dependencies");
assert.equal(parseUpdateJob({ ...job, phase: "invalid" }), null);
assert.equal(parseUpdateJob({ ...job, id: "../../a" }), null);
assert(!("secret" in parseUpdateJob(job)!));
const state = parseAppUpdate({ managed: true, enabled: true, current: "5.3.14", busy_count: 2,
  latest: { version: "5.3.15", notes: "更新内容" }, job });
assert.deepEqual(state.blockers, []);
const receiptUpdate = parseAppUpdate({ ...state, blockers: [
  { kind: "background_receipt", engine: "codex", session_id: "primary@73b2d199", side_chat: true,
    task_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", title: "private task" },
  { kind: "question", session_id: "btw-private", side_chat: true },
  { kind: "toString" },
] });
assert.equal(receiptUpdate.blockers.length, 2);
assert.equal(receiptUpdate.blockers[0].session_id, "primary@73b2d199");
assert.equal(receiptUpdate.blockers[0].task_id, undefined);
assert(!("title" in receiptUpdate.blockers[0]));
assert.equal(receiptUpdate.blockers[1].session_id, undefined);
assert.equal(appUpdateFeedback(state)?.label, "等待更新");
for (const [phase, label] of [["waiting_network", "等待网络"], ["waiting_device", "等待上线"]] as const) {
  const paused = parseAppUpdate({ ...state, online: false, job: { ...job, phase } });
  assert.equal(paused.online, false);
  assert.equal(paused.maintenance, false);
  assert.equal(appUpdateFeedback(paused)?.label, label);
}
assert.equal(appUpdateFeedback({ ...state, job: null })?.label, "有更新");
const adopted = { ...state, current: '5.3.15', job: { ...state.job!, phase: 'blocked' as const, reason: 'protocol_change' } };
assert.equal(currentUpdateJob(adopted), null);
assert.equal(appUpdateFeedback(adopted), undefined);
const coordinated = { ...adopted, job: { ...adopted.job, coordinated: true } };
assert.equal(currentUpdateJob(coordinated)?.phase, 'blocked');
assert.equal(currentUpdateJob({ ...coordinated, relay_version: '5.3.15' }), null);
assert.equal(appUpdateFeedback({ ...state, latest: null, job: { ...state.job!, phase: "succeeded", updated_at: 1 } }, 500_000), undefined);
assert.match(updateReason("unknown secret"), /更新没有完成/);

const storage = new Map<string, string>();
const adapter = { getItem: (k: string) => storage.get(k) ?? null,
  setItem: (k: string, v: string) => { storage.set(k, v); }, removeItem: (k: string) => { storage.delete(k); } };
const ledger = new UpdateIntentStore("one", adapter);
ledger.save({ id: job.id, version: job.version });
assert.deepEqual(new UpdateIntentStore("one", adapter).read(), { id: job.id, version: job.version });
assert.equal(new UpdateIntentStore("two", adapter).read(), null);
ledger.clear(); assert.equal(ledger.read(), null);
ledger.save({ id: job.id, version: job.version, reason: "permission_required" });
assert.equal(ledger.read()?.reason, "permission_required");
adapter.setItem("cc_remote_ui_update:one", JSON.stringify({ id: [job.id], version: job.version }));
assert.equal(ledger.read(), null);
assert.deepEqual(parseUpdateReceipt({ job_id: job.id, receipt: "missing", job: null }, job), { status: "missing" });
assert.equal(parseUpdateReceipt({ job_id: job.id, receipt: "found", job }, job).status, "found");
for (const raw of [
  { job_id: "b".repeat(32), receipt: "missing", job: null },
  { job_id: job.id, receipt: "missing" },
  { job_id: job.id, receipt: "found", job: { ...job, version: "5.3.16" } },
  { job_id: job.id, receipt: "found", job: { ...job, id: "b".repeat(32) } },
  { job_id: job.id, receipt: "found", job: null },
]) assert.throws(() => parseUpdateReceipt(raw, job), { message: "outcome_pending" });
const client = new AppUpdateClient("machine/one", (async (url, init) => {
  assert.equal(url, "/api/updates/machine%2Fone");
  assert.equal(init?.credentials, "same-origin");
  assert.equal(init?.cache, "no-store");
  assert.equal(init?.method, "POST");
  assert.deepEqual(JSON.parse(String(init?.body)), { op: "start", job_id: job.id, version: job.version });
  return new Response(JSON.stringify({ ok: true, job }));
}) as typeof fetch);
assert.equal((await client.call({ op: "start", job_id: job.id, version: job.version })).ok, true);
client.close();
for (const [status, reason] of [[401, "unauthorized"], [403, "forbidden"], [404, "unsupported"]] as const) {
  const denied = new AppUpdateClient("one", (async () => new Response("", { status })) as typeof fetch);
  await assert.rejects(denied.call(), { message: reason });
  denied.close();
}
const offline = new AppUpdateClient("one", (async () => { throw new TypeError("offline"); }) as typeof fetch);
await assert.rejects(offline.call({ op: "start" }), { message: "outcome_pending" });
await assert.rejects(offline.call(), { message: "network" });
offline.close();
console.log("app updates: scope, retry receipts, parsing and state feedback passed");

assert.deepEqual(releaseHighlights("## 中文\n- **修复历史**。详细信息\n- [更新入口](https://example.com)\n## English\n- English detail"), ["修复历史", "更新入口"]);
assert.equal(parseAppUpdate({ ...state, maintenance: false }).maintenance, false);
assert.equal(parseAppUpdate({ ...state, maintenance: true }).maintenance, true);

// Server intent survives selected-device changes, but never aliases a device's
// journal, even when that device is literally named "server".
const serverLedger = new UpdateIntentStore("one", adapter, "server");
serverLedger.save({ id: job.id, version: job.version });
assert.equal(new UpdateIntentStore("two", adapter, "server").read()?.id, job.id);
assert.equal(new UpdateIntentStore("server", adapter).read(), null);
new UpdateIntentStore("two", adapter).clear();
assert.equal(serverLedger.read()?.id, job.id);
serverLedger.clear();

const routes: string[] = [];
const fakeFetch = (async (url: string) => {
  routes.push(url); return new Response(JSON.stringify({ schema: 1 }));
}) as typeof fetch;
for (const selectedDevice of ["one", "two", "server"]) {
  const client = new AppUpdateClient(selectedDevice, fakeFetch, "server");
  await client.call(); client.close();
}
assert.deepEqual(routes, Array(3).fill("/api/server-updates"));
const scoped = new AppUpdateClient("one", (async () => new Response("{}", { status: 403 })) as typeof fetch, "server");
await assert.rejects(scoped.call(), { message: "server_forbidden" }); scoped.close();

const device = { ...state, job: null, relay_version: "5.3.14", allow_relay_update: false };
const serverState = { ...device, managed: true, busy_count: 0 };
assert(!preferServerUpdate(device, serverState, false, false));
assert(!preferServerUpdate({ ...device, enabled: false }, serverState, false, false));
assert(!preferServerUpdate({ ...device, allow_relay_update: true }, serverState, false, false));
assert(!preferServerUpdate(device, { ...serverState, relay_version: "5.3.15" }, false, false));
assert(preferServerUpdate({ ...device, online: false }, { ...serverState, job: state.job }, false, false));
assert(!preferServerUpdate(device, { ...serverState, job: state.job }, false, false));
assert(!preferServerUpdate({ ...device, job: state.job }, serverState, false, true));
assert(!preferServerUpdate(device, serverState, true, true));
assert.equal(appUpdateFeedback({ ...serverState, job: { ...state.job!, phase: "succeeded", updated_at: 10 } }, 10_000, "服务器")?.message,
  "服务器已更新至 v5.3.15。");
