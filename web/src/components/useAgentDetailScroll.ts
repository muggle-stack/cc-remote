import { useCallback, useLayoutEffect, useRef, type HTMLAttributes } from "react";
import type { AgentDetailRun } from "../agent-detail";
import { resolveProcessItem } from "../reading-position";
import {
  isAtHistoryEdge, OlderHistoryLoadGate, USER_SCROLL_INTENT_IDLE_MS, WHEEL_GESTURE_IDLE_MS,
} from "../scroll-follow";

type Direction = AgentDetailRun["direction"];
type Move = {
  direction: Direction; inputTop?: number; pages: AgentDetailRun["pages"];
  process?: HTMLElement; answer?: HTMLElement;
  start?: { node: HTMLElement; offset: number; height: number };
};

function firstItem(el: HTMLElement) {
  const first = el.querySelector<HTMLElement>(
    "[data-process-item], .process-activity, .process-commentary, .tool-group, .dsh-agent-prompt,"
    + " .agent-detail-content > .prose, .dsh-agent-turn > .prose");
  if (!first) return;
  // An open group can gain calls above its original first call.
  const node = first.matches(".tool-group[open]")
    ? first.querySelector<HTMLElement>(".tool-group-b > .tool") ?? first : first;
  // A retry removes the alert and its margins before the page arrives.
  const banner = el.querySelector(".agent-detail-error-slot")?.getBoundingClientRect().height ?? 0;
  // WebKit can still be rubber-banding above the top during the pull.
  return { node, height: el.scrollHeight - banner,
    offset: node.getBoundingClientRect().top - el.getBoundingClientRect().top
      - banner + Math.min(0, el.scrollTop) };
}

function restoreOlder(el: HTMLElement, pending: Move, pages: AgentDetailRun["pages"]) {
  // A prepend can merge tool groups and evict a page at the other end.
  // The total change in height does not describe how far this row moved.
  if (pages?.length === 1) {
    // In a one-page window the previous first row is no longer resident.
    el.scrollTop = el.scrollHeight;
    return;
  }
  const start = pending.start;
  if (!start) return;
  const row = resolveProcessItem(el, start.node);
  if (!row) {
    // Height deltas are meaningful only if no tail page was evicted.
    if (pages && pending.pages && pages.length > pending.pages.length) {
      el.scrollTop += Math.max(0, el.scrollHeight - start.height);
    }
    return;
  }
  const delta = () => row.getBoundingClientRect().top - el.getBoundingClientRect().top - start.offset;
  const inner = row.closest<HTMLElement>(".claude-process-viewport:not([data-full])");
  if (inner) inner.scrollTop += delta();
  el.scrollTop += delta();
}

function newerBoundary(el: HTMLElement, pending: Move, pages: AgentDetailRun["pages"]) {
  if (pending.direction !== "newer" || !pages || pages.length < 2) return;
  // Final replies are rendered after the entire timeline. Choosing the last
  // paragraph would scroll straight past newly inserted steps in that timeline.
  const events = pages.at(-1)!.events;
  const hasProcess = events.some(e => e.type === "tool_use" || e.type === "process"
    || (e.type === "delta" && (e.channel === "thinking" || e.channel === "commentary")));
  const prior = hasProcess ? pending.process : pending.answer ?? pending.process;
  return prior && resolveProcessItem(el, prior);
}

function nestedScroll(target: EventTarget, body: HTMLElement, up: boolean) {
  let node = target instanceof Element ? target : null;
  while (node && node !== body) {
    if ((up ? node.scrollTop > 0 : node.scrollTop + node.clientHeight < node.scrollHeight - 1)
        && /auto|scroll/.test(getComputedStyle(node).overflowY)) return true;
    node = node.parentElement;
  }
  return false;
}

