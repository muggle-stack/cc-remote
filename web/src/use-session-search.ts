import { useEffect, useState } from "react";
import type { DshRead } from "./dsh-api";
import type { DshItem, Engine, SessionSearchHit, Space } from "./protocol";
import type { RelayWs } from "./ws";

export type SearchRead = RelayWs["searchSessions"];
export type SearchTarget = { term: string; hit?: SessionSearchHit };
export type SearchScope = { machineId: string; engine: Engine; space: Space };
export type SearchReaders = { readSearch?: SearchRead; readDsh?: DshRead; dshSid?: string };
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
const blank: Results = { bySession: new Map(), next: 0, incomplete: 0, loading: false };

// One page per explicit user request. Changing the catalog or term cancels
// outstanding work, including an IME composition that starts mid-search.
export function useSessionSearch(
  { machineId, space, engine, readSearch, readDsh, dshSid }: SearchScope & SearchReaders,
  ids: string[],
  term: string,
  archive: boolean,
  textOnly: boolean,
  prior?: Bookmark["snapshot"],
) {
  const catalog = JSON.stringify(ids);
  const key = JSON.stringify([machineId, space, engine, term, archive, textOnly, catalog]);
  // Restore only an exact match of the request scope and the ordered catalog.
  const restored = prior?.key === key ? prior : undefined;
  const [page, setPage] = useState({ key, start: 0, attempt: restored ? -1 : 0 });
  const [snapshot, set] = useState(restored ?? { ...blank, key: "" });
  // Even a temporary empty query (IME, name-only tab) ends the old scan.
  // A later repeat must start with fresh results and a fresh page cursor.
  if (page.key !== key) {
    setPage({ key, start: 0, attempt: 0 });
    set({ ...blank, key });
  }
  const { start } = page;
  const results = snapshot.key === key ? snapshot : blank;
  const dsh = engine === "dsh";
  useEffect(() => {
    const sessions: string[] = JSON.parse(catalog);
    if (!term || !sessions.length || page.attempt < 0) return;
    const abort = new AbortController();
    const batch = sessions.slice(start, start + BATCH);
    const state = (prev: typeof snapshot) => (prev.key === key ? prev : { ...blank, key });
    set((prev) => {
      const base = start ? state(prev) : { ...blank, key };
      // A retry must not keep hits from the incomplete or revoked batch.
      const bySession = new Map(base.bySession);
      for (const sid of batch) bySession.delete(sid);
      return { ...base, bySession, loading: true, note: undefined, retry: false };
    });
    let cancel: (() => void) | undefined;
    let timeout: number | undefined;
    const finish = (patch: Partial<Results>) => {
      clearTimeout(timeout);
      if (!abort.signal.aborted) set((prev) => ({ ...state(prev), loading: false, ...patch }));
    };
    const unavailable = () => finish({ note: "暂时无法搜索消息", retry: true });
    const timer = window.setTimeout(
      () => {
        if (engine === "dsh") {
          if (!readDsh || !dshSid) return unavailable();
          // The Host owns this index and the opaque match token used by the
          // conversation reader, including tool/thinking hits in DSH 0.4.
          readDsh(dshSid, "search", { query: term, signal: abort.signal })
            .then((reply) => {
              const bySession = new Map<string, Hit[]>();
              const allowed = new Set(sessions);
              for (const item of reply.items) {
                if (!item.sid || !allowed.has(item.sid) || (textOnly && item.data?.field === "title")) continue;
                bySession.set(item.sid, [...(bySession.get(item.sid) ?? []), item]);
              }
              const note = [reply.error, reply.has_more ? "显示前 20 条，请添加关键词缩小范围" : ""]
                .filter(Boolean)
                .join(" · ");
              finish({ bySession, note, retry: !!reply.error });
            })
            .catch(unavailable);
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
              next: 0,
              note: engine === "antigravity" ? "当前设备或 Gemini 服务版本过旧，升级后即可搜索消息" : "当前设备需升级后才能搜索消息",
            });
            if (frame.status === "busy" && !frame.scanned)
              return finish({ note: "设备繁忙，搜索未完成", retry: true });
            if (frame.status === "complete" || frame.status === "busy") {
              clearTimeout(timeout);
              set((prev) => ({
                ...state(prev),
                loading: false,
                note: frame.catalog_stale ? "会话列表已变化，刷新后请重试"
                  : frame.status === "busy" ? "设备繁忙，已查 " + (start + frame.scanned) + " 个会话" : undefined,
                retry: frame.catalog_stale,
                next: start + (frame.status === "busy" ? Math.min(batch.length, frame.scanned) : batch.length),
                incomplete: state(prev).incomplete + (frame.catalog_stale ? 0 : frame.incomplete),
              }));
            } else if (frame.session_id && batch.includes(frame.session_id) && frame.hits.length) {
              const sid = frame.session_id;
              set((prev) => ({ ...state(prev), bySession: new Map(state(prev).bySession).set(sid, frame.hits) }));
            }
          },
        );
        if (!cancel) unavailable();
      },
      start ? 0 : 300,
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
    machineId,
    start,
    page.attempt,
    readSearch,
    readDsh,
    dshSid,
  ]);

  const more = !dsh && results.next > 0 && results.next < ids.length;
  const advance = () => setPage({ key, start: results.retry ? start : results.next, attempt: page.attempt + 1 });
  const resume = !dsh && snapshot.key === key && !snapshot.loading && !snapshot.retry && snapshot.next
    ? snapshot : undefined;
  return { ...results, more, advance, resume };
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
