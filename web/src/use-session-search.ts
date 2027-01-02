import { useEffect, useState } from "react";
import type { DshRead } from "./dsh-api";
import type { DshItem, Engine, ResourceMode, SessionSearchHit, Space } from "./protocol";
import type { RelayWs } from "./ws";

export type SearchRead = RelayWs["searchSessions"];
export type SearchTarget = { term: string; hit?: SessionSearchHit };
export type SearchScope = { machineId: string; engine: Engine; space: Space };
export type SearchReaders = { readSearch?: SearchRead; readDsh?: DshRead; dshSid?: string; searchMode?: ResourceMode | null };
export type Hit = SessionSearchHit | DshItem;
export type SearchTab = "all" | "name" | "text";
export const clean = { project: "", profile: "", archive: false };
export type Bookmark = { term: string; tab: SearchTab; filters: typeof clean; id: string; at: number; top: number;
  snapshot?: Results & { key: string };
};

type Results = {
  bySession: Map<string, Hit[]>;
  next: number;
  incomplete: number;
  note?: string;
  retry?: boolean;
  loading: boolean;
};

const BATCH = 24;
const INPUT_DELAY = 150;
const BUSY_BACKOFF = 500;
const blank: Results = { bySession: new Map(), next: 0, incomplete: 0, loading: false };

