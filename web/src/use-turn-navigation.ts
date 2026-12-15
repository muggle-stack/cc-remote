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

function containsArchiveAnchor(turns: readonly Turn[], anchor: string): boolean {
  return turns.some(turn => turn.id === anchor || turn.historyTurnId === anchor || turn.clientMsgId === anchor);
}

function archivePageKey(source: TurnNavigationSource): string {
  // Older Codex archives omitted generated image cards.
  const prefix = source.cacheScope.engine === "codex" ? "complete-navigation:v2" : "complete-navigation";
  return `${prefix}:${source.key}`;
}

export function useNavigationArchive(
  source: TurnNavigationSource | null,
  anchor: string | null,
  currentTurns: readonly Turn[],
  cache: HistoryPageCache,
  request: (source: TurnNavigationSource, before: string) => Promise<Turn[] | null>,
  connected: boolean,
) {
  const [loaded, setLoaded] = useState<{ key: string; turns: Turn[]; verifyOpenTurns: boolean } | null>(null);
  const [failed, setFailed] = useState<{ key: string; anchor: string } | null>(null);
  const [attempt, setAttempt] = useState(0);
  const archive = useMemo(() => {
    if (!source || !anchor || loaded?.key !== source.key) return null;
    return containsArchiveAnchor(loaded.turns, anchor) ? loaded.turns : null;
  }, [source, anchor, loaded]);

  const install = useCallback((authority: TurnNavigationSource, turns: Turn[]) => {
    setLoaded({ key: authority.key, turns, verifyOpenTurns: false });
    void cache.putPage(authority.cacheScope, {
      pageKey: archivePageKey(authority), turns, hasOlder: false, hasNewer: false,
      olderCursor: null, newerPageKey: null, isLatest: false,
    }, true);
  }, [cache]);

  useEffect(() => {
    if (!source) {
      if (loaded) setLoaded(null);
      return;
    }
    if (!anchor || archive) return;
    let cancelled = false;
    void (async () => {
      const cached = await cache.getPage(source.cacheScope, archivePageKey(source));
      if (cancelled) return;
      if (cached && containsArchiveAnchor(cached.turns, anchor)) {
        setLoaded({ key: source.key, turns: [...cached.turns], verifyOpenTurns: true });
        return;
      }
      if (!connected) return;
      setFailed(null);
      const turns = await request(source, anchor).catch(() => null);
      if (cancelled) return;
      if (!turns || !containsArchiveAnchor(turns, anchor)) {
        setFailed({ key: source.key, anchor });
        return;
      }
      install(source, turns);
    })();
    return () => { cancelled = true; };
  }, [source, anchor, archive, cache, request, connected, loaded, attempt, install]);

  useEffect(() => {
    if (connected) return;
    setLoaded(previous => previous?.turns.some(turn => !turn.done) && !previous.verifyOpenTurns
      ? { ...previous, verifyOpenTurns: true } : previous);
  }, [connected]);

  const openArchiveIds = useMemo(() => archive?.filter(turn => !turn.done).map(canonicalTurnId),
    [archive]);
  const refreshKey = useMemo(() => {
    if (!openArchiveIds?.length) return null;
    const current = new Map(currentTurns.map(turn => [canonicalTurnId(turn), turn.done]));
    const finished = openArchiveIds.filter(id => current.get(id) === true);
    if (finished.length) return JSON.stringify(finished);
    return loaded?.verifyOpenTurns && openArchiveIds.some(id => !current.has(id))
      ? "open-turn-outside-current-page" : null;
  }, [openArchiveIds, currentTurns, loaded?.verifyOpenTurns]);

  useEffect(() => {
    // Keep previously browsable turns visible while refreshing a stale tail.
    if (!source || !anchor || !connected || refreshKey === null) return;
    let cancelled = false;
    void request(source, anchor).then(turns => {
      if (!cancelled && turns && containsArchiveAnchor(turns, anchor)) install(source, turns);
    }).catch(() => { /* The existing archive remains available for browsing. */ });
    return () => { cancelled = true; };
  }, [source, anchor, connected, refreshKey, request, install]);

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
  const finished = new Set(current.filter(turn => turn.done).map(canonicalTurnId));
  const readable = archive.map(turn => !turn.done && finished.has(canonicalTurnId(turn))
    ? { ...turn, blocks: turn.blocks.filter(block => block.kind !== "text" || block.channel !== "final") }
    : turn);
  return mergeHistoryPageCopies([...readable, ...current], "first").flatMap(turn => {
    if (!turn) return [];
    const original = exact.get(canonicalTurnId(turn));
    if (!original || !turn.done || turn.detailLoaded || !turn.detailReasons) return [turn];
    const restorePrompt = !!original.prompt && turn.detailReasons.includes("prompt_truncated")
      && !original.detailReasons?.includes("prompt_truncated");
    const archivedAnswer = turn.detailReasons.includes("answer_truncated") && original.done
      && !original.detailReasons?.includes("answer_truncated")
      ? original.blocks.filter(block => block.kind === "text" && block.channel === "final") : [];
    const restoreAnswer = archivedAnswer.length > 0 && archivedAnswer.every(block => block.done);
    if (!restorePrompt && !restoreAnswer) return [turn];
    return [{
      ...turn,
      prompt: restorePrompt ? original.prompt : turn.prompt,
      blocks: restoreAnswer
        ? [...turn.blocks.filter(block => block.kind !== "text" || block.channel !== "final"),
          ...archivedAnswer]
        : turn.blocks,
      detailReasons: turn.detailReasons.filter(reason =>
        !(restorePrompt && reason === "prompt_truncated")
        && !(restoreAnswer && reason === "answer_truncated")),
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
