import { useCallback, useLayoutEffect, useRef, useState, type HTMLAttributes } from "react";
import type { AgentDetailRun } from "../agent-detail";
import { resolveProcessItem } from "../reading-position";

type Direction = AgentDetailRun["direction"];
type Move = {
  direction: Direction; inputTop?: number; pages: AgentDetailRun["pages"];
  process?: HTMLElement; answer?: HTMLElement;
};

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
  onReading: (reading: boolean) => void, cancel: () => void) {
  const scroll = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const saved = useRef(new Map<string, { top: number; following: boolean }>());
  const move = useRef<Move | null>(null);
  const follow = useRef(true);
  const up = useRef(false);
  const returningTo = useRef<number | null>(null);
  const touch = useRef<number | null>(null);
  const [edge, setEdge] = useState<string | null>(null);
  const canReveal = expanded && !run.error && run.hasMore && !!run.oldestCursor;
  const showOlder = canReveal && edge === run.runId;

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
    up.current = false;
    returningTo.current = null;
    touch.current = null;
    setEdge(null);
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
    if (!el || run.loading) return;
    const last = (selector: string) => {
      if (direction !== "newer") return;
      const rows = el.querySelectorAll<HTMLElement>(selector);
      return rows[rows.length - 1];
    };
    move.current = { direction, pages: run.pages,
      process: last(".flow-step, [data-process-item^='tool:'], .process-activity, .process-commentary, .tool-group"),
      answer: last(".agent-detail-content > .prose, .dsh-agent-turn > .prose"),
    };
    up.current = false;
    returningTo.current = null;
    setFollowing(false);
    request();
  }

  useLayoutEffect(() => {
    const el = scroll.current!, pending = move.current;
    if (!canReveal) setEdge(null);
    if (run.loading) return;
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
      setEdge(null);
      up.current = false;
      const anchor = newerBoundary(el, pending, run.pages);
      if (pending.direction === "latest") setFollowing(true);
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
  }, [canReveal, run.loading, run.pages, run.error, run.hasNewer, run.viewingOlder, setFollowing]);

  // Removing the retry banner can clamp scrollTop and dispatch a trusted scroll.
  // Only movement following a new gesture in this viewport cancels a page.
  function beginScroll(el: HTMLElement) {
    if (move.current) move.current.inputTop ??= el.scrollTop;
  }

  function intent(towardStart: boolean, target: EventTarget) {
    const el = scroll.current!;
    if (nestedScroll(target, el, towardStart)) return;
    beginScroll(el);
    up.current = towardStart;
    returningTo.current = towardStart || run.hasNewer ? null : el.scrollHeight - el.clientHeight;
    if (towardStart) {
      if (el.scrollTop > 2 || canReveal) setFollowing(false);
      if (el.scrollTop <= 2 && canReveal) setEdge(run.runId);
    } else if (el.scrollHeight - el.clientHeight - el.scrollTop <= 2 && !run.hasNewer) {
      setEdge(null);
      setFollowing(true);
    }
  }

  const handlers: HTMLAttributes<HTMLDivElement> = {
    tabIndex: 0,
    onWheel(e) {
      if (e.deltaY && !e.ctrlKey && Math.abs(e.deltaY) >= Math.abs(e.deltaX)) intent(e.deltaY < 0, e.target);
    },
    onTouchStart(e) { touch.current = e.touches.length === 1 ? e.touches[0].clientY : null; },
    onTouchMove(e) {
      if (touch.current == null || e.touches.length !== 1) return;
      const y = e.touches[0].clientY;
      if (Math.abs(y - touch.current) < 6) return;
      intent(y > touch.current, e.target);
      touch.current = y;
    },
    onPointerDown(e) {
      if (e.target === e.currentTarget && e.pointerType === "mouse") {
        beginScroll(e.currentTarget);
        up.current = true;
      }
    },
    onKeyDown(e) {
      if (e.defaultPrevented || e.altKey || e.metaKey || e.ctrlKey) return;
      if (["ArrowUp", "Home", "PageUp"].includes(e.key)) intent(true, e.target);
      if (["ArrowDown", "End", "PageDown"].includes(e.key)) intent(false, e.target);
    },
    onClickCapture(e) {
      const control = (e.target as Element).closest("summary, .turn-process-head");
      if (!control) return;
      up.current = false;
      returningTo.current = null;
      setEdge(null);
      // Folding changes the height even without a scroll event. Keep polling
      // a collapsed running child, but let the fold own the scroll position.
      follow.current = false;
      if (control.matches(".turn-process-head")) onReading(false);
    },
    onScroll({ currentTarget: el }) {
      if (move.current) {
        const { inputTop } = move.current;
        if (inputTop == null || Math.abs(el.scrollTop - inputTop) <= 2) return;
        move.current = null;
        cancel();
      }
      if (up.current && el.scrollTop <= 2 && canReveal) setEdge(run.runId);
      if (el.scrollHeight - el.clientHeight - el.scrollTop <= 2 && el.scrollTop > 2) {
        setEdge(null);
        if (!run.hasNewer && !move.current) setFollowing(true);
      } else if (el.scrollTop + el.clientHeight < el.scrollHeight - 2) setFollowing(false);
    },
  };
  return { scroll, content, handlers, showOlder, navigate, remember };
}
