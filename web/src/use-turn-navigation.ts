import { startTransition } from "react";
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import type { TextBlock, Turn } from "./domain/conversation";
import { canonicalTurnId, type HistoryBrowsePage } from "./history-browse";
import type { HistoryPageCache, HistoryPageCacheScope } from "./history-page-cache";
import { mergeHistoryPageCopies, reconcileCodexFinals } from "./history-merge";
import { summaryHistoryTurns } from "./history-summary";
import type { History, TurnNavigationPage } from "./protocol";
import {
  matchesNavigationTurn, turnNavigationMark,
  turnNavigationPageCursor, turnNavigationPageKey, TurnNavigationIndex,
  type TurnIdentity, type TurnNavigationMark,
} from "./turn-navigation";

export const TOUCH_RAIL = "(hover: none), (pointer: coarse)";
const touchMedia = typeof window === "undefined" ? undefined : window.matchMedia(TOUCH_RAIL);
function subscribeTouchRail(update: () => void) {
  touchMedia?.addEventListener("change", update);
  return () => touchMedia?.removeEventListener("change", update);
}
export function useTouchRail() {
  return useSyncExternalStore(subscribeTouchRail, () => touchMedia?.matches ?? false, () => false);
}

/** A live delta replaces just its turn. Reuse excerpts for the unchanged rows. */
export function useTurnNavigationMarks(turns: readonly Turn[] | null | undefined) {
  const cache = useRef(new WeakMap<Turn, TurnNavigationMark | null>());
  return useMemo(() => turns?.flatMap(turn => {
    let mark = cache.current.get(turn);
    if (mark === undefined) {
      mark = turnNavigationMark(turn, null);
      cache.current.set(turn, mark);
    }
    return mark ?? [];
  }), [turns]);
}

export interface TurnNavigationSource {
  key: string;
  viewKey: string;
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
  // Older Codex archives marked summary-only turns as having no process.
  const prefix = source.cacheScope.engine === "codex" ? "complete-navigation:v6-summaries"
    : source.cacheScope.engine === "claude" ? "complete-navigation:question-owners" : "complete-navigation";
  return `${prefix}:${source.key}`;
}

function contiguousArchiveTail(archive: readonly Turn[], head: readonly Turn[]): Turn[] | null {
  const firstMissing = head.findIndex(turn => !containsArchiveAnchor(archive, canonicalTurnId(turn)));
  if (firstMissing < 0) return [];
  const tail = archive.at(-1);
  // The runtime may have retained old rows before the new head. Only overlap
  // with the *authoritative page* at the archive's tail proves adjacency.
  if (!tail || firstMissing === 0 || !matchesNavigationTurn(tail, head[firstMissing - 1])) return null;
  const extension = head.slice(firstMissing);
  return extension.some(turn => containsArchiveAnchor(archive, canonicalTurnId(turn))
    || turn.detailReasons?.includes("prompt_truncated")
    || turn.detailReasons?.includes("answer_truncated")) ? null : extension;
}

