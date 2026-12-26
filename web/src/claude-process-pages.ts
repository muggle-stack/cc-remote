import type { Block, Turn } from "./domain/conversation";
import type { ResponseProcessSummary } from "./protocol";
import { processReadingRow, resolveProcessItem } from "./reading-position.ts";
import { measureBottom } from "./scroll-follow.ts";
import { useEffect, useEffectEvent, useLayoutEffect, Component, useRef, type RefObject, type ReactNode } from "react";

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
function scrollOwner(body: HTMLElement, full?: boolean) {
  return full ? body.closest<HTMLElement>(".thread,.agent-detail-scroll,.proc-inside,.btw-body") ?? body : body;
}

export type BeginProcessRead = () => ((resume?: boolean) => void) | undefined;

// A manual expansion starts at the clicked header, even at the live tail.
// Only folding a pinned header transfers it back to the top of the thread.
export function useProcessFold(
  open: boolean, sticky: boolean, live: boolean, onRead?: BeginProcessRead,
  onRestore?: (section: HTMLElement) => void,
) {
  const pending = useRef<{
    section: HTMLElement; owner: HTMLElement; top: number; tail: boolean;
  } | null>(null);
  const release = useRef<ReturnType<BeginProcessRead>>(undefined);

  useLayoutEffect(() => () => release.current?.(false), []);
  useLayoutEffect(() => {
    const move = pending.current;
    pending.current = null;
    if (move && move.owner.contains(move.section)) {
      const { owner, section, top, tail } = move;
      if (tail) {
        owner.scrollTop = owner.scrollHeight;
      } else {
        const delta = section.getBoundingClientRect().top - owner.getBoundingClientRect().top - top;
        if (Math.abs(delta) > 0.5) owner.scrollTop += delta;
      }
      onRestore?.(section);
    }
    if (!open) {
      // A short fold may clamp back to the tail. Never scroll past a
      // longer answer or resume on an automatic collapse.
      release.current?.(!!move && measureBottom(move.owner).atBottom);
      release.current = undefined;
    }
  }, [open, onRestore]);

  return (button: HTMLElement) => {
    if (!sticky && !onRead) return;
    const section = button.closest<HTMLElement>(".turn-process");
    if (!section) return;
    const owner = scrollOwner(section, true);
    if (owner === section) return;
    if (!open) release.current = onRead?.();
    const top = section.getBoundingClientRect().top - owner.getBoundingClientRect().top;
    const pinned = open && sticky && top < 0;
    pending.current = {
      section, owner, top: pinned ? 0 : top,
      tail: pinned && live && measureBottom(owner).atBottom,
    };
  };
}

function readingAnchor(body: HTMLElement, full: boolean, switching: boolean) {
  // On a layout switch both snapshots use the outer scrollport, even if
  // one side also has a local scrollbar. Only one visible turn owns it.
  const owner = scrollOwner(body, switching || full);
  const view = owner.getBoundingClientRect();
  const rect = body.getBoundingClientRect();
  if (!rect.height || rect.bottom <= view.top || rect.top >= view.bottom) return;
  if (switching && owner !== body) {
    const visible = (r: DOMRect) => Math.min(r.bottom, view.bottom) - Math.max(r.top, view.top);
    for (const other of owner.querySelectorAll<HTMLElement>(".claude-process-viewport")) {
      if (other === body || scrollOwner(other, true) !== owner) continue;
      const diff = visible(other.getBoundingClientRect()) - visible(rect);
      if (diff > 0 || (diff === 0 && (other.compareDocumentPosition(body) & Node.DOCUMENT_POSITION_FOLLOWING))) return;
    }
  }
  const top = Math.max(view.top, rect.top);
  // The outer range may shrink to zero before componentDidUpdate. Keep
  // the middle of the reading area inside the shorter viewport.
  const focus = switching ? (top + Math.min(view.bottom, rect.bottom)) / 2 : top;
  const row = processReadingRow(body, focus);
  if (row) return { row, owner, switching, focus: focus - view.top, offset: row.getBoundingClientRect().top - view.top };
}

