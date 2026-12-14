import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import type { Turn } from "./domain/conversation";
import { canonicalTurnId, type HistoryBrowsePage } from "./history-browse";
import type { HistoryPageCache, HistoryPageCacheScope } from "./history-page-cache";
import { summaryHistoryTurns } from "./history-summary";
import type { History, TurnNavigationPage } from "./protocol";
import {
  mergeTurnNavigationMarks, matchesNavigationTurn, turnNavigationMark,
  turnNavigationPageCursor, turnNavigationPageKey, TurnNavigationIndex,
  type TurnIdentity, type TurnNavigationMark,
} from "./turn-navigation";

export interface TurnNavigationSource {
  key: string;
  scopeKey: string;
  cacheScope: HistoryPageCacheScope;
  generation: string | null;
}

export type TurnNavigationResult =
  | { status: "ready"; pages: readonly TurnNavigationPage[] }
  | { status: "unsupported" | "error" };

export function useTurnNavigation(
  source: TurnNavigationSource | null,
  head: readonly Turn[],
  before: string | null,
  cache: HistoryPageCache,
  request: (source: TurnNavigationSource, before: string, limit?: number) => Promise<History | null>,
  requestIndex: (source: TurnNavigationSource, before: string) => Promise<TurnNavigationResult>,
  readyToRequest: boolean,
) {
  const [index] = useState(() => new TurnNavigationIndex());
  const [, bump] = useReducer((value: number) => value + 1, 0);
  const [errorKey, setErrorKey] = useState<string | null>(null);
  const [indexState, setIndexState] = useState<{
    key: string; before: string; status: "loading" | "error" | "unsupported";
  } | null>(null);
  const pendingIndex = useRef<{ key: string } | null>(null);
  const wasReady = useRef(readyToRequest);
  const loading = useRef(new Map<string, Promise<HistoryBrowsePage | null>>());
  const reads = useRef(new Map<string, Promise<HistoryBrowsePage | null>>());
  const cacheEpoch = useRef(0);
  const current = useRef(source);
  current.current = source;
  const sourceKey = source?.key;

  const older = index.older(sourceKey ?? "", before);
  const newest = useMemo(() => head.flatMap(turn => turnNavigationMark(turn, null) ?? []), [head]);
  const marks = useMemo(() => mergeTurnNavigationMarks(older.marks, newest), [older, newest]);
  const indexStatus = indexState?.key === sourceKey
      && (indexState?.status !== "error" || indexState.before === before)
    ? indexState?.status : undefined;

  const startIndex = useCallback(() => {
    if (!source || !before || !readyToRequest || index.isComplete(source.key, before)
        || pendingIndex.current?.key === source.key) return;
    const request = { key: source.key, before };
    pendingIndex.current = request;
    setIndexState({ ...request, status: "loading" });
    void requestIndex(source, before).then(result => {
      if (pendingIndex.current !== request) return;
      pendingIndex.current = null;
      if (result.status === "ready") {
        index.install(source.key, before, result.pages);
        setIndexState(null);
      } else {
        setIndexState({ ...request, status: result.status });
      }
    });
  }, [before, index, readyToRequest, requestIndex, source]);

  useEffect(() => {
    const resumed = readyToRequest && !wasReady.current;
    wasReady.current = readyToRequest;
    if (!indexStatus || (resumed && indexStatus === "error")) startIndex();
  }, [indexStatus, readyToRequest, startIndex]);

  const readPage = useCallback((authority: TurnNavigationSource, cursor: string, newerPageKey: string, limit?: number) => {
    const pageKey = turnNavigationPageKey(cursor, limit);
    const ready = index.page(authority.key, pageKey);
    if (ready) return Promise.resolve(ready);
    const key = JSON.stringify([authority.key, pageKey]);
    const pending = reads.current.get(key);
    if (pending) return pending;
    const epoch = cacheEpoch.current;
    const stillCurrent = () => cacheEpoch.current === epoch && current.current?.key === authority.key;
    const task = (async (): Promise<HistoryBrowsePage | null> => {
      const saved = await cache.getPage(authority.cacheScope, pageKey);
      if (!stillCurrent()) return null;
      if (saved) {
        const page = { ...saved, hasNewer: true, newerPageKey };
        index.put(authority.key, cursor, page);
        return page;
      }
      const history = await request(authority, cursor, limit);
      if (!history || !stillCurrent()) return null;
      const turns = summaryHistoryTurns(history);
      if (!turns) return null;
      const oldest = history.oldest_id ?? (turns[0] ? canonicalTurnId(turns[0]) : null);
      const page: HistoryBrowsePage = {
        pageKey, turns, olderCursor: oldest,
        hasOlder: history.has_more && !!oldest && cursor !== oldest,
        hasNewer: true, newerPageKey,
      };
      index.put(authority.key, cursor, page);
      void cache.putPage(authority.cacheScope, page);
      return page;
    })().finally(() => {
      if (reads.current.get(key) === task) reads.current.delete(key);
    });
    reads.current.set(key, task);
    return task;
  }, [cache, index, request]);

  const loadOlder = useCallback(() => {
    if (indexStatus !== "unsupported") {
      if (indexStatus !== "loading") startIndex();
      return;
    }
    const cursor = older.before;
    if (!source || !cursor || loading.current.has(source.key)) return;
    const task = readPage(source, cursor, older.newerPageKey);
    loading.current.set(source.key, task);
    setErrorKey(null);
    bump();
    void task.then(page => {
      if (loading.current.get(source.key) !== task) return;
      loading.current.delete(source.key);
      if (current.current?.key !== source.key) return;
      if (!page) setErrorKey(source.key);
      bump();
    });
  }, [indexStatus, older, readPage, source, startIndex]);

  const readIndexedPage = useCallback((pageKey: string) => {
    const authority = current.current;
    const cursor = turnNavigationPageCursor(pageKey);
    const newerPageKey = authority && cursor ? index.newerPageKey(authority.key, cursor) : null;
    const limit = authority && cursor ? index.limit(authority.key, cursor) : undefined;
    return authority && cursor && newerPageKey && turnNavigationPageKey(cursor, limit) === pageKey
      ? readPage(authority, cursor, newerPageKey, limit) : Promise.resolve(null);
  }, [index, readPage]);

  const resolve = useCallback(async (mark: TurnNavigationMark) => {
    const key = current.current?.key;
    if (!key || !mark.before) return null;
    const page = await readIndexedPage(turnNavigationPageKey(mark.before, index.limit(key, mark.before)));
    if (!page || current.current?.key !== key) return null;
    const turn = page.turns.find(candidate => matchesNavigationTurn(mark, candidate));
    return turn ? { page, turn } : null;
  }, [index, readIndexedPage]);

  const clear = useCallback(() => {
    cacheEpoch.current += 1;
    index.clear();
    loading.current.clear();
    reads.current.clear();
    pendingIndex.current = null;
    setIndexState(null);
    setErrorKey(null);
    bump();
  }, [index]);

  return {
    marks,
    hasOlder: !!source && !!older.before,
    loading: !!sourceKey && ((indexStatus === "loading" && !index.isComplete(sourceKey))
      || loading.current.has(sourceKey)),
    error: indexStatus === "error" || errorKey === sourceKey,
    paged: indexStatus === "unsupported",
    loadOlder,
    resolve,
    readIndexedPage,
    find: (predicate: (turn: TurnIdentity) => boolean) => sourceKey ? index.find(sourceKey, predicate) : undefined,
    clear,
  };
}