export function useNavigationArchive(
  source: TurnNavigationSource | null,
  anchor: string | null,
  currentTurns: readonly Turn[],
  head: readonly Turn[],
  cache: HistoryPageCache,
  request: (source: TurnNavigationSource, before: string) => Promise<Turn[] | "unsupported" | null>,
  connected: boolean,
) {
  const [loaded, setLoaded] = useState<{ key: string; viewKey: string; turns: Turn[] | null; verifyOpenTurns: boolean } | null>(null);
  const [failed, setFailed] = useState<{ key: string; requestKey: string } | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [verifiedKey, setVerifiedKey] = useState<string | null>(null);
  // Restore synchronously so the very first touch after switching sessions
  // can use the rail. Cached rows still have to match the authoritative head.
  const restored = useMemo(() => {
    if (!source) return null;
    const turns = cache.peekNavigationArchive(source.cacheScope, archivePageKey(source));
    return turns ? { key: source.key, viewKey: source.viewKey, turns, verifyOpenTurns: true } : null;
  }, [cache, source]);
  // Reuse only a verified in-memory index across additive aliases. Scope
  // every cache lookup, pending read and detail by the actual revision.
  const continued = useMemo(() => source && loaded?.turns && source.key !== loaded.key
      && source.viewKey === loaded.viewKey && source.viewKey === verifiedKey
    ? { ...loaded, key: source.key, verifyOpenTurns: true } : null,
  [source, loaded, verifiedKey]);
  const current = loaded?.key === source?.key ? loaded : continued ?? restored;
  const archive = anchor ? current?.turns ?? null : null;
  const extension = useMemo(() => {
    if (!archive || !anchor) return null;
    if (head.length) return contiguousArchiveTail(archive, head);
    return containsArchiveAnchor(archive, anchor) ? [] : null;
  }, [anchor, archive, head]);
  const complete = extension !== null;
  const visible = useMemo(() => archive && extension?.length
    ? [...archive, ...extension] : archive, [archive, extension]);

  useEffect(() => {
    const firstOpen = extension?.findIndex(turn => !turn.done) ?? -1;
    const completed = firstOpen < 0 ? extension : extension?.slice(0, firstOpen);
    if (current !== loaded || !archive || !completed?.length) return;
    // Advance the in-memory archive without rewriting its full IndexedDB
    // record on every normal turn. Live/open text remains owned by the runtime.
    setLoaded(previous => previous === current && previous
      ? { ...previous, turns: [...archive, ...completed] } : previous);
  }, [archive, current, extension, loaded]);

  useEffect(() => {
    if (!source || !archive || !complete) {
      setVerifiedKey(key => archive && key === source?.viewKey ? key : null);
      return;
    }
    setVerifiedKey(source.viewKey);
    cache.rememberNavigationArchive(source.cacheScope, archivePageKey(source), archive);
  }, [source, archive, cache, complete]);

  const install = useCallback((authority: TurnNavigationSource, turns: Turn[]) => {
    // Inserting a complete archive can rebase thousands of rows and marks.
    // Leave scrolling and the explicit latest control at input priority.
    startTransition(() => setLoaded({ key: authority.key, viewKey: authority.viewKey, turns, verifyOpenTurns: false }));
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
    if (current) {
      if (current !== loaded) setLoaded(current);
      return;
    }
    if (!anchor) return;
    let cancelled = false;
    void (async () => {
      const cached = await cache.getPage(source.cacheScope, archivePageKey(source));
      if (cancelled) return;
      setLoaded({ key: source.key, viewKey: source.viewKey, turns: cached ? [...cached.turns] : null, verifyOpenTurns: !!cached });
    })();
    return () => { cancelled = true; };
  }, [source, anchor, cache, current, loaded]);

  useEffect(() => {
    if (connected) return;
    setLoaded(previous => previous?.turns?.some(turn => !turn.done) && !previous.verifyOpenTurns
      ? { ...previous, verifyOpenTurns: true } : previous);
  }, [connected]);

  const openArchiveIds = useMemo(() => archive?.filter(turn => !turn.done).map(canonicalTurnId),
    [archive]);
  const verifyOpenTurns = current?.verifyOpenTurns;
  const openRefreshKey = useMemo(() => {
    if (!openArchiveIds?.length) return null;
    const current = new Map(currentTurns.map(turn => [canonicalTurnId(turn), turn.done]));
    const finished = openArchiveIds.filter(id => current.get(id) === true);
    if (finished.length) return JSON.stringify(finished);
    return verifyOpenTurns && openArchiveIds.some(id => !current.has(id))
      ? "open-turn-outside-current-page" : null;
  }, [openArchiveIds, currentTurns, verifyOpenTurns]);

  const newest = head.at(-1);
  const before = extension === null && newest ? canonicalTurnId(newest) : anchor;
  const requiredHead = useMemo(() => JSON.stringify(head.map(canonicalTurnId)), [head]);
  const requestKey = extension === null ? "head" : openRefreshKey;
  const cacheReady = current !== null;

  useEffect(() => {
    if (!source || !cacheReady || !before || !connected || requestKey === null) return;
    const required: string[] = JSON.parse(requiredHead);
    let cancelled = false;
    let timer: number | undefined;
    const delays = [1000, 3000];
    const read = async (retry: number) => {
      setFailed(null);
      const turns = await request(source, before).catch(() => null);
      if (cancelled) return;
      if (!turns || turns === "unsupported" || !containsArchiveAnchor(turns, before)
          || required.some(id => !containsArchiveAnchor(turns, id))) {
        setFailed({ key: source.key, requestKey });
        if (turns !== "unsupported" && retry < delays.length) {
          timer = window.setTimeout(() => void read(retry + 1), delays[retry]);
        }
        return;
      }
      install(source, turns);
    };
    void read(0);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [source, cacheReady, before, connected, requestKey, requiredHead, request, install, attempt]);

  return {
    turns: visible,
    complete,
    // A gap invalidates completeness, not the rows already verified and
    // displayed in this exact account, session, revision and generation.
    retained: !complete && !!archive && verifiedKey === source?.viewKey,
    restoring: !!current && current !== loaded && !continued,
    failed: connected && !!source && failed?.key === source.key && failed.requestKey === requestKey,
    retry: () => {
      setFailed(null);
      setAttempt(current => current + 1);
    },
  };
}

function completeFinalAnswers(original: Turn, merged: Turn): TextBlock[] {
  const answers = original.blocks.filter((block): block is TextBlock =>
    block.kind === "text" && block.channel === "final");
  const ids = new Set(answers.map(block => block.message_id));
  return merged.blocks.every(block =>
    block.kind !== "text" || block.channel !== "final" || ids.has(block.message_id)) ? answers : [];
}

/** Preserve native order and let live lifecycle/detail enrich archived rows. */
export function mergeNavigationArchive(
  archive: readonly Turn[], current: readonly Turn[], head: readonly Turn[],
  settledCodex = false,
): Turn[] {
  const exact = new Map(archive.map(turn => [canonicalTurnId(turn), turn]));
  if (settledCodex) {
    // Either copy may predate the retry. Prefer the fresh head for both,
    // and the archive for older rows outside that head.
    const latest = new Map(head.map(turn => [canonicalTurnId(turn), turn]));
    const reconcile = (turn: Turn) => {
      if (!turn.done) return turn;
      const key = canonicalTurnId(turn);
      const source = latest.get(key) ?? exact.get(key);
      return source && source !== turn ? reconcileCodexFinals(source, turn) : turn;
    };
    archive = archive.map(reconcile);
    current = current.map(reconcile);
  }
  // Older pages can supply all image references before the text archive arrives.
  // A partial page can also show a thumbnail. Keep an explicit deferral and
  // give the authoritative head the last word when the pages overlap.
  const completeImageRefs = new Map<string, NonNullable<Turn["imageRefs"]>>();
  for (const page of [current, head]) {
    for (const turn of page) {
      if (!turn.detailReasons) continue;
      if (turn.detailReasons.includes("image_deferred")) {
        completeImageRefs.delete(canonicalTurnId(turn));
      } else if (turn.imageRefs?.length) {
        completeImageRefs.set(canonicalTurnId(turn), turn.imageRefs);
      }
    }
  }
  const finished = new Set(current.filter(turn => turn.done).map(canonicalTurnId));
  const readable = archive.map(turn => !turn.done && finished.has(canonicalTurnId(turn))
    ? { ...turn, blocks: turn.blocks.filter(block => block.kind !== "text" || block.channel !== "final") }
    : turn);
  return mergeHistoryPageCopies([...readable, ...current], { archiveSize: readable.length }, {
    preserveCodexReceiptOrder: true,
  }).flatMap(turn => {
    if (!turn) return [];
    const original = exact.get(canonicalTurnId(turn));
    if (!original || !turn.done || turn.detailLoaded || !turn.detailReasons) return [turn];
    const restorePrompt = !!original.prompt && turn.detailReasons.includes("prompt_truncated")
      && !original.detailReasons?.includes("prompt_truncated");
    const archivedAnswer = turn.detailReasons.includes("answer_truncated") && original.done
      && !original.detailReasons?.includes("answer_truncated")
      ? completeFinalAnswers(original, turn) : [];
    const answersById = new Map(archivedAnswer.map(block => [block.message_id, block.text]));
    const restoreAnswer = archivedAnswer.length > 0 && archivedAnswer.every(block => block.done);
    const imageRefs = turn.detailReasons.includes("image_deferred")
      ? completeImageRefs.get(canonicalTurnId(turn)) : undefined;
    if (!restorePrompt && !restoreAnswer && !imageRefs) return [turn];
    return [{
      ...turn,
      ...(imageRefs ? { imageRefs, images: undefined } : {}),
      prompt: restorePrompt ? original.prompt : turn.prompt,
      blocks: restoreAnswer
        ? turn.blocks.map(block => {
          const text = block.kind === "text" ? answersById.get(block.message_id) : undefined;
          return block.kind === "text" && text != null ? { ...block, text } : block;
        }) : turn.blocks,
      detailReasons: turn.detailReasons.filter(reason =>
        !(restorePrompt && reason === "prompt_truncated")
        && !(restoreAnswer && reason === "answer_truncated")
        && !(imageRefs && reason === "image_deferred")),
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
