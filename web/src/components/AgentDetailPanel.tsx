import { PanelFrame, PanelExpandButton } from "./RightPanelPresentation";
import { lazy, Suspense, useState, type ReactNode } from "react";
import type { AgentDetailRun } from "../agent-detail";
import type { ProcessBlock } from "../domain/conversation";
import type { Engine } from "../protocol";
import { finalTextBlocks, presentableProcessBlocks } from "../process-blocks";
import { compactGeminiNarrative } from "../gemini-narrative";
import { useProcessAppearance } from "../process-appearance";
import { EngineDone, EngineWorking, Icon } from "../icons";
import { MessageBlock } from "./MessageBlock";
import { ProcessTimeline } from "./ProcessTimeline";
import { PanelResizer } from "./PanelResizer";
import { WorkingWord } from "./WorkingWord";
import { useAgentDetailScroll } from "./useAgentDetailScroll";
import { AgentSettingsLabel } from "./AgentSettings";

const DshAgentConversation = lazy(() => import("./DshAgentConversation").then(m => ({ default: m.DshAgentConversation })));

function statusLabel(run: AgentDetailRun): string {
  if (run.status === "running" || run.status === "pending") return "运行中";
  if (run.status === "succeeded") return "已完成";
  if (run.status === "failed") return "失败";
  if (["cancelled", "interrupted", "declined"].includes(run.status)) return "已停止";
  return "状态未知";
}