// The outer viewport owns first paint, sticky headers and the page boundaries.
// Keep nested scroll areas (tool output, limited-height processes) independent.
export function useAgentDetailScroll(run: AgentDetailRun, expanded: boolean,
  onReading: (reading: boolean) => void, cancel: () => void, loadEarlier: () => void) {
  const scroll = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const saved = useRef(new Map<string, { top: number; following: boolean }>());
  const move = useRef<Move | null>(null);
  const follow = useRef(true);
  const olderGate = useRef(new OlderHistoryLoadGate());
  const upUntil = useRef(0);
  const lastWheel = useRef(-Infinity);
  const returningTo = useRef<number | null>(null);
  const touch = useRef<{ x: number; y: number } | null>(null);
  const canLoadOlder = expanded && !run.error && run.hasMore && !!run.oldestCursor;

  function remember() {
    const el = scroll.current;
    if (el) saved.current.set(run.runId, { top: el.scrollTop, following: follow.current });
  }

  const setFollowing = useCallback((value: boolean) => {
    if (value) returningTo.current = null;
    follow.current = value;
    onReading(!value);
  }, [onReading]);

  useLayoutEffect(() => {
    const el = scroll.current!, body = content.current!;
    const position = saved.current.get(run.runId);
    saved.current.delete(run.runId);
    move.current = null;
    olderGate.current.endGesture();
    olderGate.current.complete();
    upUntil.current = 0;
    lastWheel.current = -Infinity;
    returningTo.current = null;
    touch.current = null;
    follow.current = position?.following ?? true;
    onReading(!follow.current);
    el.scrollTop = follow.current ? el.scrollHeight : position?.top ?? 0;
    // Lazy markdown, images and the DSH conversation can acquire their final
    // height after the first commit. Never pull a reader back to the tail.
    const observer = new ResizeObserver(() => {
      if (follow.current) el.scrollTop = el.scrollHeight;
    });
    observer.observe(body);
    observer.observe(el);
    return () => observer.disconnect();
  }, [run.runId, onReading]);

  function navigate(direction: Direction, request: () => void) {
    const el = scroll.current;
    if (!el || move.current || (run.loading && direction !== "older")) return;
    const last = (selector: string) => {
      if (direction !== "newer") return;
      const rows = el.querySelectorAll<HTMLElement>(selector);
      return rows[rows.length - 1];
    };
    move.current = { direction, pages: run.pages,
      start: direction === "older" ? firstItem(el) : undefined,
      process: last(".flow-step, [data-process-item^='tool:'], .process-activity, .process-commentary, .tool-group"),
      answer: last(".agent-detail-content > .prose, .dsh-agent-turn > .prose"),
    };
    upUntil.current = 0;
    returningTo.current = null;
    setFollowing(false);
    request();
  }

  useLayoutEffect(() => {
    const el = scroll.current!, pending = move.current;
    if (run.loading) return;
    olderGate.current.complete();
    move.current = null;
    if (run.error) return;
    // A live append can commit after the native scroll reached the old end
    // but before its scroll event. Test the position against that old extent.
    if (!pending && !run.hasNewer && returningTo.current !== null) {
      if (el.scrollTop >= returningTo.current - 2) setFollowing(true);
      returningTo.current = null;
    }
    if (pending && pending.pages !== run.pages) {
      // DOM replacement can clamp scrollTop before this effect. Only a scroll
      // observed *during* the request can cancel the requested edge.
      upUntil.current = 0;
      const anchor = newerBoundary(el, pending, run.pages);
      if (pending.direction === "latest") setFollowing(true);
      else if (pending.direction === "older") restoreOlder(el, pending, run.pages);
      else if (anchor) {
        const sticky = el.querySelector(".open[data-sticky-process] > .turn-process-controls");
        el.scrollTop += anchor.getBoundingClientRect().bottom - el.getBoundingClientRect().top
          - (sticky?.getBoundingClientRect().height ?? 0) - 12;
      } else el.scrollTop = 0;
      // A short final page has no scrollbar and may never emit a scroll event.
      // A longer page must stay at its first unread step until the reader catches up.
      if (pending.direction === "newer" && !run.hasNewer && !run.viewingOlder
          && el.scrollHeight - el.clientHeight - el.scrollTop <= 2) setFollowing(true);
    }
    if (follow.current) el.scrollTop = el.scrollHeight;
  }, [run.loading, run.pages, run.error, run.hasNewer, run.viewingOlder, setFollowing]);

  function beginGesture() {
    olderGate.current.endGesture();
    olderGate.current.beginGesture();
    upUntil.current = 0;
    lastWheel.current = -Infinity;
  }

  function pullOlder(el: HTMLElement) {
    if (!canLoadOlder || !isAtHistoryEdge(el) || move.current
        || (run.loading && run.pendingDirection !== "latest") || !olderGate.current.acquire()) return;
    navigate("older", loadEarlier);
  }

  // Removing the retry banner can clamp scrollTop and dispatch a trusted scroll.
  // Only movement following a new gesture in this viewport cancels a page.
  function beginScroll(el: HTMLElement) {
    if (move.current) move.current.inputTop ??= Math.max(0, el.scrollTop);
  }

  function cancelMove() {
    move.current = null;
    olderGate.current.complete();
    cancel();
  }

  function intent(towardStart: boolean, target: EventTarget) {
    const el = scroll.current!;
    if (nestedScroll(target, el, towardStart)) return;
    beginScroll(el);
    upUntil.current = towardStart ? performance.now() + USER_SCROLL_INTENT_IDLE_MS : 0;
    returningTo.current = towardStart || run.hasNewer ? null : el.scrollHeight - el.clientHeight;
    if (towardStart) {
      if (el.scrollTop > 2 || canLoadOlder) setFollowing(false);
      pullOlder(el);
    } else if (el.scrollHeight - el.clientHeight - el.scrollTop <= 2 && !run.hasNewer) {
      setFollowing(true);
    }
  }

  const handlers: HTMLAttributes<HTMLDivElement> = {
    tabIndex: 0,
    onWheel(e) {
      if (!e.deltaY || e.ctrlKey || Math.abs(e.deltaY) < Math.abs(e.deltaX)) return;
      if (e.timeStamp - lastWheel.current > WHEEL_GESTURE_IDLE_MS) beginGesture();
      lastWheel.current = e.timeStamp;
      intent(e.deltaY < 0, e.target);
    },
    onTouchStart(e) {
      beginGesture();
      const point = e.touches.length === 1 ? e.touches[0] : null;
      touch.current = point && { x: point.clientX, y: point.clientY };
    },
    onTouchMove(e) {
      if (touch.current == null || e.touches.length !== 1) return;
      const { clientX: x, clientY: y } = e.touches[0];
      const dy = y - touch.current.y;
      if (Math.abs(dy) < 6 || Math.abs(dy) < Math.abs(x - touch.current.x)) return;
      intent(dy > 0, e.target);
      touch.current = { x, y };
    },
    onPointerDown(e) {
      if (e.target === e.currentTarget && e.pointerType === "mouse") {
        beginGesture();
        beginScroll(e.currentTarget);
        upUntil.current = performance.now() + USER_SCROLL_INTENT_IDLE_MS;
      }
    },
    onKeyDown(e) {
      if (e.defaultPrevented || e.altKey || e.metaKey || e.ctrlKey) return;
      if (["ArrowUp", "Home", "PageUp"].includes(e.key)) {
        if (!e.repeat) beginGesture();
        intent(true, e.target);
      }
      if (["ArrowDown", "End", "PageDown"].includes(e.key)) intent(false, e.target);
    },
    onClickCapture(e) {
      const control = (e.target as Element).closest("summary, .turn-process-head");
      if (!control) return;
      upUntil.current = 0;
      returningTo.current = null;
      // Folding changes the height even without a scroll event. Keep polling
      // a collapsed running child, but let the fold own the scroll position.
      follow.current = false;
      if (control.matches(".turn-process-head")) {
        // A pending prepend could evict the very page the reader just folded.
        if (move.current?.direction === "older") cancelMove();
        onReading(false);
      }
    },
    onScroll({ currentTarget: el }) {
      if (move.current) {
        const { inputTop } = move.current;
        if (inputTop == null || Math.abs(Math.max(0, el.scrollTop) - inputTop) <= 2) return;
        cancelMove();
      }
      const now = performance.now();
      if (now < upUntil.current) {
        upUntil.current = now + USER_SCROLL_INTENT_IDLE_MS;
        pullOlder(el);
      }
      if (el.scrollHeight - el.clientHeight - el.scrollTop <= 2 && el.scrollTop > 2) {
        if (!run.hasNewer && !move.current) setFollowing(true);
      } else if (el.scrollTop + el.clientHeight < el.scrollHeight - 2) setFollowing(false);
    },
  };
  return { scroll, content, handlers, navigate, remember };
}
