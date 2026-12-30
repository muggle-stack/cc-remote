import { useCallback, useLayoutEffect, useRef, type ReactNode } from "react";
import { OpenProcessTools } from "../process-appearance";
import type { ProcessBlock } from "../domain/conversation";
import { Icon } from "../icons";
import type { ProcessStatus } from "../protocol";
import { ClaudePageContents, useClaudeProcessPages, type ViewportPages } from "../claude-process-pages";
import { resolveProcessItem } from "../reading-position";

const outcomes: Partial<Record<ProcessStatus, string>> = {
  failed: "失败", declined: "已拒绝", interrupted: "已停止", cancelled: "已取消",
  unknown: "状态未知",
};

export function DshOutcome({ status }: { status?: ProcessStatus }) {
  const outcome = status && outcomes[status];
  return outcome ? <span className={status === "failed" ? "dsh-activity-error" : "dsh-activity-outcome"}>{outcome}</span> : null;
}

/** Keep outcomes and summaries next to the action. Claude retains the
 * semantic icon when its summary opens, even for a single thinking step. */
export function DshActivityLabel({ icon, title, summary, status, showChevron = true }: {
  icon: string; title: string; summary?: string | null; status?: ProcessStatus; showChevron?: boolean;
}) {
  const busy = status === "running" || status === "pending";
  return <>
    <span className="dsh-activity-icon" aria-hidden="true">
      <Icon name={icon} size={16} />
      {showChevron && <Icon name="chev" size={14} />}
    </span>
    <span className={`dsh-activity-label status-shimmer${busy ? " is-active" : ""}`}>{title}</span>
    <DshOutcome status={status} />
    {summary && <span className={`dsh-row-summary${status === "failed" ? " is-error" : ""}`}>{summary}</span>}
  </>;
}

export function DshProcessLabel({ block, icon, expandable }: {
  block: ProcessBlock; icon: string; expandable: boolean;
}) {
  if (block.processKind === "terminal" && block.title === "终端交互"
      && block.summary === "已向运行中的终端进程写入输入（内容已隐藏）") {
    return <DshActivityLabel icon={icon} title="已向终端输入" summary="内容已隐藏"
      status={block.status} showChevron={expandable} />;
  }
  if (block.tool === "model_retry") {
    const state = !block.done ? "正在重试模型请求" : block.status === "succeeded" ? "已重试模型请求" : block.title;
    return <DshActivityLabel icon="refresh" title={block.progress ? `${state}（${block.progress}）` : state}
      summary={block.summary} status={block.status} showChevron={expandable} />;
  }
  const summary = block.summary?.trim() || block.progress?.trim();
  return <DshActivityLabel icon={icon} title={block.title} status={block.status} showChevron={expandable}
    summary={summary && summary !== block.title ? summary.split("\n", 1)[0] : undefined} />;
}

