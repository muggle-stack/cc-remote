import {
  matchQueryAcceptanceHistory, queryAcceptanceDescriptor,
  type QueryAcceptanceHistoryHead,
} from "./outbox.ts";
import type { Engine, QueryFile, QueryImg, ServerEvent, Space } from "./protocol.ts";
import { MAX_QUEUED_QUERIES, MAX_QUEUED_QUERY_BYTES, queuedQueryWireBytes } from "./runtime-drain.ts";

// This is a recovery copy, never an automatic replay queue. It is independent
// of the lossy display cache, its debounce, and its per-build invalidation.
export interface SavedQuery {
  owner: string;
  space: Space;
  engine: Engine;
  sid: string;
  msg_id: string;
  prompt: string;
  images?: QueryImg[];
  files?: QueryFile[];
  baseline: QueryAcceptanceHistoryHead | null;
  savedAt: number;
}

const STORE = "queries";
// Match the Wrapper's lifetime for unclaimed audio/video uploads. Media
// entries keep the upload reference, never a second copy of the media.
const TTL = 24 * 60 * 60 * 1000;
let database: Promise<IDBDatabase> | undefined;
let epoch = 0;

function db(): Promise<IDBDatabase> {
  return database ??= new Promise<IDBDatabase>((resolve, reject) => {
    const open = indexedDB.open("cc_remote_query_recovery", 1);
    open.onupgradeneeded = () => {
      const store = open.result.createObjectStore(STORE, { keyPath: "msg_id" });
      store.createIndex("owner", "owner");
      store.createIndex("budget", ["savedAt", "bytes"]);
    };
    open.onblocked = () => reject(new Error("Recovery storage is blocked"));
    open.onsuccess = () => {
      open.result.onversionchange = () => { open.result.close(); database = undefined; };
      resolve(open.result);
    };
    open.onerror = () => reject(open.error);
  }).catch(error => { database = undefined; throw error; });
}

async function write(apply: (store: IDBObjectStore) => void): Promise<void> {
  const start = epoch;
  const database = await db();
  if (start !== epoch) throw new Error("Session cleared");
  await new Promise<void>((resolve, reject) => {
    const tx = database.transaction(STORE, "readwrite");
    tx.oncomplete = () => resolve();
    tx.onabort = () => reject(tx.error ?? new Error("Recovery write cancelled"));
    apply(tx.objectStore(STORE));
  });
}

export async function clearSavedQueries() {
  epoch++;
  if (typeof indexedDB !== "undefined") await write(store => store.clear()).catch(() => {});
}

export function forgetQuery(id: string) {
  return write(store => store.delete(id));
}

/** Atomically claim a retry. Another tab may have discarded, retried, or
 * received an echo for this exact input since the dialog was opened. */
export async function saveQuery(query: SavedQuery, previous?: SavedQuery): Promise<boolean> {
  if (previous && (previous.msg_id !== query.msg_id || previous.owner !== query.owner
      || previous.sid !== query.sid || previous.savedAt >= query.savedAt)) return false;
  const bytes = queuedQueryWireBytes(query);
  let saved = false;
  await write(store => {
    const cursor = store.index("budget").openKeyCursor();
    let count = 0, total = 0;
    let found = !previous;
    cursor.onsuccess = () => {
      const item = cursor.result;
      if (item) {
        const [savedAt, size] = item.key as number[];
        if (savedAt < Date.now() - TTL) store.delete(item.primaryKey);
        else if (item.primaryKey === previous?.msg_id) found = savedAt === previous.savedAt;
        else { count++; total += size; }
        item.continue();
        return;
      }
      if (!found) return;
      if (count >= MAX_QUEUED_QUERIES || total + bytes > MAX_QUEUED_QUERY_BYTES) {
        store.transaction.abort();
        return;
      }
      if (previous) store.put({ ...query, bytes });
      else store.add({ ...query, bytes });
      saved = true;
    };
  });
  return saved;
}

export async function loadSavedQueries(owner: string): Promise<SavedQuery[]> {
  if (typeof indexedDB === "undefined") return [];
  const start = epoch;
  const database = await db();
  return new Promise((resolve, reject) => {
    const store = database.transaction(STORE, "readwrite").objectStore(STORE);
    const expired = store.index("budget").openKeyCursor(IDBKeyRange.upperBound([Date.now() - TTL]));
    expired.onsuccess = () => {
      const item = expired.result;
      if (item) { store.delete(item.primaryKey); item.continue(); return; }
      const read = store.index("owner").getAll(owner);
      read.onsuccess = () => resolve(start === epoch ? read.result : []);
    };
    store.transaction.onabort = () => reject(store.transaction.error);
  });
}

