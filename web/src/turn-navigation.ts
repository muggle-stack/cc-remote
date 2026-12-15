import type { Turn } from "./domain/conversation.ts";
import type { HistoryBrowsePage } from "./history-browse.ts";
import { finalTextBlocks } from "./process-blocks.ts";
import type { TurnNavigationPage } from "./protocol.ts";

export const TURN_NAVIGATION_LATEST = "turn-navigation:latest";
const TURN_NAVIGATION_PAGE_PREFIX = "turn-navigation:before:";
const TURN_NAVIGATION_INDEXED_PAGE_PREFIX = "turn-navigation:indexed:";

export type TurnIdentity = Pick<Turn, "id" | "historyTurnId" | "clientMsgId">;

export interface TurnNavigationMark extends TurnIdentity {
  question: string;
  answer: string;
  before: string | null;
}

interface IndexedPage {
  marks: TurnNavigationMark[];
  older: string | null;
  newerPageKey: string;
  limit?: number;
}

interface OlderNavigationWindow {
  marks: TurnNavigationMark[];
  before: string | null;
  newerPageKey: string;
}

export function turnNavigationPageKey(before: string, limit?: number): string {
  return limit == null ? TURN_NAVIGATION_PAGE_PREFIX + before
    : `${TURN_NAVIGATION_INDEXED_PAGE_PREFIX}${limit}:${before}`;
}

export function turnNavigationPageCursor(pageKey: string): string | null {
  if (pageKey.startsWith(TURN_NAVIGATION_INDEXED_PAGE_PREFIX)) {
    const endOfLimit = pageKey.indexOf(":", TURN_NAVIGATION_INDEXED_PAGE_PREFIX.length);
    return endOfLimit < 0 ? null : pageKey.slice(endOfLimit + 1);
  }
  return pageKey.startsWith(TURN_NAVIGATION_PAGE_PREFIX)
    ? pageKey.slice(TURN_NAVIGATION_PAGE_PREFIX.length) : null;
}

function excerpt(value: string, length: number): string {
  return value.trimStart().slice(0, length).replace(/[\uD800-\uDBFF]$/, "").replace(/\s+/g, " ").trimEnd();
}

export function turnNavigationMark(turn: Turn, before: string | null): TurnNavigationMark | null {
  const question = turn.prompt ? excerpt(turn.prompt, 180) : "";
  const attachment = turn.files?.length || turn.imageRefs?.length || turn.images?.length
    || turn.detailReasons?.includes("image_deferred");
  if (!question && !attachment) return null;
  const answer = finalTextBlocks(turn.blocks).filter(block =>
    !block.background && block.delivery !== "async" && block.text.trim()).at(-1);
  return {
    id: turn.id,
    historyTurnId: turn.historyTurnId,
    clientMsgId: turn.clientMsgId,
    question: question || "图片或附件",
    answer: answer ? excerpt(answer.text, 320) : turn.done ? "打开原文查看回复" : "正在回复…",
    before,
  };
}

export function matchesNavigationTurn(left: TurnIdentity, right: TurnIdentity): boolean {
  const ids = [right.id, right.historyTurnId, right.clientMsgId];
  return [left.id, left.historyTurnId, left.clientMsgId].some(id => id && ids.includes(id));
}

/** Browsing the ruler keeps short excerpts and page cursors. Full summary
 * pages share the existing history cache; retain a few for immediate clicks. */
export class TurnNavigationIndex {
  private readonly pages = new Map<string, Map<string, IndexedPage>>();
  private readonly recent = new Map<string, HistoryBrowsePage>();
  private readonly complete = new Map<string, { cursor: string; result: OlderNavigationWindow }>();
  private window: { scope: string; cursor: string | null; result: OlderNavigationWindow } | null = null;

  clear(): void {
    this.pages.clear();
    this.recent.clear();
    this.complete.clear();
    this.window = null;
  }

  page(scope: string, pageKey: string): HistoryBrowsePage | undefined {
    return this.recent.get(JSON.stringify([scope, pageKey]));
  }

  newerPageKey(scope: string, before: string): string | undefined {
    return this.pages.get(scope)?.get(before)?.newerPageKey;
  }

  limit(scope: string, before: string): number | undefined {
    return this.pages.get(scope)?.get(before)?.limit;
  }

