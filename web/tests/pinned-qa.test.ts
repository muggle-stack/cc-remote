import assert from "node:assert/strict";
import { probeSessionIdentity } from "../src/session-auth.ts";
import { clearAccountPinnedTurns, readPinnedTurns, turnPinScope } from "../src/turn-pins.ts";

const scope = (account: string | null) => turnPinScope("desktop", "code", "claude", "chat-id", account);
const bookmark = {
  key: "turn-id", ids: ["turn-id"], prompt: "Pinned question", reply: "Pinned answer", done: true,
  promptTruncated: false, answerTruncated: false,
};
assert.equal(scope(null), 'ccr:pinned-qa:v1:["desktop","code","claude","chat-id"]',
  "the original shared-password bookmarks keep their storage key");
const storage = {
  [scope(null)]: JSON.stringify([bookmark]),
  [scope("alice")]: JSON.stringify([bookmark]),
  getItem(key: string) { return (Reflect.get(this, key) as string | undefined) ?? null; },
  removeItem(key: string) { Reflect.deleteProperty(this, key); },
};

const loggedOut = await probeSessionIdentity(async () => ({ ok: false, status: 401 }), 100);
assert.deepEqual(loggedOut, { status: "unauthorized" });
assert.deepEqual(readPinnedTurns(null, storage), []);

const sameUser = await probeSessionIdentity(async () => ({
  ok: true, status: 200, json: async () => ({ username: "alice" }),
}), 100);
assert.ok(sameUser.status === "authenticated" && sameUser.username !== undefined);
assert.deepEqual(readPinnedTurns(scope(sameUser.username), storage), [bookmark]);
assert.deepEqual(readPinnedTurns(scope("bob"), storage), [], "named accounts must have independent bookmarks");

const sharedLogin = await probeSessionIdentity(async () => ({
  ok: true, status: 200, json: async () => ({ username: null }),
}), 100);
assert.deepEqual(sharedLogin, { status: "authenticated", username: null });
assert.deepEqual(readPinnedTurns(scope(null), storage), [bookmark]);
assert.deepEqual(await probeSessionIdentity(async () => ({ ok: true, status: 200 }), 100),
  { status: "authenticated", username: undefined }, "an unverified account must not inherit the shared-password bookmarks");

clearAccountPinnedTurns("alice", storage);
assert.deepEqual(readPinnedTurns(scope("alice"), storage), []);
assert.deepEqual(readPinnedTurns(scope(null), storage), [bookmark]);