// Transport ACKs, snapshots and idle transitions are not delivery receipts.
// The exact alias may be on an older page. Only the newest authoritative
// page can provide the frozen-head fallback used by the live acceptance latch.
export function confirmsSavedQuery(query: SavedQuery, event: ServerEvent, exactOnly = false): boolean {
  const id = query.msg_id;
  if (event.type === "turn_navigation") {
    if (event.session_id !== query.sid) return false;
    if (event.status === "archive") return !!event.archive_turns?.some(turn => turn.id === id || turn.clientMsgId === id);
    if (event.status === "page") return !!event.page?.entries.some(turn => turn.id === id || turn.client_msg_id === id);
    return event.status === "history" && !!event.history && confirmsSavedQuery(query, event.history, true);
  }
  if (event.type === "history") {
    if (event.session_id !== query.sid || event.authoritative === false || event.error) return false;
    if (event.turns?.some(turn => turn.id === id || turn.clientMsgId === id)
      || event.events.some(e => (e.type === "user_msg" || e.type === "turn_binding")
        && (!e.sid || e.sid === query.sid)
        && (e.msg_id === id || (e.type === "user_msg" && e.client_msg_id === id)))) return true;
    // A later identical prompt may belong to another client. Only consider
    // an unaliased direct successor of the head frozen at submission.
    const newest = event.turns?.at(-1);
    if (exactOnly || !newest || newest.id !== event.newest_id || newest.clientMsgId || !query.baseline
        || (event.turns?.at(-2)?.id ?? null) !== query.baseline.newestId
        || (!query.baseline.newestId && event.has_more)) return false;
    return !!matchQueryAcceptanceHistory(queryAcceptanceDescriptor(
      id, query.prompt, query.images, query.files), query.baseline, event);
  }
  if (event.sid !== query.sid) return false;
  if (event.type === "user_msg") return event.msg_id === id || event.client_msg_id === id;
  if (event.type === "turn_binding") return event.msg_id === id;
  return event.type === "query_queue" && event.items.some(item => item.msg_id === id);
}

type Recovered = SavedQuery & { checked?: boolean };

/** Only entries from a previous page are actionable. Active sends keep their
 * existing websocket latch and outbox, including across transport reconnects. */
export class QueryRecovery {
  private entries: Recovered[] = [];
  private listeners = new Set<() => void>();
  readonly owner: string;
  constructor(owner: string) { this.owner = owner; }

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };
  snapshot = () => this.entries;

  private publish(entries: Recovered[]) {
    this.entries = entries;
    this.listeners.forEach(listener => listener());
  }

  async restore() {
    this.publish(await loadSavedQueries(this.owner));
  }

  disconnect() {
    if (this.entries.some(q => q.checked)) {
      this.publish(this.entries.map(q => ({ ...q, checked: false })));
    }
  }

  observe(event: ServerEvent) {
    if (!this.entries.length) return;
    if (event.type === "wrapper_disconnected" || event.type === "wrapper_reconnected"
        || (event.type === "error" && event.code === "wrapper_offline")) {
      this.disconnect();
      return;
    }
    if (event.type !== "history" && event.type !== "turn_navigation" && event.type !== "user_msg"
        && event.type !== "turn_binding" && event.type !== "query_queue") return;
    const sid = event.type === "history" || event.type === "turn_navigation" ? event.session_id : event.sid;
    if (!sid) return;
    const checked = event.type === "history" && !event.before && !event.error
      && event.authoritative !== false;
    const exactOnly = this.entries.filter(q => q.sid === sid).length > 1;
    let changed = false;
    const next = this.entries.flatMap(query => {
      if (query.sid !== sid) return [query];
      if (confirmsSavedQuery(query, event, exactOnly)) {
        changed = true;
        void forgetQuery(query.msg_id).catch(() => {});
        return [];
      }
      if (!checked || query.checked) return [query];
      changed = true;
      return [{ ...query, checked: true }];
    });
    if (changed) this.publish(next);
  }

  remove(id: string) {
    this.publish(this.entries.filter(q => q.msg_id !== id));
  }

  replace(query: SavedQuery) {
    this.publish(this.entries.map(q => q.msg_id === query.msg_id ? { ...query, checked: q.checked } : q));
  }
}