/** One scroll position for all groups and commentary in a turn. */
export function ActivityViewport({ live, children, pages, onReadStep, onRestore, full = false }: {
  full?: boolean;
  live: boolean;
  pages?: ViewportPages;
  onReadStep?: () => (() => void) | undefined;
  onRestore?: () => void;
  children: ReactNode;
}) {
  const viewport = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const following = useRef(live);
  const lastTop = useRef(0);
  const opened = useRef(new Set<string>());
  const previousFull = useRef(full);
  const reading = useRef<{
    steps: Set<HTMLDetailsElement>; follow: boolean; resume?: () => void;
  } | null>(null);
  useLayoutEffect(() => () => {
    reading.current?.resume?.();
    reading.current = null;
  }, [live]);
  useClaudeProcessPages(viewport, pages, full);
  const paged = !!(pages?.older || pages?.newer);
  useLayoutEffect(() => {
    const body = viewport.current;
    if (!body) return;
    for (const key of opened.current) {
      if (!body.querySelector(`[data-process-item="${CSS.escape(key)}"]`)) opened.current.delete(key);
    }
  }, [pages?.older, pages?.newer]);

  const reconcileReading = useCallback((body: HTMLElement, movedOnly = false) => {
    const held = reading.current;
    if (!held) return;
    for (const item of held.steps) {
      const next = resolveProcessItem(body, item);
      // The capture handler can commit the pause before the summary's own
      // click handler sets open. Check connected nodes only after the click.
      if (item === next && (movedOnly || item.open)) continue;
      held.steps.delete(item);
      if (next instanceof HTMLDetailsElement && next.open) held.steps.add(next);
    }
    if (held.steps.size) return;
    reading.current = null;
    following.current = held.follow;
    if (held.follow && !full) {
      body.scrollTop = body.scrollHeight;
      // WebKit can coalesce this clamp with the next result's resize.
      // Rebase now so the shorter range isn't mistaken for a swipe up.
      lastTop.current = body.scrollTop;
    }
    held.resume?.();
  }, [full]);
  // Moving the last open detail, or evicting it, need not produce another
  // click or a local scroll event. This also runs in full-height mode.
  useLayoutEffect(() => {
    if (viewport.current && reading.current) reconcileReading(viewport.current, true);
  });
  useLayoutEffect(() => {
    const body = viewport.current;
    if (!body) return;
    // A native or controlled disclosure may close without a second click.
    // The toggle event does not bubble.
    const toggle = (event: Event) => {
      const step = event.target;
      if (!(step instanceof HTMLDetailsElement) || step.open) return;
      if (step.dataset.processItem) opened.current.delete(step.dataset.processItem);
      if (reading.current?.steps.has(step)) reconcileReading(body);
    };
    body.addEventListener("toggle", toggle, true);
    return () => body.removeEventListener("toggle", toggle, true);
  }, [reconcileReading]);
  useLayoutEffect(() => {
    const body = viewport.current;
    if (!body || !content.current) return;
    const switched = previousFull.current !== full;
    previousFull.current = full;
    if (full) {
      body.removeAttribute("data-scroll-up");
      body.removeAttribute("data-scroll-down");
      body.removeAttribute("tabindex");
      body.parentElement?.removeAttribute("data-overflow");
      return;
    }
    if (switched && !reading.current) {
      const thread = body.closest(".thread");
      following.current = live && (thread ? thread.hasAttribute("data-following-tail")
        : body.scrollTop + body.clientHeight >= body.scrollHeight - 1);
    }
    lastTop.current = body.scrollTop;
    const update = (resized: boolean) => {
      const end = body.scrollHeight - body.clientHeight;
      // The browser clamps scrollTop when a standalone thought moves into
      // a tool row. Only an upward move away from the tail breaks follow.
      const current = body.scrollTop;
      if (current < lastTop.current && end - current > 1) following.current = false;
      if (resized && live && following.current && end > current + 1) {
        body.scrollTop = end;
      }
      const top = body.scrollTop;
      const more = end - top > 1;
      // Only an actual downward scroll back to the tail resumes follow.
      if (!resized && live && end > 0 && top > lastTop.current && !more) {
        if (!reading.current) following.current = true;
      }
      lastTop.current = Math.max(0, Math.min(end, top));
      body.toggleAttribute("data-scroll-up", end > 1 && top > 1);
      body.toggleAttribute("data-scroll-down", end > 1 && more);
      if (body.scrollHeight > 0) {
        const rail = body.parentElement!;
        rail.toggleAttribute("data-overflow", end > 1);
        rail.style.setProperty("--rail-top", `${100 * lastTop.current / body.scrollHeight}%`);
        rail.style.setProperty("--rail-length", `${100 * body.clientHeight / body.scrollHeight}%`);
      }
      if (resized) body.tabIndex = end > 1 || paged ? 0 : -1;
    };
    const scroll = () => update(false);
    const resize = new ResizeObserver(() => update(true));
    // Once capped, only the inner element resizes on lazy loads and tool updates.
    resize.observe(body);
    resize.observe(content.current);
    body.addEventListener("scroll", scroll, { passive: true });
    update(true);
    return () => {
      resize.disconnect();
      body.removeEventListener("scroll", scroll);
    };
  }, [live, paged, full]);
  const view = <div className="claude-process-viewport" data-full={full || undefined}
    data-page-older={!!pages?.older && !pages.error || undefined}
    data-page-newer={!!pages?.newer && !pages.error || undefined}
    ref={viewport} role="group" aria-label="本轮处理过程"
    onClickCapture={event => {
      // Opening a specific step is a request to read it, even at the live tail.
      if (!(event.target instanceof Element)) return;
      const trigger = event.target.closest("details > summary");
      const step = trigger?.parentElement;
      if (!trigger || !(step instanceof HTMLDetailsElement)) return;
      const opening = !step.open;
      const before = event.currentTarget.scrollTop;
      if (live && opening) {
        reading.current ??= { steps: new Set(), follow: following.current, resume: onReadStep?.() };
        reading.current.steps.add(step);
      }
      if (live && opening) following.current = false;
      requestAnimationFrame(() => {
        const el = viewport.current;
        if (!el) return;
        reconcileReading(el);
        // A wheel, touch, or keyboard scroll after the click takes precedence.
        if (full || !opening || !step.open || !el.contains(trigger) || Math.abs(el.scrollTop - before) > 1) return;
        const view = el.getBoundingClientRect();
        const row = trigger.getBoundingClientRect();
        const bottom = Math.min(view.bottom, el.closest(".thread")?.getBoundingClientRect().bottom ?? view.bottom);
        const clipped = Math.min(step.getBoundingClientRect().bottom + 8, row.bottom + 96) - bottom;
        if (clipped > 0) {
          // Reveal just the start of the detail, keeping the clicked row in place if it fits.
          el.scrollTop += Math.min(clipped, Math.max(0, row.top - view.top - 6));
        } else if (row.top < view.top) {
          el.scrollTop += row.top - view.top - 16;
        }
      });
    }}>
    <div className="process-timeline" ref={content}>
      <OpenProcessTools value={opened}>
        <ClaudePageContents viewport={viewport} pages={pages} full={full} onRestore={onRestore}>{children}</ClaudePageContents>
      </OpenProcessTools>
    </div>
  </div>;
  return <div className="claude-process-rail" data-live={live}>
    {view}
    {live && !full && !pages?.newer && <button type="button" className="flow-latest"
      aria-label="回到最新一步" title="回到最新一步" onClick={() => {
        const body = viewport.current;
        if (!body) return;
        reading.current?.resume?.();
        reading.current = null;
        following.current = true;
        body.scrollTop = body.scrollHeight;
        lastTop.current = body.scrollTop;
      }}><Icon name="chev" size={18} /></button>}
  </div>;
}
