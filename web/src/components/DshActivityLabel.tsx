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
export function ActivityViewport({ live, process = false, children, pages }: {
  live: boolean;
  process?: boolean;
  pages?: ViewportPages;
  children: ReactNode;
}) {
  const viewport = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const following = useRef(live);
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
      if (!resized && end > 0 && top > lastTop && !more) following.current = live;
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
      const trigger = event.target.closest(process
        ? "details:not([open]) > summary, .tool-h" : "details:not([open]) > summary");
      if (!trigger) return;
      if (live) following.current = false;
      if (!process) return;
      requestAnimationFrame(() => {
        const el = viewport.current;
        if (!el?.contains(trigger)) return;
        const view = el.getBoundingClientRect();
        const row = trigger.getBoundingClientRect();
        const card = trigger.parentElement?.querySelector(".claude-command-bar")?.parentElement;
        const clipped = card && card.getBoundingClientRect().bottom - view.bottom + 8;
        if (clipped && clipped > 0) {
          // Reveal a short command preview, but keep its title in view even
          // when a long output follows. Only scroll this process viewport.
          el.scrollTop += Math.min(clipped, Math.max(0, row.top - view.top - 6));
        } else if (row.top < view.top + 8 || row.bottom > view.bottom - 80) {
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