type ContentsProps = {
  viewport: RefObject<HTMLElement | null>;
  onRestore?: () => void;
  full?: boolean;
  pages?: ViewportPages;
  children: ReactNode;
};

// Snapshot immediately before React inserts the page. A scroll event may
// still be queued, and the user may have moved since the read started.
export class ClaudePageContents extends Component<ContentsProps> {
  getSnapshotBeforeUpdate(prev: ContentsProps) {
    const body = this.props.viewport.current;
    if (!body) return null;
    if (prev.full === this.props.full) {
      if (!prev.pages || (prev.pages.older === this.props.pages?.older
          && prev.pages.newer === this.props.pages?.newer)) return null;
      if (prev.pages.automatic) {
        // While the header is still in view, filling the beginning of the
        // process should not drag it up to keep the first partial row still.
        const section = prev.full && body.closest(".turn-process");
        const atStart = section
          ? section.getBoundingClientRect().top >= scrollOwner(body, true).getBoundingClientRect().top - 1
          : body.scrollTop <= 1;
        if (atStart && !body.querySelector("details[open]")) return null;
      }
    }
    return readingAnchor(body, !!prev.full, prev.full !== this.props.full) ?? null;
  }
  componentDidUpdate(_prev: ContentsProps, _state: unknown, prior: ReturnType<typeof readingAnchor> | null) {
    const body = this.props.viewport.current;
    if (!body || !prior) return;
    const row = resolveProcessItem(body, prior.row);
    if (!row) return;
    const { owner, offset } = prior;
    if (prior.switching && !this.props.full) {
      // Place the window first and account for the browser clamping either
      // scroll range. Only the remaining displacement belongs to the thread.
      owner.scrollTop += body.getBoundingClientRect().top - owner.getBoundingClientRect().top
        + body.clientHeight / 2 - prior.focus;
      body.scrollTop += row.getBoundingClientRect().top - owner.getBoundingClientRect().top - offset;
    }
    owner.scrollTop += row.getBoundingClientRect().top - owner.getBoundingClientRect().top - offset;
    if (body !== owner) this.props.onRestore?.();
  }
  render() { return this.props.children; }
}

export function useClaudeProcessPages(ref: RefObject<HTMLElement | null>, pages?: ViewportPages, full = false) {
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
    const owner = scrollOwner(body, full);
    const next = automatic === "older" ? older : automatic === "newer" ? newer : undefined;
    if (next) read(next);
    // A single collapsed group can fit without a scrollbar. Accept an
    // explicit gesture at the edge as well as scrolling toward that edge.
    const edge = (delta: number, event?: Event) => {
      const cursor = delta < 0 ? older : delta > 0 ? newer : undefined;
      if (!cursor) return;
      if (full) {
        // The timeline participates in the outer scroll. Only read for an
        // edge of this process near the visible part of that scrollport.
        const view = owner.getBoundingClientRect(), rect = body.getBoundingClientRect();
        const near = delta < 0 ? rect.top >= view.top - 96 : rect.bottom <= view.bottom + 96;
        if (near && rect.top < view.bottom && rect.bottom > view.top && !next && !loading) read(cursor);
        return;
      }
      const distance = delta < 0 ? body.scrollTop : body.scrollHeight - body.scrollTop - body.clientHeight;
      // Keep a gesture aimed at an unloaded page here, including while
      // waiting for it. The opposite direction may already be a real edge.
      if (distance <= 1 && event?.cancelable) event.preventDefault();
      if (distance <= 80 && !next && !loading) read(cursor);
    };
    let last = owner.scrollTop;
    const scroll = () => {
      edge(owner.scrollTop - last);
      last = owner.scrollTop;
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
    owner.addEventListener("scroll", scroll, options);
    const edgeOptions = { signal: controller.signal, passive: full };
    body.addEventListener("wheel", wheel, edgeOptions);
    body.addEventListener("touchstart", touch, options);
    body.addEventListener("touchmove", move, edgeOptions);
    body.addEventListener("keydown", key, edgeOptions);
    return () => controller.abort();
  }, [ref, older, newer, automatic, loading, error, full]);
}
