import { useLayoutEffect, useRef, type ReactNode } from "react";
import type { TimelineRow } from "../dsh-activity";
import type { ProcessBlock } from "../domain/conversation";
import { Icon } from "../icons";
import type { ProcessStatus } from "../protocol";

const outcomes: Partial<Record<ProcessStatus, string>> = {
  failed: "失败", declined: "已拒绝", interrupted: "已停止", cancelled: "已取消",
  unknown: "状态未知",
};

export function DshOutcome({ status }: { status?: ProcessStatus }) {
  const outcome = status && outcomes[status];
  return outcome ? <span className={status === "failed" ? "dsh-activity-error" : "dsh-activity-outcome"}>{outcome}</span> : null;
}

/** The leading icon doubles as the disclosure control. Keep the outcome and
 * summary adjacent to the action, including on wide desktop timelines. */
export function DshActivityLabel({ icon, title, summary, status, expandable = true }: {
  icon: string; title: string; summary?: string | null; status?: ProcessStatus; expandable?: boolean;
}) {
  const busy = status === "running" || status === "pending";
  return <>
    <span className="dsh-activity-icon" aria-hidden="true">
      <Icon name={icon} size={16} />
      {expandable && <Icon name="chev" size={14} />}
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
      summary={block.summary} status={block.status} expandable={expandable} />;
  }
  const summary = block.summary?.trim() || block.progress?.trim();
  return <DshActivityLabel icon={icon} title={block.title} status={block.status} expandable={expandable}
    summary={summary && summary !== block.title ? summary.split("\n", 1)[0] : undefined} />;
}

/** A disclosure mounts its own scroll area. A finished group opens at its
 * start, while only the live tail can follow newly appended steps. */
export function DshActivityBody({ rows, live, renderRow }: {
  rows: TimelineRow[];
  live: boolean;
  renderRow: (row: TimelineRow, nested: boolean) => ReactNode;
}) {
  const viewport = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const following = useRef(live);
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
      if (resized) body.tabIndex = end > 1 ? 0 : -1;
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
  }, [live]);
  return <div className="dsh-activity-body" ref={viewport} role="group" aria-label="处理步骤"
    onClickCapture={event => {
      // Opening a specific step is a request to read it, even at the live tail.
      if (live && event.target instanceof Element && event.target.closest("details:not([open]) > summary")) {
        following.current = false;
      }
    }}>
    <div className="dsh-activity-content" ref={content}>
      {rows.map(row => renderRow(row, true))}
    </div>
  </div>;
}
