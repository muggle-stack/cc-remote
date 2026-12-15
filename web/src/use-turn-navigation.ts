import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Turn } from "./domain/conversation";
import { canonicalTurnId, type HistoryBrowsePage } from "./history-browse";
import type { HistoryPageCache, HistoryPageCacheScope } from "./history-page-cache";
import { mergeHistoryPageCopies } from "./history-merge";
import { summaryHistoryTurns } from "./history-summary";
import type { History, TurnNavigationPage } from "./protocol";
import {
  matchesNavigationTurn,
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

export function useNavigationArchive(
  source: TurnNavigationSource | null,
  anchor: string | null,
  cache: HistoryPageCache,
  request: (source: TurnNavigationSource, before: string) => Promise<Turn[] | null>,
  connected: boolean,
) {
  const [loaded, setLoaded] = useState<{ key: string; turns: Turn[] } | null>(null);
  const [failed, setFailed] = useState<{ key: string; anchor: string } | null>(null);
  const [attempt, setAttempt] = useState(0);
  const archive = useMemo(() => {
    if (!source || !anchor || loaded?.key !== source.key) return null;
    return loaded.turns.some(turn => turn.id === anchor || turn.historyTurnId === anchor
        || turn.clientMsgId === anchor) ? loaded.turns : null;
  }, [source, anchor, loaded]);

  useEffect(() => {
    if (!source) {
      if (loaded) setLoaded(null);
      return;
    }
    if (!anchor || archive) return;
    let cancelled = false;
    const pageKey = `complete-navigation:${source.key}`;
    const containsAnchor = (turns: readonly Turn[]) => turns.some(turn =>
      turn.id === anchor || turn.historyTurnId === anchor || turn.clientMsgId === anchor);
    void (async () => {
      const cached = await cache.getPage(source.cacheScope, pageKey);
      if (cancelled) return;
      if (cached && containsAnchor(cached.turns)) {
        setLoaded({ key: source.key, turns: [...cached.turns] });
        return;
      }
      if (!connected) return;
      setFailed(null);
      const turns = await request(source, anchor).catch(() => null);
      if (cancelled) return;
      if (!turns || !containsAnchor(turns)) {
        setFailed({ key: source.key, anchor });
        return;
      }
      setLoaded({ key: source.key, turns });
      void cache.putPage(source.cacheScope, {
        pageKey, turns, hasOlder: false, hasNewer: false, olderCursor: null,
        newerPageKey: null, isLatest: false,
      }, true);
    })();
    return () => { cancelled = true; };
  }, [source, anchor, archive, cache, request, connected, loaded, attempt]);
  return {
    turns: archive,
    failed: !archive && connected && !!source && failed?.key === source.key && failed.anchor === anchor,
    retry: () => {
      setFailed(null);
      setAttempt(current => current + 1);
    },
  };
}

/** Preserve native order and let live lifecycle/detail enrich archived rows. */
export function mergeNavigationArchive(
  archive: readonly Turn[], current: readonly Turn[],
): Turn[] {
  const exact = new Map(archive.map(turn => [canonicalTurnId(turn), turn]));
  return mergeHistoryPageCopies([...archive, ...current], "first").flatMap(turn => {
    if (!turn) return [];
    const original = exact.get(canonicalTurnId(turn));
    if (!original || !turn.done || turn.detailLoaded
        || !turn.detailReasons?.some(reason => reason === "prompt_truncated" || reason === "answer_truncated")) {
      return [turn];
    }
    return [{
      ...turn,
      prompt: turn.detailReasons.includes("prompt_truncated") ? original.prompt : turn.prompt,
      blocks: turn.detailReasons.includes("answer_truncated")
        ? [...turn.blocks.filter(block => block.kind !== "text" || block.channel !== "final"),
          ...original.blocks.filter(block => block.kind === "text" && block.channel === "final")]
        : turn.blocks,
      detailReasons: turn.detailReasons.filter(reason =>
        reason !== "prompt_truncated" && reason !== "answer_truncated"),
    }];
  });
}

export function useTurnNavigation(
  source: TurnNavigationSource | null,
  before: string | null,
  cache: HistoryPageCache,
  request: (source: TurnNavigationSource, before: string, limit?: number) => Promise<History | null>,
  requestIndex: (source: TurnNavigationSource, before: string) => Promise<TurnNavigationResult>,
  readyToRequest: boolean,
) {
  const [index] = useState(() => new TurnNavigationIndex());
  const [indexState, setIndexState] = useState<{
    key: string; before: string; status: "loading" | "error" | "unsupported";
  } | null>(null);
  const pendingIndex = useRef<{ key: string } | null>(null);
  const wasReady = useRef(readyToRequest);
  const reads = useRef(new Map<string, Promise<HistoryBrowsePage | null>>());
  const cacheEpoch = useRef(0);
  const current = useRef(source);
  current.current = source;
  const sourceKey = source?.key;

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
    reads.current.clear();
    pendingIndex.current = null;
    setIndexState(null);
  }, [index]);

  return {
    loading: !!sourceKey && indexStatus === "loading" && !index.isComplete(sourceKey),
    resolve,
    readIndexedPage,
    find: (predicate: (turn: TurnIdentity) => boolean) => sourceKey ? index.find(sourceKey, predicate) : undefined,
    clear,
  };
}
