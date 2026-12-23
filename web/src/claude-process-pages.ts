import type { Block, Turn } from "./domain/conversation";
import type { ResponseProcessSummary } from "./protocol";
import { useEffect, useEffectEvent, Component, useRef, type RefObject, type ReactNode } from "react";

// Bound speculative reads separately from the sliding detail cache. A page
// may contain hundreds of wire groups but only one visible activity.
const AUTO_PAGES = 8;
const AUTO_CHARS = 8 * 1024 * 1024;

type PageSide = "older" | "newer";
export interface ProcessPages {
  older?: string;
  newer?: string;
  automatic?: PageSide;
  stalled?: string;
}

export interface ViewportPages extends ProcessPages {
  read: (cursor: string) => void;
  loading: boolean;
  error: boolean;
}

function identity(block: Block) {
  return block.kind === "text" ? block.message_id
    : block.kind === "tool" ? block.tool_use_id : block.item_id;
}

/** Cursors are native-turn-wide. A completed continuation whose first
 * block is already present must not fetch the previous response. */
export function claudeProcessPages(
  turn: Turn, summary: ResponseProcessSummary | undefined, items: Block[],
): ProcessPages {
  const projection = turn.detailProjection;
  const older = (turn.detailHasMore && turn.detailOldestCursor) || undefined;
  const newer = (turn.detailHasNewer && turn.detailNewerCursor) || undefined;
  if (!older && !newer) return {};
  if (summary && projection?.segments.length) {
    const count = items.filter(item => item.kind !== "text" || item.delivery !== "async").length;
    if (count >= summary.itemCount || (summary.background && !newer
        && items.some(item => identity(item) === summary.id))) return {};
  }
  const limited = projection?.capped || newer || (projection && (projection.segments.length >= AUTO_PAGES
    || projection.segments.reduce((sum, part) => sum + part.encodedChars, 0) >= AUTO_CHARS));
  // A page of envelopes/other responses alone leaves no scroll target.
  // For a window moved past a continuation, use its native time boundary.
  const start = summary?.startedTs;
  const afterWindow = !items.length && start != null && projection?.blocks.length
    && projection.blocks.every(item => item.startedTs != null && item.startedTs < start);
  const automatic = !items.length && newer && (!older || afterWindow) ? "newer"
    : older && (!limited || !items.length) ? "older" : undefined;
  const cursor = automatic === "older" ? older : automatic === "newer" ? newer : undefined;
  // Do not cycle over the same cursor, or chase another open response
  // indefinitely if an entire cache window contains none of this one.
  if (cursor && (projection?.capped || projection?.segments.some(page => page.before === cursor))) {
    return { older, newer, stalled: cursor };
  }
  return { older, newer, automatic };
}

// Keep the visible row still even when the opposite edge of a large window
// is evicted. A height delta alone is wrong when both ends change.
function readingAnchor(body: HTMLElement) {
  const rows = body.firstElementChild?.children;
  if (!rows?.length) return;
  const top = body.getBoundingClientRect().top;
  let lo = 0, hi = rows.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (rows[mid].getBoundingClientRect().bottom < top) lo = mid + 1;
    else hi = mid;
  }
  const row = rows[lo];
  return { row, offset: row.getBoundingClientRect().top - top };
}

type ContentsProps = {
  viewport: RefObject<HTMLElement | null>;
  pages?: ViewportPages;
  children: ReactNode;
};

// Snapshot immediately before React inserts the page. A scroll event may
// still be queued, and the user may have moved since the read started.
export class ClaudePageContents extends Component<ContentsProps> {
  getSnapshotBeforeUpdate(prev: ContentsProps) {
    const body = this.props.viewport.current;
    if (!body || !prev.pages || (prev.pages.older === this.props.pages?.older
        && prev.pages.newer === this.props.pages?.newer)) return null;
    if (prev.pages.automatic && body.scrollTop <= 1) return null;
    return readingAnchor(body) ?? null;
  }
  componentDidUpdate(_prev: ContentsProps, _state: unknown, prior: ReturnType<typeof readingAnchor> | null) {
    const body = this.props.viewport.current;
    if (body && prior && body.contains(prior.row)) {
      body.scrollTop += prior.row.getBoundingClientRect().top
        - body.getBoundingClientRect().top - prior.offset;
    }
  }
  render() { return this.props.children; }
}

export function useClaudeProcessPages(ref: RefObject<HTMLElement | null>, pages?: ViewportPages) {
  const { older, newer, automatic, loading, error } = pages ?? {};
  const requested = useRef<string | undefined>(undefined);
  const read = useEffectEvent((cursor: string) => {
    if (!pages || pages.loading || pages.error || requested.current === cursor) return;
    requested.current = cursor;
    pages.read(cursor);
  });

  useEffect(() => {
    const body = ref.current;
    if (requested.current !== older && requested.current !== newer) requested.current = undefined;
    if (!body || error || (!older && !newer)) return;
    const next = automatic === "older" ? older : automatic === "newer" ? newer : undefined;
    if (next) read(next);
    // A single collapsed group can fit without a scrollbar. Accept an
    // explicit gesture at the edge as well as scrolling toward that edge.
    const edge = (delta: number, event?: Event) => {
      const cursor = delta < 0 ? older : delta > 0 ? newer : undefined;
      if (!cursor) return;
      const distance = delta < 0 ? body.scrollTop : body.scrollHeight - body.scrollTop - body.clientHeight;
      // Keep a gesture aimed at an unloaded page here, including while
      // waiting for it. The opposite direction may already be a real edge.
      if (distance <= 1 && event?.cancelable) event.preventDefault();
      if (distance <= 80 && !next && !loading) read(cursor);
    };
    let last = body.scrollTop;
    const scroll = () => {
      edge(body.scrollTop - last);
      last = body.scrollTop;
    };
    const wheel = (e: WheelEvent) => {
      if (e.ctrlKey || e.defaultPrevented || Math.abs(e.deltaX) > Math.abs(e.deltaY) || (e.target instanceof Element
          && e.target.closest("pre, .dsh-command-output"))) return;
      edge(e.deltaY, e);
    };
    let start: Touch | undefined;
    const touch = (e: TouchEvent) => {
      start = e.touches.length === 1 && !(e.target instanceof Element
        && e.target.closest(".dsh-command-output")) ? e.touches[0] : undefined;
    };
    const move = (e: TouchEvent) => {
      if (!start || e.touches.length !== 1 || e.defaultPrevented) return;
      const delta = start.clientY - e.touches[0].clientY;
      if (Math.abs(delta) > Math.max(8, Math.abs(start.clientX - e.touches[0].clientX))) edge(delta, e);
    };
    const key = (e: KeyboardEvent) => {
      if (e.target !== body) return;
      if (e.key === " ") edge(e.shiftKey ? -1 : 1, e);
      if (["ArrowUp", "PageUp", "Home"].includes(e.key)) edge(-1, e);
      if (["ArrowDown", "PageDown", "End"].includes(e.key)) edge(1, e);
    };
    const controller = new AbortController();
    const options = { signal: controller.signal, passive: true };
    body.addEventListener("scroll", scroll, options);
    const cancelable = { signal: controller.signal, passive: false };
    body.addEventListener("wheel", wheel, cancelable);
    body.addEventListener("touchstart", touch, options);
    body.addEventListener("touchmove", move, cancelable);
    body.addEventListener("keydown", key, cancelable);
    return () => controller.abort();
  }, [ref, older, newer, automatic, loading, error]);
}