  isComplete(scope: string, cursor?: string): boolean {
    const complete = this.complete.get(scope);
    return complete != null && (cursor == null || complete.cursor === cursor);
  }

  install(scope: string, cursor: string, positions: readonly TurnNavigationPage[]): void {
    const pages = new Map<string, IndexedPage>();
    let previous: IndexedPage | undefined;
    let newerPageKey = TURN_NAVIGATION_LATEST;
    for (const piece of positions) {
      let page = pages.get(piece.before);
      if (!page) {
        page = { marks: [], older: null, newerPageKey, limit: piece.limit };
        pages.set(piece.before, page);
        if (previous) previous.older = piece.before;
        previous = page;
        newerPageKey = turnNavigationPageKey(piece.before, piece.limit);
      }
      for (const entry of piece.entries) {
        page.marks.push({ id: entry.id, clientMsgId: entry.client_msg_id ?? undefined,
          question: entry.question, answer: entry.answer || "打开原文查看回复", before: piece.before });
      }
    }
    const marks = [...pages.values()].reverse().flatMap(page => page.marks);
    this.complete.set(scope, { cursor, result: { marks, before: null,
      newerPageKey: TURN_NAVIGATION_LATEST } });
    // A jump already using the former index can still follow its page links
    // after the live history window rotates. Retain links without old excerpts.
    let previousLinks = Math.max(64, pages.size);
    for (const [before, page] of this.pages.get(scope) ?? []) {
      if (pages.has(before)) continue;
      pages.set(before, { ...page, marks: [] });
      if (--previousLinks === 0) break;
    }
    this.store(scope, pages);
    this.window = null;
  }

  private store(scope: string, pages: Map<string, IndexedPage>): void {
    this.pages.delete(scope);
    this.pages.set(scope, pages);
    if (this.pages.size > 6) {
      const oldest = this.pages.keys().next().value!;
      this.pages.delete(oldest);
      this.complete.delete(oldest);
    }
  }

  put(scope: string, before: string, page: HistoryBrowsePage): void {
    this.window = null;
    const indexed = this.pages.get(scope) ?? new Map<string, IndexedPage>();
    this.store(scope, indexed);
    if (!indexed.has(before)) indexed.set(before, {
      marks: page.turns.flatMap(turn => turnNavigationMark(turn, before) ?? []),
      older: page.hasOlder ? page.olderCursor ?? null : null,
      newerPageKey: page.newerPageKey ?? TURN_NAVIGATION_LATEST,
    });
    const key = JSON.stringify([scope, page.pageKey]);
    this.recent.delete(key);
    this.recent.set(key, page);
    if (this.recent.size > 4) this.recent.delete(this.recent.keys().next().value!);
  }

  older(scope: string, firstCursor: string | null): OlderNavigationWindow {
    const complete = this.complete.get(scope);
    if (complete) return complete.result;
    if (this.window?.scope === scope && this.window.cursor === firstCursor) return this.window.result;
    const indexed = this.pages.get(scope);
    const pages: IndexedPage[] = [];
    const seen = new Set<string>();
    let before = firstCursor;
    let newerPageKey = TURN_NAVIGATION_LATEST;
    while (before && !seen.has(before)) {
      const page = indexed?.get(before);
      if (!page) break;
      seen.add(before);
      pages.push(page);
      newerPageKey = turnNavigationPageKey(before);
      before = page.older;
    }
    const result = { marks: pages.reverse().flatMap(page => page.marks),
      before: before && !seen.has(before) ? before : null, newerPageKey };
    this.window = { scope, cursor: firstCursor, result };
    return result;
  }

  find(scope: string, matches: (turn: TurnIdentity) => boolean): TurnNavigationMark | undefined {
    const pages = this.pages.get(scope);
    if (!pages) return;
    for (const page of pages.values()) {
      const mark = page.marks.find(matches);
      if (mark) return mark;
    }
  }
}

export function mergeTurnNavigationMarks(
  older: readonly TurnNavigationMark[], newer: readonly TurnNavigationMark[],
): TurnNavigationMark[] {
  const seen = new Set<string>();
  return [...older, ...newer].reverse().filter(mark => {
    const aliases = [mark.id, mark.historyTurnId, mark.clientMsgId];
    const duplicate = aliases.some(id => !!id && seen.has(id));
    for (const id of aliases) if (id) seen.add(id);
    return !duplicate;
  }).reverse();
}
