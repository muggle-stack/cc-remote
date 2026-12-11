import assert from "node:assert/strict";
import { probeSessionIdentity } from "../src/session-auth.ts";
import { migrateLegacyPins, samePinSource } from "../src/turn-pins.ts";

const source = { machine_id: "desktop", space: "code", engine: "claude", session_id: "chat-id" } as const;
const key = (account: string | null) => (account === null ? "ccr:pinned-qa:v1:" : `ccr:pinned-qa:v2:${JSON.stringify(account)}:`)
  + JSON.stringify([source.machine_id, source.space, source.engine, source.session_id]);
const bookmark = {
  key: "turn-id", ids: ["turn-id"], prompt: "Pinned question", reply: "Pinned answer", done: true,
  promptTruncated: false, answerTruncated: false,
};
const storage = {
  [key(null)]: JSON.stringify([bookmark]),
  [key("alice")]: JSON.stringify([bookmark]),
  [key("bob")]: JSON.stringify([bookmark]),
  getItem(name: string) { return (Reflect.get(this, name) as string | undefined) ?? null; },
  removeItem(name: string) { Reflect.deleteProperty(this, name); },
} as unknown as Storage;

assert.deepEqual(await probeSessionIdentity(async () => ({ ok: false, status: 401 }), 100), { status: "unauthorized" });
const sameUser = await probeSessionIdentity(async () => ({
  ok: true, status: 200, json: async () => ({ username: "alice" }),
}), 100);
assert.deepEqual(sameUser, { status: "authenticated", username: "alice" });
assert.deepEqual(await probeSessionIdentity(async () => ({ ok: true, status: 200 }), 100),
  { status: "authenticated", username: undefined }, "an unverified account cannot import shared bookmarks");

const oldFetch = globalThis.fetch;
try {
  let attempts = 0;
  globalThis.fetch = async (url, options) => {
    attempts++;
    assert.equal(url, "/api/pinned-turns");
    assert.equal(new Headers(options?.headers).get("X-CC-Remote-Pin-Account"), "%22alice%22");
    assert.deepEqual(JSON.parse(String(options?.body)), { source: { ...source, title: "" }, snapshot: bookmark, importing: true });
    if (attempts === 1) return Response.json({}, { status: 409 });
    // A delete tombstone is an acknowledged migration too.
    return Response.json({ pin: null });
  };
  assert.equal(await migrateLegacyPins("alice", new AbortController().signal, storage), false);
  assert.equal(storage.getItem(key("alice")), JSON.stringify([bookmark]));
  assert.equal(await migrateLegacyPins("alice", new AbortController().signal, storage), true);
  assert.equal(storage.getItem(key("alice")), null);
  assert.equal(storage.getItem(key("bob")), JSON.stringify([bookmark]));
  assert.equal(storage.getItem(key(null)), JSON.stringify([bookmark]));
  assert.equal(attempts, 2);
} finally {
  globalThis.fetch = oldFetch;
}

assert.ok(samePinSource(source, source));
assert.ok(!samePinSource(source, { ...source, engine: "codex" }));
assert.ok(!samePinSource(source, { ...source, session_id: "another-session" }));
assert.ok(!samePinSource(source, { ...source, machine_id: "another-machine" }));
