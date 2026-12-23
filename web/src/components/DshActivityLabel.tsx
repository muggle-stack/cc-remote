import { useLayoutEffect, useRef, type ReactNode } from "react";
import type { TimelineRow } from "../dsh-activity";
import type { ProcessBlock } from "../domain/conversation";
import { Icon } from "../icons";
import type { ProcessStatus } from "../protocol";
import { ClaudePageContents, useClaudeProcessPages, type ViewportPages } from "../claude-process-pages";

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

/** Claude shares one viewport across a turn. DSH scrolls each open group. */
export function ActivityViewport({ live, process = false, children, pages, onReadStep }: {
  live: boolean;
  process?: boolean;
  pages?: ViewportPages;
  onReadStep?: () => (() => void) | undefined;
  children: ReactNode;
}) {
  const viewport = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const following = useRef(live);
  const reading = useRef<{
    steps: Set<HTMLDetailsElement>; follow: boolean; resume?: () => void;
  } | null>(null);
  useLayoutEffect(() => () => {
    reading.current?.resume?.();
    reading.current = null;
  }, [live]);
  useClaudeProcessPages(viewport, pages);
  const paged = !!(pages?.older || pages?.newer);
  useLayoutEffect(() => {
    const body = viewport.current;
    if (!body || !content.current) return;
    let lastTop = body.scrollTop;
    const update = (resized: boolean) => {
      const end = body.scrollHeight - body.clientHeight;
      // A scroll event from our last write can arrive after the next append,
      // before its resize notification. Only upward movement breaks follow.
      const current = body.scrollTop;
      if (current < lastTop) following.current = false;
      if (resized && live && following.current && end > current + 1) {
        body.scrollTop = end;
      }
      const top = body.scrollTop;
      const more = end - top > 1;
      // Only an actual downward scroll back to the tail resumes follow.
      if (!resized && end > 0 && top > lastTop && !more && !reading.current) following.current = live;
      lastTop = Math.max(0, Math.min(end, top));
      body.toggleAttribute("data-scroll-up", end > 1 && top > 1);
      body.toggleAttribute("data-scroll-down", end > 1 && more);
      if (process && body.scrollHeight > 0) {
        const rail = body.parentElement!;
        rail.toggleAttribute("data-overflow", end > 1);
        rail.style.setProperty("--rail-top", `${100 * lastTop / body.scrollHeight}%`);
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
  }, [live, process, paged]);
  const view = <div className={process ? "claude-process-viewport" : "dsh-activity-body"}
    data-page-older={!!pages?.older && !pages.error || undefined}
    data-page-newer={!!pages?.newer && !pages.error || undefined}
    ref={viewport} role="group" aria-label={process ? "本轮处理过程" : "处理步骤"}
    onClickCapture={event => {
      // Opening a specific step is a request to read it, even at the live tail.
      if (!(event.target instanceof Element)) return;
      const trigger = event.target.closest("details > summary");
      const step = trigger?.parentElement;
      if (!trigger || !(step instanceof HTMLDetailsElement)) return;
      const opening = !step.open;
      if (live && process && opening) {
        reading.current ??= { steps: new Set(), follow: following.current, resume: onReadStep?.() };
        reading.current.steps.add(step);
      }
      if (live && opening) following.current = false;
      if (!process) return;
      requestAnimationFrame(() => {
        const el = viewport.current;
        if (!el) return;
        const held = reading.current;
        if (held) {
          for (const item of held.steps) if (!el.contains(item) || !item.open) held.steps.delete(item);
          if (!held.steps.size) {
            reading.current = null;
            following.current = held.follow;
            if (held.follow) el.scrollTop = el.scrollHeight;
            held.resume?.();
          }
        }
        if (!opening || !step.open || !el.contains(trigger)) return;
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
    <div className={process ? "process-timeline" : "dsh-activity-content"} ref={content}>
      {process ? <ClaudePageContents viewport={viewport} pages={pages}>{children}</ClaudePageContents> : children}
    </div>
  </div>;
  return process ? <div className="claude-process-rail" data-live={live}>{view}</div> : view;
}

export function DshActivityBody({ rows, live, renderRow, inline }: {
  rows: TimelineRow[];
  live: boolean;
  renderRow: (row: TimelineRow, nested: boolean) => ReactNode;
  inline?: boolean;
}) {
  const items = rows.map(row => renderRow(row, true));
  if (inline) return <div className="dsh-activity-body"><div className="dsh-activity-content">{items}</div></div>;
  return <ActivityViewport live={live}>{items}</ActivityViewport>;
}