export function AgentDetailPanel({ run, engine = "claude", canGoBack, onBack, onClose, onRetry,
  onLoadEarlier, onLoadNewer, onLatest, onOpenAgent, onOpenFile, controls,
  onReading, onCancelPage }: {
  onReading: (reading: boolean) => void;
  onCancelPage: () => void;
  controls?: ReactNode;
  run: AgentDetailRun;
  engine?: Engine;
  canGoBack: boolean;
  onBack: () => void;
  onClose: () => void;
  onRetry: () => void;
  onLoadEarlier: () => void;
  onLoadNewer?: () => void;
  onLatest?: () => void;
  onOpenAgent: (runId: string, title?: string) => void;
  onOpenFile?: (path: string, line?: number) => void;
}) {
  const [processOpen, setProcessOpen] = useState<Record<string, boolean>>({});
  const expanded = processOpen[run.runId] ?? true;
  const { scroll, content, handlers, navigate, remember } =
    useAgentDetailScroll(run, expanded, onReading, onCancelPage, onLoadEarlier);
  function openChild(id: string, title?: string) {
    if (id !== run.runId) remember();
    onOpenAgent(id, title);
  }
  const quota = run.blocks.find((block): block is ProcessBlock =>
    block.kind === "process" && block.server === "claude"
    && block.tool === "agent_rate_limit");
  const { grouped } = useProcessAppearance(engine);
  const source = quota ? run.blocks.filter(block => block !== quota) : run.blocks;
  const answers = finalTextBlocks(source);
  const { blocks, answers: final } = engine === "antigravity" && grouped
    ? compactGeminiNarrative(source, answers) : { blocks: source, answers };
  const process = presentableProcessBlocks(blocks, engine);
  const done = !["running", "pending"].includes(run.status);
  const initialRead = run.loading && !run.pages?.length && !run.events.length;
  const quotaNotice = quota && !quota.done
    && (!done || run.status === "failed" || run.status === "unknown") ? quota.summary : null;
  const waitingForQuota = !!quotaNotice && !done;
  return (
    <PanelFrame role="complementary" className="agent-detail-panel" label="协作代理详情"
      data-lock-horizontal-swipe="true">
      <PanelResizer ariaLabel="调整协作代理面板宽度" />
      <header className="agent-detail-header">
        <button type="button" className="icon-btn" onClick={onBack}
          disabled={!canGoBack} aria-label="返回上一级协作代理">
          <Icon name="back" size={17} />
        </button>
        <div className="agent-detail-heading">
          <strong>{run.title}</strong>
          <AgentSettingsLabel runId={run.runId} running={!done} detail />
          <span className={`agent-detail-status agent-status-${run.status}`}>
            {waitingForQuota ? "等待额度" : statusLabel(run)}
          </span>
        </div>
        <PanelExpandButton label="协作代理详情" />
        <button type="button" className="icon-btn" onClick={onClose}
          aria-label="关闭协作代理详情"><Icon name="close" size={17} /></button>
      </header>
      <div className="agent-detail-scroll" ref={scroll} key={run.runId} {...handlers}>
        <div ref={content} className="agent-detail-content">
          {run.loading && run.pendingDirection === "older" && (
            <div className="agent-detail-older history-older-gap" role="status" aria-label="正在加载更早过程">
              <span className="history-page-activity-spinner" aria-hidden="true" />
            </div>
          )}
          {run.error && <div className="agent-detail-error-slot">
            <div className="agent-detail-error" role="alert">
              <span>{run.error}</span>
              <button type="button" onClick={() => navigate(run.pendingDirection, onRetry)}>重试</button>
              {run.pendingCursor && <button type="button" onClick={() => navigate("latest", onLatest ?? onRetry)}>查看最新过程</button>}
            </div>
          </div>}
          {engine === "dsh" ? <Suspense fallback={null}><DshAgentConversation key={run.runId} events={run.events} done={done} onOpenAgent={openChild} onOpenFile={onOpenFile} /></Suspense> : <>
          {process.length > 0 && (
            <ProcessTimeline key={run.runId} blocks={blocks} done={done} preserveToolGroups
              hasAnswer={final.length > 0}
              active={!done && !waitingForQuota} engine={engine}
              openOverride={expanded}
              onOpenChange={(open) => setProcessOpen((current) => ({
                ...current, [run.runId]: open,
              }))}
              onOpenAgent={openChild} onOpenFile={onOpenFile} />
          )}
          {final.map((block) => (
            <MessageBlock key={block.message_id} text={block.text}
              done={block.done} onOpenFile={onOpenFile} />
          ))}
          </>}
          {quotaNotice && <div className="turn-working agent-detail-working" role="status">
            <Icon name="info" size={16} />
            <span className="turn-working-tx">{quotaNotice}</span>
          </div>}
          {!run.error && run.hasNewer && run.newerCursor && onLoadNewer && (
            <button type="button" className="agent-detail-more agent-detail-newer"
              disabled={run.loading} onClick={() => navigate("newer", onLoadNewer)}>加载较新过程</button>
          )}
          {(run.hasNewer || run.missedLive || (run.viewingOlder && !done)) && !run.error
            ? <button type="button" className="agent-detail-more"
                disabled={run.loading} onClick={() => navigate("latest", onLatest ?? onRetry)}>查看最新过程</button>
            : (initialRead || (!done && !waitingForQuota)) && <div className="turn-working agent-detail-working"
            role="status" aria-label={initialRead ? "正在读取协作代理过程" : undefined} aria-live="polite">
            <EngineWorking engine={engine} size={24} />
            {!initialRead && <span className="turn-working-tx"><WorkingWord engine={engine}
              scope={`${engine}:agent:${run.runId}`} label="子代理处理中" /></span>}
          </div>}
          {!run.hasNewer && run.status === "succeeded" && blocks.length > 0 && (
            <div className="turn-done-mark">
              <EngineDone engine={engine} size={22}
                label={`${engine === "antigravity" ? "Gemini" : engine === "codex" ? "Codex" : engine === "dsh" ? "DSH" : "Claude"} 子代理已完成`} />
            </div>
          )}
          {done && !run.loading && !run.error && blocks.length === 0 && !quotaNotice && (
            <div className="agent-detail-empty">这个协作代理暂时没有可展示的过程。</div>
          )}
        </div>
      </div>
      {controls}
    </PanelFrame>
  );
}