// Run one bounded request at a time. A query or scope change cancels both
// the current read and any scheduled continuation (including IME edits).
export function useSessionSearch(
  { machineId, space, engine, readSearch, readDsh, dshSid, searchMode }: SearchScope & SearchReaders,
  ids: string[],
  term: string,
  archive: boolean,
  textOnly: boolean,
  prior?: Bookmark["snapshot"],
) {
  const catalog = JSON.stringify(ids);
  const key = JSON.stringify([machineId, space, engine, term, archive, textOnly, catalog, searchMode]);
  // Restore only an exact match of the request scope and the ordered catalog.
  const restored = prior?.key === key ? prior : undefined;
  const [page, setPage] = useState({ key, start: restored?.next ?? 0, attempt: 0, stalls: 0 });
  const [snapshot, set] = useState(restored ?? { ...blank, key: "" });
  // Even a temporary empty query (IME, name-only tab) ends the old scan.
  // A later repeat must start with fresh results and a fresh page cursor.
  if (page.key !== key) {
    setPage({ key, start: 0, attempt: 0, stalls: 0 });
    set({ ...blank, key });
  }
  const { start } = page;
  const results = snapshot.key === key ? snapshot : blank;
  const dsh = engine === "dsh";
  useEffect(() => {
    const sessions: string[] = JSON.parse(catalog);
    if (!term || !searchMode || searchMode === "low_memory" || start >= sessions.length) return;
    const abort = new AbortController();
    const balanced = searchMode === "balanced";
    const batch = sessions.slice(start, start + (balanced ? 8 : BATCH));
    const state = (prev: typeof snapshot) => (prev.key === key ? prev : { ...blank, key });
    // An early Codex hit is provisional until its session has been scanned.
    const withoutBatch = (base: typeof snapshot, confirmed = 0) => {
      const bySession = new Map(base.bySession);
      for (const sid of batch.slice(confirmed)) bySession.delete(sid);
      return { ...base, bySession };
    };
    set((prev) => {
      const base = start ? withoutBatch(state(prev)) : { ...blank, key };
      return { ...base, loading: true, note: undefined, retry: false };
    });
    let cancel: (() => void) | undefined;
    let timeout: number | undefined;
    const finish = (patch: Partial<Results>) => {
      clearTimeout(timeout);
      if (!abort.signal.aborted) set((prev) => ({ ...state(prev), loading: false, ...patch }));
    };
    const interrupted = (note: string) => {
      if (!dsh && !abort.signal.aborted) set((prev) => withoutBatch(state(prev)));
      finish({ note, retry: true });
    };
    const unavailable = () => interrupted("暂时无法搜索消息");
    const debounce = dsh || balanced ? 300 : INPUT_DELAY;
    const continuationDelay = balanced ? 80 : 0;
    const delay = page.stalls ? BUSY_BACKOFF : (start || page.attempt ? continuationDelay : debounce);
    const timer = window.setTimeout(
      () => {
        if (engine === "dsh") {
          if (!readDsh || !dshSid) return unavailable();
          // The Host owns this index and the opaque match token used by the
          // conversation reader, including tool/thinking hits in DSH 0.4.
          const readIndex = async (retry: boolean) => {
            try {
              const reply = await readDsh(dshSid, "search", { query: term, signal: abort.signal });
              if (abort.signal.aborted) return;
              const bySession = new Map<string, Hit[]>();
              const allowed = new Set(sessions);
              for (const item of reply.items) {
                if (!item.sid || !allowed.has(item.sid) || (textOnly && item.data?.field === "title")) continue;
                bySession.set(item.sid, [...(bySession.get(item.sid) ?? []), item]);
              }
              const note = [reply.error, reply.has_more ? "显示前 20 条，请添加关键词缩小范围" : ""]
                .filter(Boolean)
                .join(" · ");
              // v109 reports partial readiness in the Host warning. Keep
              // these hits visible until a fresh, scoped result replaces them.
              if (!retry && reply.available !== false && reply.error?.startsWith("DSH 索引暂不完整")) {
                finish({ bySession, loading: true });
                timeout = window.setTimeout(() => void readIndex(true), BUSY_BACKOFF);
              } else {
                finish({ bySession, note, retry: !!reply.error });
              }
            } catch {
              unavailable();
            }
          };
          void readIndex(false);
          return;
        }
        timeout = window.setTimeout(() => {
          cancel?.();
          unavailable();
        }, 16000);
        cancel = readSearch?.(
          machineId,
          { engine, space, query: term, session_ids: batch, include_archived: archive },
          (frame) => {
            if (abort.signal.aborted) return;
            if (!frame || frame.engine !== engine || frame.space !== space) return unavailable();
            if (frame.status === "unsupported") return finish({
              bySession: new Map(),
              next: 0,
              note: engine === "antigravity" ? "当前设备或 Gemini 服务版本过旧，升级后即可搜索消息" : "当前设备需升级后才能搜索消息",
            });
            if (frame.status === "complete" || frame.status === "busy") {
              clearTimeout(timeout);
              if (frame.catalog_stale)
                return interrupted("会话列表已变化，刷新后请重试");
              // A partial batch can end at the Wrapper's deadline. Advance
              // only by its confirmed prefix. Never loop on a disconnected peer.
              const count = frame.status === "complete" ? batch.length : Math.min(batch.length, frame.scanned);
              // A cold Claude index may need multiple batches before its
              // first complete history view. Only extend on confirmed work
              // for the current session, with a cap even for a changing file.
              const indexing = engine === "claude" && frame.session_id === batch[0];
              if (!count && page.stalls >= (indexing ? 8 : 1)) return interrupted("设备繁忙，搜索未完成");
              const next = start + count;
              set((prev) => ({
                // Also discard unconfirmed previews from older Wrappers that
                // miss the withdrawal when the batch times out.
                ...(count < batch.length ? withoutBatch(state(prev), count) : state(prev)),
                loading: next < sessions.length,
                next,
                incomplete: state(prev).incomplete + frame.incomplete,
              }));
              if (next < sessions.length)
                setPage({ key, start: next, attempt: page.attempt, stalls: count ? 0 : page.stalls + 1 });
            } else if (frame.session_id && batch.includes(frame.session_id)) {
              const sid = frame.session_id;
              set((prev) => {
                const base = state(prev);
                const bySession = new Map(base.bySession);
                if (frame.hits.length) bySession.set(sid, frame.hits);
                else bySession.delete(sid); // Source or access changed after an early hit.
                return { ...base, bySession };
              });
            }
          },
        );
        if (!cancel) unavailable();
      },
      delay,
    );
    return () => {
      abort.abort();
      clearTimeout(timer);
      clearTimeout(timeout);
      cancel?.();
    };
  }, [
    key,
    catalog,
    engine,
    space,
    archive,
    term,
    textOnly,
    searchMode,
    machineId,
    start,
    page.attempt,
    page.stalls,
    dsh,
    readSearch,
    readDsh,
    dshSid,
  ]);

  const retrySearch = () => setPage({ key, start, attempt: page.attempt + 1, stalls: 0 });
  const resume = !dsh && snapshot.key === key && !snapshot.retry && snapshot.next
    ? snapshot : undefined;
  return { ...results, retrySearch, resume };
}

export const labels = { split: "分栏预览", compact: "快捷小窗" };
export const label = (space: Space) => (space === "work" ? "Chat" : "Code");
const key = "cc-remote.search.style";
export function useSearchStyle() {
  const [style, change] = useState<keyof typeof labels>(() => {
    try {
      return localStorage.getItem(key) === "compact" ? "compact" : "split";
    } catch {
      return "split";
    }
  });
  return [
    style,
    (value: keyof typeof labels) => {
      change(value);
      try {
        localStorage.setItem(key, value);
      } catch {
        /* Temporary browsing storage may be unavailable. */
      }
    },
  ] as const;
}
