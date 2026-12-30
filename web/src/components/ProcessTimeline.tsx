import type { ClaudeQuestionSummary, Engine } from "../protocol";
import { supportsProcessStyle, supportsQuestionHistory } from "../appearance";
import { claudeQuestions, type QuestionRecord } from "../claude-question-history";
import { QuestionIcon, QuestionRow, type QuestionTarget } from "./ClaudeQuestion";
import {
  lazy,
  Suspense,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
  type ComponentProps,
} from "react";
import type {
  Block,
  ProcessBlock,
  TextBlock,
  ToolBlock,
} from "../domain/conversation";
import { Icon } from "../icons";
import {
  groupDshActivity, dshThinkingPreview, dshThinkingText, isActivityTodo, isDshContext, type TimelineRow,
} from "../dsh-activity";
import { useProcessAppearance } from "../process-appearance";
import { ActivityViewport, DshActivityLabel, DshOutcome, DshProcessLabel } from "./DshActivityLabel";
import { processSteps, stepSummary, type ProcessStep } from "../process-steps";
import "./DshActivity.css";
import { AgentSettingsLabel, AgentTargets } from "./AgentSettings";
import { presentTurnOutcome } from "../problem-presentation";
import { useProcessFold, type BeginProcessRead, type ProcessPages, type ViewportPages } from "../claude-process-pages";
import { MessageBlock } from "./MessageBlock";
import { PreviewAuthorizationPrompt } from "./PreviewAuthorizationPrompt";
import { HistoryUserImage } from "./HistoryUserImage";
import { ToolGroup } from "./ToolGroup";
import type { SessionMessageToolContext } from "../session-messages";
import { ToolInput, ToolOutput } from "./LazyToolDetails";
import { DshCommandDetails, ProcessCopyButton } from "./DshToolDetails";
import { isCodexTaskReceipt } from "../process-blocks";
import { displayCommand } from "../tool-command";
import { readableToolInput } from "../tool-details";
import {
  hasActiveProcess,
  presentableProcessBlocks,
} from "../process-blocks";
import {
  filePathsFromInput,
  presentFileOperation,
} from "../file-changes";
import type { InlineImageAsset } from "../inline-image-assets";
import type { PreviewAuthorizationState } from "../reducer";
import {
  historyImageAssetKey,
  readyGeneratedImageAsset,
  type HistoryImageAsset,
  type HistoryImageVariant,
} from "../history-image-assets";
import {
  cancelDraggedPointer,
  PointerTapGuard,
  releaseDraggedPointer,
} from "../pointer-tap";

const DETAIL_REQUEST_ERROR = "详情请求失败";
const DshToolTree = lazy(() => import("./DshToolTree"));

const PlanProgressPopover = lazy(() => import("./PlanProgressPopover").then(
  ({ PlanProgressPopover: Popover }) => ({ default: Popover }),
));

function durationLabel(ms: number): string {
  const seconds = Math.max(0, Math.round(ms / 1000));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  if (minutes < 60) return `${minutes}m ${rest}s`;
  const hours = Math.floor(minutes / 60);
  return `${hours}h ${minutes % 60}m`;
}

// Only shorten known token readings. A single count is never a before/after pair.
function shortCompactionUsage(summary: string) {
  const usage = summary.replace(/^(?:自动|手动)压缩 · /, "");
  const pair = /^(?:请求输入 |输入 )?(\d[\d,]*) → (?:压缩后约 )?(\d[\d,]*) tokens$/.exec(usage);
  if (pair) return `${pair[1]} → ${pair[2]}`;
  return /^((?:覆盖约|压缩后约|压缩输入|压缩后请求输入) \d[\d,]*) tokens$/.exec(usage)?.[1];
}

function CompactionUsage({ full, short }: { full: string; short: string }) {
  const box = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    const area = box.current!;
    const text = area.firstElementChild!;
    // Keep the full reading measurable even while abbreviated. Changing the
    // visible text cannot change the width used for the next fit decision.
    const fit = () => area.toggleAttribute("data-short", text.scrollWidth > area.clientWidth);
    fit();
    const observer = new ResizeObserver(fit);
    observer.observe(area);
    observer.observe(text);
    return () => observer.disconnect();
  }, [full]);
  return <span className="dsh-row-summary compaction-usage" title={full}>
    <span className="compaction-reading" ref={box}>
      <span>{full}</span><span aria-label={full}>{short}</span>
    </span>
  </span>;
}

function statusIcon({ status, done, background, processKind }: ProcessBlock) {
  if (!done && (status === "running" || status === "pending" || status === "unknown")) {
    return <span className="process-spin" />;
  }
  if (status === "unknown" && background && (processKind === "agent" || processKind === "task")) {
    return <span className="process-status-unknown" title="已不在后台任务列表，结果未知">状态未知</span>;
  }
  if (status === "failed" || status === "declined" || status === "cancelled"
      || status === "interrupted") {
    return <Icon name="close" size={14} />;
  }
  return <Icon name="verify" size={14} />;
}

function useProcessInteraction(
  onStart?: () => number,
  onEnd?: (token: number, followOutput?: boolean) => void,
) {
  const active = useRef(new Map<number, number>());
  const pending = useRef(new Map<number, number>());
  const frame = useRef<number | null>(null);
  useEffect(() => () => {
    if (frame.current !== null) window.cancelAnimationFrame(frame.current);
    frame.current = null;
    for (const token of active.current.values()) onEnd?.(token, false);
    for (const token of pending.current.values()) onEnd?.(token, false);
    active.current.clear();
    pending.current.clear();
  }, [onEnd]);
  const cancel = (pointerId: number) => {
    const token = active.current.get(pointerId) ?? pending.current.get(pointerId);
    if (token == null) return;
    active.current.delete(pointerId);
    pending.current.delete(pointerId);
    onEnd?.(token, false);
  };
  return {
    cancel,
    begin(pointerId: number) {
      cancel(pointerId);
      const token = onStart?.();
      if (token != null) active.current.set(pointerId, token);
    },
    release(pointerId: number) {
      const token = active.current.get(pointerId);
      if (token == null) return;
      active.current.delete(pointerId);
      pending.current.set(pointerId, token);
      if (frame.current !== null) window.cancelAnimationFrame(frame.current);
      // Keep the viewport frozen through native click and ResizeObserver.
      frame.current = window.requestAnimationFrame(() => {
        frame.current = window.requestAnimationFrame(() => {
          frame.current = null;
          for (const token of pending.current.values()) onEnd?.(token);
          pending.current.clear();
        });
      });
    },
  };
}

function ProcessDisclosure({ className, itemKey, aliasKey, aliasOpen, summary, children, unmountOnClose, defaultOpen = false, openOverride,
  onOpenChange, onInteractionStart, onInteractionEnd }: {
  itemKey?: string;
  aliasKey?: string;
  aliasOpen?: boolean;
  className: string;
  summary: ReactNode;
  children: ReactNode;
  unmountOnClose?: boolean;
  defaultOpen?: boolean;
  openOverride?: boolean;
  onOpenChange?: (open: boolean) => void;
  onInteractionStart?: () => number;
  onInteractionEnd?: (token: number, followOutput?: boolean) => void;
}) {
  const [uncontrolledOpen, setUncontrolledOpen] = useState<boolean>();
  const open = openOverride ?? aliasOpen ?? uncontrolledOpen ?? defaultOpen;
  // Promote only an explicit choice. A restored history row may no longer
  // have the temporary stream ID, even if the reader never clicked again.
  useLayoutEffect(() => {
    if (openOverride == null && aliasOpen != null) onOpenChange?.(aliasOpen);
  }, [openOverride, aliasOpen, onOpenChange]);
  const tapGuard = useRef(new PointerTapGuard());
  const interaction = useProcessInteraction(onInteractionStart, onInteractionEnd);
  const setOpen = (next: boolean) => {
    setUncontrolledOpen(next);
    onOpenChange?.(next);
  };
  return (
    <details className={className} data-process-item={itemKey} data-process-alias={aliasKey} open={open}>
      <summary
        onPointerDown={(event) => {
          if (event.pointerType === "mouse" && event.button === 0) {
            // WebKit can start a range in the next selectable paragraph even
            // when this control has user-select:none. Suppress only the mouse
            // selection default, preserving focus, clicks and native touch pan.
            event.preventDefault();
            event.currentTarget.focus({ preventScroll: true });
          }
          tapGuard.current.pointerDown(
            event.pointerId, event.clientX, event.clientY,
          );
          event.currentTarget.setPointerCapture?.(event.pointerId);
          interaction.begin(event.pointerId);
        }}
        onPointerMove={(event) => {
          if (tapGuard.current.pointerMove(
            event.pointerId, event.clientX, event.clientY,
          )) {
            interaction.cancel(event.pointerId);
            releaseDraggedPointer(
              event.currentTarget, event.pointerId, event.pointerType);
          }
        }}
        onPointerUp={(event) => {
          tapGuard.current.pointerUp(event.pointerId);
          interaction.release(event.pointerId);
        }}
        onPointerCancel={(event) => {
          interaction.cancel(event.pointerId);
          cancelDraggedPointer(
            tapGuard.current,
            event.currentTarget, event.pointerId, event.pointerType);
        }}
        onClick={(event) => {
          event.preventDefault();
          if (!tapGuard.current.consumeClick(event.detail)) return;
          // The pointer-down focus above can inherit the previous control's
          // keyboard focus ring. Keep it only for keyboard activation.
          if (event.detail > 0 && event.currentTarget.closest(".dsh-process")) event.currentTarget.blur();
          setOpen(!open);
        }}>
        {summary}
      </summary>
      {(!unmountOnClose || open) && children}
    </details>
  );
}

const PROCESS_IC: Record<ProcessBlock["processKind"], string> = {
  reasoning: "spark",
  plan: "plan",
  command: "bash",
  file_change: "code",
  mcp: "term",
  agent: "spark",
  hook: "shield",
  server_tool: "term",
  web_search: "research",
  task: "plan",
  terminal: "bash",
  model: "cpu",
  safety: "shield",
  diff: "code",
  compaction: "simplify",
};

interface ProcessHistoryImageRef {
  image_id: string;
  media_type: string;
  width: number;
  height: number;
  byte_size: number;
}

function processImageRef(input?: Record<string, unknown> | null):
  ProcessHistoryImageRef | null {
  const value = input?.history_image;
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const ref = value as Record<string, unknown>;
  if (typeof ref.image_id !== "string"
      || typeof ref.media_type !== "string"
      || typeof ref.width !== "number"
      || typeof ref.height !== "number"
      || typeof ref.byte_size !== "number") return null;
  return ref as unknown as ProcessHistoryImageRef;
}

function ProcessImagePreview({
  path,
  previewId,
  imageAssets,
  onLoadImage,
  onAuthorizeImage,
  historyTurnId,
  historyRef,
  historyImageAssets,
  onLoadHistoryImage,
  onPreviewImage,
  onPreviewHistoryImage,
  generated = false,
  dimensions,
}: {
  path: string;
  previewId?: string;
  imageAssets?: Record<string, InlineImageAsset>;
  onLoadImage?: (path: string, previewId?: string) => boolean;
  onAuthorizeImage?: (
    authorization: PreviewAuthorizationState,
    decision: "allow" | "deny",
  ) => boolean;
  historyTurnId?: string;
  historyRef?: ProcessHistoryImageRef | null;
  historyImageAssets?: Record<string, HistoryImageAsset>;
  onLoadHistoryImage?: (
    turnId: string,
    imageId: string,
    variant: HistoryImageVariant,
  ) => boolean;
  onPreviewImage?: (src: string, alt: string) => void;
  onPreviewHistoryImage?: (turnId: string, imageId: string) => void;
  generated?: boolean;
  dimensions?: { width: number; height: number };
}) {
  const liveAsset = !historyRef && previewId ? imageAssets?.[previewId] : undefined;
  const useHistory = !!historyRef;
  const historyAsset = historyTurnId && historyRef && useHistory
    ? historyImageAssets?.[historyImageAssetKey(
        historyTurnId, historyRef.image_id, "thumbnail")]
    : undefined;
  useEffect(() => {
    if (useHistory && historyTurnId && historyRef) {
      if (!historyAsset) {
        onLoadHistoryImage?.(
          historyTurnId, historyRef.image_id, "thumbnail");
      }
      return;
    }
    if (previewId && !liveAsset && path) {
      onLoadImage?.(path, previewId);
    }
  }, [
    historyAsset,
    historyRef,
    historyTurnId,
    liveAsset,
    onLoadHistoryImage,
    onLoadImage,
    path,
    previewId,
    useHistory,
  ]);
  const asset = useHistory ? historyAsset : liveAsset;
  const src = asset?.status === "ready" && asset.data && asset.mediaType
    ? `data:${asset.mediaType};base64,${asset.data}`
    : null;
  const canLoad = Boolean(
    (historyTurnId && historyRef) || previewId,
  );
  const width = dimensions?.width ?? asset?.width;
  const height = dimensions?.height ?? asset?.height;
  const ratio = width && height && width > 0 && height > 0 ? `${width} / ${height}` : "16 / 9";
  if (!useHistory && liveAsset?.authorization) {
    return <PreviewAuthorizationPrompt
      authorization={liveAsset.authorization}
      compact
      onDecision={onAuthorizeImage} />;
  }
  return (
    <button type="button" className={"process-image-preview" + (generated ? " generated-image-preview" : "")}
      disabled={!canLoad}
      aria-label={
        generated ? (src ? "预览生成的图片" : "加载生成的图片") : src
          ? "预览查看过的图片"
          : canLoad ? "加载查看过的图片" : "等待图片读取完成"
      }
      onClick={() => {
        if (useHistory && historyTurnId && historyRef) {
          onLoadHistoryImage?.(
            historyTurnId, historyRef.image_id, "full");
          onPreviewHistoryImage?.(historyTurnId, historyRef.image_id);
          return;
        }
        if (src) {
          onPreviewImage?.(src, path || (generated ? "生成的图片" : "查看过的图片"));
        } else if (previewId) {
          onLoadImage?.(path, previewId);
        }
      }}>
      {generated ? <span className="generated-image-frame" style={{ aspectRatio: ratio }}>
        {src ? <img src={src} alt="" width={width} height={height} />
          : <span className="process-image-placeholder">
              <span>{asset?.status === "error" ? "图片加载失败 · 点击重试"
                : !canLoad ? "生成的图片暂不可用" : "正在加载图片…"}</span>
            </span>}
      </span> : src
        ? <img src={src} alt="" width={asset?.width} height={asset?.height} />
        : <span className="process-image-placeholder">
            <Icon name="read" size={16} />
          </span>}
      {!generated && <span>{path || "查看过的图片"}</span>}
    </button>
  );
}

export function GeneratedImagePreview({ block, ...props }: {
  block: ProcessBlock;
} & Omit<ComponentProps<typeof ProcessImagePreview>, "path" | "previewId" | "historyRef" | "generated">) {
  const ref = processImageRef(block.input);
  // Retain only the snapshot id through live -> canonical projection changes.
  // Bytes remain in the scoped LRU: eviction and invalidation still win.
  const snapshotRef = useRef<{ imageId?: string; previewId?: string }>({});
  if (snapshotRef.current.imageId !== ref?.image_id) {
    snapshotRef.current = { imageId: ref?.image_id };
  }
  if (typeof block.input?.preview_id === "string") {
    snapshotRef.current.previewId = block.input.preview_id;
  }
  const previewId = snapshotRef.current.previewId;
  const live = previewId ? props.imageAssets?.[previewId] : undefined;
  const readyHistory = ref
    ? readyGeneratedImageAsset(props.historyImageAssets, ref.image_id) : undefined;
  const historyAsset = readyHistory ?? (ref && props.historyTurnId
    ? props.historyImageAssets?.[historyImageAssetKey(props.historyTurnId, ref.image_id, "full")]
    : undefined);
  const history = ref && props.historyTurnId && (readyHistory
    || (props.onLoadHistoryImage && (!previewId || live?.status === "error")));
  const dimensions = ref ?? live;
  const path = filePathsFromInput(block.input)[0] ?? "";
  const open = () => {
    if (readyHistory) {
      props.onPreviewImage?.(`data:${readyHistory.mediaType};base64,${readyHistory.data}`, "生成的图片");
    } else if (history && ref && props.historyTurnId) {
      props.onLoadHistoryImage?.(props.historyTurnId, ref.image_id, "full");
      props.onPreviewHistoryImage?.(props.historyTurnId, ref.image_id);
    } else if (live?.status === "ready" && live.data && live.mediaType) {
      props.onPreviewImage?.(`data:${live.mediaType};base64,${live.data}`, "生成的图片");
    } else if (previewId) props.onLoadImage?.(path, previewId);
  };
  return <figure className="generated-output">
    {history && ref && props.historyTurnId ? <div className="generated-history-image">
      {/* Reuse history intersection loading and eviction guards. */}
      <HistoryUserImage turnId={props.historyTurnId} imageId={ref.image_id}
        width={ref.width} height={ref.height} label="生成的图片" variant="full"
        asset={historyAsset}
        onLoad={props.onLoadHistoryImage}
        onPreview={open} />
    </div> : <ProcessImagePreview {...props} generated path={path} previewId={previewId}
      dimensions={ref ?? (live?.width && live.height ? { width: live.width, height: live.height } : undefined)} />}
    <figcaption><Icon name="read" size={14} /><span>生成的图片</span>
      {!!dimensions?.width && !!dimensions.height && <span className="generated-image-size">· {dimensions.width} × {dimensions.height}</span>}
      {(history || previewId) && <button type="button" className="generated-image-open" onClick={open}>
        <Icon name="expand" size={13} />查看大图</button>}
    </figcaption>
  </figure>;
}

export function ProcessActivity({ block, groupedEngine, onOpenFile, imageAssets, onLoadImage,
  onAuthorizeImage,
  historyTurnId, historyImageAssets, onLoadHistoryImage,
  onPreviewImage, onPreviewHistoryImage, openOverride, onOpenChange,
  onInteractionStart, onInteractionEnd, onOpenAgent }: {
  block: ProcessBlock;
  groupedEngine?: Engine;
  onOpenFile?: (path: string, line?: number) => void;
  imageAssets?: Record<string, InlineImageAsset>;
  onLoadImage?: (path: string, previewId?: string) => boolean;
  onAuthorizeImage?: (
    authorization: PreviewAuthorizationState,
    decision: "allow" | "deny",
  ) => boolean;
  historyTurnId?: string;
  historyImageAssets?: Record<string, HistoryImageAsset>;
  onLoadHistoryImage?: (
    turnId: string,
    imageId: string,
    variant: HistoryImageVariant,
  ) => boolean;
  onPreviewImage?: (src: string, alt: string) => void;
  onPreviewHistoryImage?: (turnId: string, imageId: string) => void;
  openOverride?: boolean;
  onOpenChange?: (open: boolean) => void;
  onInteractionStart?: () => number;
  onInteractionEnd?: (token: number, followOutput?: boolean) => void;
  onOpenAgent?: (runId: string, title?: string) => void;
}) {
  const compact = supportsProcessStyle(groupedEngine);
  if (groupedEngine && block.processKind === "compaction" && block.phase !== "snapshot") {
    // Keep the running row stable. Internal correlation IDs never form a body.
    const busy = block.status === "running" || block.status === "pending";
    const summary = busy ? undefined : block.summary?.trim() || block.detail?.trim();
    const short = block.status === "succeeded" && summary && shortCompactionUsage(summary);
    const label = <>
      <DshActivityLabel icon="simplify" title={block.title} status={block.status}
        summary={short ? undefined : summary} showChevron={false} />
      {short && summary && <CompactionUsage full={summary} short={short} />}
    </>;
    const className = "dsh-process-row dsh-compaction";
    if (busy || block.duration_ms == null) return <div className={className}>{label}</div>;
    return <ProcessDisclosure className={className} summary={label} unmountOnClose
      openOverride={openOverride} onOpenChange={onOpenChange}
      onInteractionStart={onInteractionStart} onInteractionEnd={onInteractionEnd}>
      <div className="dsh-row-body">
        {short && <span className="compaction-description">{summary}</span>}
        <div className="tool-meta">{durationLabel(block.duration_ms)}</div>
      </div>
    </ProcessDisclosure>;
  }
  if (groupedEngine === "codex" && isCodexTaskReceipt(block)) {
    // Task callbacks contain a status label and plain output, not command parameters.
    const timeout = block.status === "failed" && block.summary === "任务超时";
    const label = <>
      <DshActivityLabel icon="layers" title={block.title} showChevron={false}
        status={timeout ? undefined : block.status} />
      {timeout && <span className="dsh-activity-error">超时</span>}
      {block.status === "succeeded" && <span className="dsh-activity-outcome">已完成</span>}
    </>;
    const output = block.detail || block.output;
    if (!output) return <div className="dsh-process-row">{label}</div>;
    return <ProcessDisclosure className="dsh-process-row codex-task-result" summary={label} unmountOnClose
      openOverride={openOverride} onOpenChange={onOpenChange}
      onInteractionStart={onInteractionStart} onInteractionEnd={onInteractionEnd}>
      <div className="dsh-row-body">
        <div className="dsh-command dsh-command-line" data-status={block.status}>
          <pre className="dsh-command-output">{output}{block.truncated && "\n…（输出已截断）"}</pre>
          <ProcessCopyButton text={output} label="复制任务输出" icon />
        </div>
      </div>
    </ProcessDisclosure>;
  }
  if (!groupedEngine && block.processKind === "compaction" && !block.done && block.status === "running") {
    return (
      <div className="process-activity process-compaction-running" role="status">
        <span className="compact-motion" aria-hidden="true">
          <i /><i /><i /><i /><i />
        </span>
        <span className="process-item-title">正在压缩上下文</span>
      </div>
    );
  }
  // Older cached Codex cards include receivers but no explicit drill-down ID.
  const receivers = block.processKind === "agent" && Array.isArray(block.input?.receivers)
    ? block.input.receivers : undefined;
  const targets = receivers && receivers.length <= 32
    ? [...new Set(receivers.filter((id): id is string =>
      typeof id === "string" && /^[A-Za-z0-9][A-Za-z0-9-]{0,127}$/.test(id)))] : [];
  // Old history projections could collapse an empty receiver list to null.
  const emptyWait = ["wait", "wait_agent", "waitAgent"].includes(block.tool ?? "")
    && typeof block.input?.agent_run_id !== "string"
    && (block.input?.receivers === null || (receivers !== undefined && !targets.length));
  const inlineAgent = block.processKind === "agent" && (block.input?.agent_run_id === null || emptyWait);
  if (!inlineAgent && targets.length > 1 && onOpenAgent) {
    return <ProcessDisclosure className="process-activity" unmountOnClose
      openOverride={openOverride} onOpenChange={onOpenChange}
      onInteractionStart={onInteractionStart} onInteractionEnd={onInteractionEnd}
      summary={<><Icon name="spark" size={15} />{block.title} · {targets.length} 个代理
        <span className="process-item-status">{statusIcon(block)}</span><Icon name="chev" size={14} /></>}>
      <AgentTargets targets={targets} onOpen={onOpenAgent} />
    </ProcessDisclosure>;
  }
  const runId = typeof block.input?.agent_run_id === "string" ? block.input.agent_run_id
    : targets.length === 1 ? "codex-agent:" + targets[0] : block.item_id;
  if ((block.processKind === "agent" && !inlineAgent || block.processKind === "task" && block.item_id.startsWith("dsh-job-")) && onOpenAgent) {
    return (
      <button type="button"
        className={`process-activity process-agent-card process-${block.status}`}
        onClick={() => onOpenAgent(runId, block.title)}>
        <span className="process-item-ic"><Icon name="spark" size={15} /></span>
        <span className="process-agent-copy">
          <span className="process-item-title">{block.title}</span>
          {block.processKind === "agent" && <AgentSettingsLabel
            runId={runId}
            running={!block.done} />}
          {(block.progress || block.summary) && (
            <span className="process-agent-summary">
              {block.progress || block.summary}
            </span>
          )}
        </span>
        {!(block.server === "dsh" && block.tool === "subagent_reference") && (
          groupedEngine ? <DshOutcome status={block.status} />
            : <span className="process-item-status">{statusIcon(block)}</span>
        )}
        {!compact && <span className="process-item-chev"><Icon name="chev" size={14} /></span>}
      </button>
    );
  }
  const displayInput = { ...block.input };
  if (block.processKind === "agent") delete displayInput.agent_run_id;
  if (block.processKind === "task") delete displayInput.task_origin;
  if (block.processKind === "compaction") delete displayInput.compaction_started_id;
  const imageView = block.tool?.toLowerCase().replaceAll("_", "") === "viewimage";
  const imagePath = imageView
    ? filePathsFromInput(block.input)[0] ?? ""
    : "";
  const previewId = imageView && typeof block.input?.preview_id === "string"
    ? block.input.preview_id
    : undefined;
  const historyRef = imageView ? processImageRef(block.input) : null;
  const filePaths = block.processKind === "file_change"
    ? filePathsFromInput(block.input) : [];
  const semanticIcon = (
    block.processKind === "file_change" || block.processKind === "diff"
    || imageView
  )
    ? presentFileOperation(
        imageView
          ? "view_image"
          : block.processKind === "file_change" ? "filechange" : "apply_patch",
        block.input ?? {},
      )?.icon
    : undefined;
  const compactCommand = compact && block.command && ["command", "task"].includes(block.processKind);
  const icon = compactCommand ? "term" : semanticIcon ?? PROCESS_IC[block.processKind];
  const inlineSummary = groupedEngine && block.processKind === "command" && !block.summary?.includes("\n");
  const omitInput = [...(block.command ? ["command", "cmd"] : []), ...(block.cwd ? ["cwd", "workdir"] : [])];
  const compactSummary = !!groupedEngine && block.processKind === "compaction"
    && block.status === "succeeded" && !block.summary?.includes("\n");
  const summaryInLabel = (groupedEngine === "codex" && inlineAgent) || compactSummary;
  const hasBody = !!((!inlineSummary && !summaryInLabel && block.summary) || block.detail || block.output || block.diff
    || block.progress || block.explanation || block.command || block.cwd
    || block.plan?.length || block.exit_code != null || block.duration_ms != null
    || (compact && !filePaths.length && !imageView
      ? readableToolInput(displayInput, omitInput).length : Object.keys(displayInput).length));
  const body = (
    <>
      {block.progress && <div className="process-progress">{block.progress}</div>}
      {block.explanation && <div className="process-copy">{block.explanation}</div>}
      {block.plan && block.plan.length > 0 && (
        <ol className="process-plan">
          {block.plan.map((entry, index) => (
            <li key={`${index}-${entry.step}`} className={`plan-${entry.status}`}>
              <span>{entry.status === "completed" ? "✓" : entry.status === "inProgress" ? "•" : "○"}</span>
              <span>{entry.step}</span>
            </li>
          ))}
        </ol>
      )}
      {block.command && (compactCommand
        ? <DshCommandDetails command={block.command} status={block.status}
          output={block.output ?? undefined} truncated={block.truncated} exitCode={block.exit_code}
          claudeLabel={groupedEngine === "codex" ? "终端" : block.tool && block.tool.toLowerCase() !== "bash" ? "命令" : "Bash"} />
        : <pre className="tool-pre process-command">$ {displayCommand(block.command)}</pre>)}
      {block.cwd && <div className="process-meta">{block.cwd}</div>}
      {block.summary && !summaryInLabel && !imageView && !(compactCommand && block.summary.trim() === block.title.trim())
        && <div className="process-copy">{block.summary}</div>}
      {block.detail && (groupedEngine === "codex" && inlineAgent
        ? <div className="process-copy">{block.detail}</div>
        : <ToolOutput output={block.detail} label={inlineAgent ? "消息" : "详情"} />)}
      {onOpenFile && filePaths.map((filePath) => (
        <button key={filePath} type="button" className="process-file-link"
          onClick={() => onOpenFile(filePath)}>
          <Icon name="file" size={14} /><span>{filePath}</span>
        </button>
      ))}
      {imageView && (
        <ProcessImagePreview path={imagePath} previewId={previewId}
          imageAssets={imageAssets} onLoadImage={onLoadImage}
          onAuthorizeImage={onAuthorizeImage}
          historyTurnId={historyTurnId} historyRef={historyRef}
          historyImageAssets={historyImageAssets}
          onLoadHistoryImage={onLoadHistoryImage}
          onPreviewImage={onPreviewImage}
          onPreviewHistoryImage={onPreviewHistoryImage} />
      )}
      {Object.keys(displayInput).length > 0
        && filePaths.length === 0 && !imageView && (
        <ToolInput input={displayInput} omit={omitInput} showRaw={!compact} />
      )}
      {block.output && !compactCommand && <ToolOutput output={block.output} truncated={block.truncated} />}
      {block.diff && <pre className="tool-pre tool-diff">{block.diff}</pre>}
      {!(groupedEngine === "codex" && compactCommand) && (block.exit_code != null || block.duration_ms != null) && (
        <div className="tool-meta">
          {block.exit_code != null && <span>exit {block.exit_code}</span>}
          {block.duration_ms != null && <span>{durationLabel(block.duration_ms)}</span>}
        </div>
      )}
    </>
  );

  if (groupedEngine) {
    const label = compact && block.processKind === "task"
      ? <DshActivityLabel icon={icon} title={block.title} showChevron={false} status={block.status} />
      : <DshProcessLabel block={block} icon={icon} expandable={!compact && hasBody} />;
    const rowClass = compactSummary ? "dsh-process-row dsh-compaction" : "dsh-process-row";
    if (!hasBody) return <div className={rowClass}>{label}</div>;
    return <ProcessDisclosure className={rowClass} summary={label} unmountOnClose
      openOverride={openOverride} onOpenChange={onOpenChange}
      onInteractionStart={onInteractionStart} onInteractionEnd={onInteractionEnd}>
      <div className="dsh-row-body">
        {block.tool === "model_retry"
          ? <>{block.summary && <div>{block.summary}</div>}{block.detail && <div>失败原因　{block.detail}</div>}</>
          : body}
      </div>
    </ProcessDisclosure>;
  }

  if (!hasBody) {
    return (
      <div className={`process-activity process-${block.status}`}>
        <span className="process-item-ic"><Icon name={icon} size={15} /></span>
        <span className="process-item-title">{block.title}</span>
        <span className="process-item-status">{statusIcon(block)}</span>
      </div>
    );
  }
  return (
    <ProcessDisclosure className={`process-activity process-${block.status}`}
      openOverride={openOverride} onOpenChange={onOpenChange}
      onInteractionStart={onInteractionStart}
      onInteractionEnd={onInteractionEnd}
      summary={
        <>
        <span className="process-item-ic"><Icon name={icon} size={15} /></span>
        <span className="process-item-title">{block.title}</span>
        <span className="process-item-status">{statusIcon(block)}</span>
        <span className="process-item-chev"><Icon name="chev" size={14} /></span>
        </>
      }>
        <div className="process-item-body">{body}</div>
    </ProcessDisclosure>
  );
}

function TimelineItem({ block, engine, grouped, onOpenFile, imageAssets, onLoadImage,
  onAuthorizeImage, onPreviewImage,
  historyTurnId, historyImageAssets, onLoadHistoryImage,
  onPreviewHistoryImage,
  itemOpen, onItemOpenChange, onInteractionStart, onInteractionEnd,
  onOpenAgent }: {
  block: Block;
  engine?: Engine;
  grouped: boolean;
  onOpenFile?: (path: string, line?: number) => void;
  imageAssets?: Record<string, InlineImageAsset>;
  onLoadImage?: (path: string, previewId?: string) => boolean;
  onAuthorizeImage?: (
    authorization: PreviewAuthorizationState,
    decision: "allow" | "deny",
  ) => boolean;
  onPreviewImage?: (src: string, alt: string) => void;
  historyTurnId?: string;
  historyImageAssets?: Record<string, HistoryImageAsset>;
  onLoadHistoryImage?: (
    turnId: string,
    imageId: string,
    variant: HistoryImageVariant,
  ) => boolean;
  onPreviewHistoryImage?: (turnId: string, imageId: string) => void;
  itemOpen?: (key: string) => boolean | undefined;
  onItemOpenChange?: (key: string, open: boolean) => void;
  onInteractionStart?: () => number;
  onInteractionEnd?: (token: number, followOutput?: boolean) => void;
  onOpenAgent?: (runId: string, title?: string) => void;
}) {
  if (block.kind === "process") {
    if (engine === "dsh" && isDshContext(block)) {
      return <div className="dsh-process-row">
        <DshActivityLabel icon="download" title={block.title} summary={block.summary} showChevron={false} />
      </div>;
    }
    const key = `process:${block.item_id}`;
    return <ProcessActivity
      block={block as ProcessBlock} groupedEngine={grouped ? engine : undefined} onOpenFile={onOpenFile}
      imageAssets={imageAssets} onLoadImage={onLoadImage}
      onAuthorizeImage={onAuthorizeImage}
      historyTurnId={historyTurnId}
      historyImageAssets={historyImageAssets}
      onLoadHistoryImage={onLoadHistoryImage}
      onPreviewImage={onPreviewImage}
      onPreviewHistoryImage={onPreviewHistoryImage}
      openOverride={itemOpen?.(key)}
      onOpenChange={(open) => onItemOpenChange?.(key, open)}
      onInteractionStart={onInteractionStart}
      onInteractionEnd={onInteractionEnd} onOpenAgent={onOpenAgent} />;
  }
  const text = block as TextBlock;
  if (text.channel === "thinking") {
    const key = `reasoning:${text.message_id}`;
    const alias = text.stream_message_id && `reasoning:${text.stream_message_id}`;
    const content = engine === "dsh" ? dshThinkingText(text.text) : text.text;
    if (grouped && !content.trim()) return null;
    return (
      <ProcessDisclosure className="process-reasoning" itemKey={key} unmountOnClose={grouped}
        defaultOpen={engine === "codex" ? !text.done : !grouped && (engine === "claude" || engine === "antigravity")}
        openOverride={itemOpen?.(key)} aliasKey={alias} aliasOpen={alias ? itemOpen?.(alias) : undefined}
        onOpenChange={(open) => {
          onItemOpenChange?.(key, open);
          if (alias && itemOpen?.(alias) !== open) onItemOpenChange?.(alias, open);
        }}
        onInteractionStart={onInteractionStart}
        onInteractionEnd={onInteractionEnd}
        summary={grouped ? <DshActivityLabel icon="analysis" title={text.done ? "思考" : "正在思考"} showChevron={false}
          status={text.done ? undefined : "running"}
          summary={engine === "dsh" ? dshThinkingPreview(content, text.done) : undefined} /> : <><Icon name="spark" size={14} />
          <span className="process-item-title">思考</span>
          <Icon name="chev" size={13} /></>}>
        <div className="process-reasoning-body"><MessageBlock text={content}
          done={text.done} onOpenFile={onOpenFile} imageAssets={imageAssets}
          onLoadImage={onLoadImage} onAuthorizeImage={onAuthorizeImage}
          onPreviewImage={onPreviewImage} /></div>
      </ProcessDisclosure>
    );
  }
  return <div className="process-commentary" data-process-item={grouped ? "commentary:" + text.message_id : undefined}
    data-process-alias={grouped && text.stream_message_id ? "commentary:" + text.stream_message_id : undefined}>
    <MessageBlock text={text.text} done={text.done} onOpenFile={onOpenFile} imageAssets={imageAssets}
    onLoadImage={onLoadImage} onAuthorizeImage={onAuthorizeImage}
    onPreviewImage={onPreviewImage} /></div>;
}

// A question is an interaction, never part of a collapsed run of tool calls.
// Split before grouping so the rest of each run retains its original order.
function displayTimelineRows(items: Block[], engine: Engine, grouped: boolean, calls?: Map<string, QuestionRecord[]>) {
  if (!calls?.size) {
    const rows = groupTimelineRows(items);
    return grouped ? groupDshActivity(rows, engine) : rows;
  }
  const result: (ReturnType<typeof groupDshActivity>[number] | { kind: "question"; entry: QuestionRecord })[] = [];
  const remaining = new Map(calls);
  let chunk: Block[] = [];
  const flush = () => {
    const rows = groupTimelineRows(chunk);
    result.push(...(grouped ? groupDshActivity(rows, engine) : rows));
    chunk = [];
  };
  for (const block of items) {
    const id = block.kind === "tool" ? block.tool_use_id
      : block.kind === "text" && block.delivery === "async" ? "async/" + block.message_id : undefined;
    if (!id || !calls.has(id)) {
      chunk.push(block);
      continue;
    }
    flush();
    for (const entry of remaining.get(id) ?? []) result.push({ kind: "question", entry });
    remaining.delete(id);
  }
  flush();
  // A paged process can exclude a call from the current detail window.
  // Keep its searchable receipt accessible without fetching every page.
  return [...[...remaining.values()].flat().map(entry => ({ kind: "question" as const, entry })), ...result];
}

function groupTimelineRows(items: Block[]): TimelineRow[] {
  const rows: TimelineRow[] = [];
  for (const block of items) {
    if (block.kind !== "tool") {
      rows.push({ kind: "item", block });
      continue;
    }
    const previous = rows[rows.length - 1];
    if (previous?.kind === "tools") previous.tools.push(block);
    else rows.push({ kind: "tools", tools: [block] });
  }
  return rows;
}

// A classic group may gain calls at either edge while losing its first call
// at the other. Keep the React key of a surviving group so its disclosure
// and any open tool cards stay mounted. Only index the committed window.
function useToolGroupKey(enabled: boolean) {
  const committed = useRef<{ keys: Map<string, number>; serial: number } | null>(null);
  const previous = committed.current;
  const next = enabled ? { keys: new Map<string, number>(), serial: previous?.serial ?? 0 } : null;
  const used = enabled ? new Set<number>() : null;
  useLayoutEffect(() => { committed.current = next; });
  return (tools: ToolBlock[]) => {
    if (!next || !used) return tools[0].tool_use_id;
    let key: number | undefined;
    for (const tool of tools) {
      const old = previous?.keys.get(tool.tool_use_id);
      if (old !== undefined && !used.has(old)) {
        key = old;
        break;
      }
    }
    // A split can only inherit the original group's key once.
    key ??= ++next.serial;
    used.add(key);
    for (const tool of tools) next.keys.set(tool.tool_use_id, key);
    return key;
  };
}

const TERMINAL_PROCESS_STATUSES = new Set([
  "succeeded", "failed", "declined", "cancelled", "interrupted",
]);

function isCommandTool(block: ToolBlock): boolean {
  if (block.category === "command") return true;
  return ["bash", "shell", "commandexecution"].includes(
    block.tool.toLowerCase(),
  );
}

function isGenericCommandTitle(title: string | null | undefined): boolean {
  return !title || title === "运行命令" || title === "Run command";
}

function isPayloadFreeUnfinishedCommandShell(block: Block): boolean {
  if (block.kind === "text") return false;
  if (block.kind === "tool") {
    if (block.done || !isCommandTool(block)) return false;
    const result = block.result;
    const hasPayload = Object.keys(block.input).length > 0
      || !isGenericCommandTitle(block.title)
      || !!block.server
      || !!block.output
      || !!block.diff
      || !!block.progress
      || !!result?.content
      || !!result?.summary
      || !!result?.diff
      || result?.status != null
      || result?.exit_code != null
      || result?.duration_ms != null
      || result?.is_error === true;
    return !hasPayload;
  }
  if (block.processKind !== "command"
      || block.done
      || TERMINAL_PROCESS_STATUSES.has(block.status)) return false;
  const hasPayload = !!block.command
    || !!block.output
    || !!block.diff
    || !!block.summary
    || !!block.detail
    || !!block.progress
    || !!block.explanation
    || !!block.plan?.length
    || !!(block.input && Object.keys(block.input).length > 0)
    || !!block.cwd
    || !!block.server
    || !!block.tool
    || block.exit_code != null
    || block.duration_ms != null;
  return !hasPayload;
}

function SlowDetailHint() {
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setSlow(true), 800);
    return () => clearTimeout(timer);
  }, []);
  return slow ? <div className="process-detail-loading" role="status">正在读取过程…</div> : null;
}

function ProcessRows({ grouped, live, children, pages, onReadStep, full, onRestore }: {
  full?: boolean;
  onRestore?: () => void;
  grouped: boolean; live: boolean; children: ReactNode; pages?: ViewportPages;
  onReadStep?: () => (() => void) | undefined;
}) {
  return grouped ? <ActivityViewport full={full} live={live} pages={pages} onReadStep={onReadStep} onRestore={onRestore}>{children}</ActivityViewport>
    : <div className="process-timeline">{children}</div>;
}

export function ProcessTimeline({ blocks, done, hasAnswer, active, foregroundPaused, outcome, problem, durationMs, startTs, doneTs, onOpenFile,
  totalCount, deferredCount = 0, detailPending = false, detailLoading = false,
  quietDetailLoading = false, detailError, detailRevision, onLoadDetail,
  onRetryDetail,
  canLoadEarlier = false, canLoadNewer = false,
  onLoadEarlier, onLoadNewer, pages, onReadPage,
  imageAssets, onLoadImage, onAuthorizeImage, onPreviewImage, engine = "claude",
  historyTurnId, historyImageAssets, onLoadHistoryImage,
  onPreviewHistoryImage,
  externalPlanItemId,
  sessionMessages, sessionLink, onOpenSession,
  lastCommentary, questionSummaries, asyncCalls, questionTarget, onQuestionReveal,
  openOverride, onOpenChange, itemOpen, onItemOpenChange, preserveToolGroups,
  autoCollapseOnDone = true, detailAnchorKey,
  onInteractionStart, onInteractionEnd, onReadStep, onProcessRestore, onOpenAgent }: {
  onProcessRestore?: (section?: HTMLElement) => void;
  blocks: Block[];
  lastCommentary?: string | null;
  questionSummaries?: ClaudeQuestionSummary[] | null;
  asyncCalls?: Map<string, QuestionRecord[]>;
  questionTarget?: QuestionTarget;
  onQuestionReveal?: (element: HTMLElement) => void;
  done: boolean;
  /** The parent renders a final answer immediately after this process. */
  hasAnswer?: boolean;
  /** Whether this process shell describes the turn's active live phase. */
  active?: boolean;
  /** The engine confirmed a foreground pause while background work remains pending. */
  foregroundPaused?: boolean;
  /** An enclosing terminal failure is separate from individual tool results. */
  outcome?: "failed" | "interrupted";
  problem?: string;
  durationMs?: number;
  startTs?: number;
  doneTs?: number;
  onOpenFile?: (path: string, line?: number) => void;
  totalCount?: number;
  deferredCount?: number;
  /** A continuation shares its parent's detail request, but not its item count. */
  detailPending?: boolean;
  detailLoading?: boolean;
  quietDetailLoading?: boolean;
  detailRevision?: string | null;
  detailError?: string | null;
  onLoadDetail?: (automatic?: boolean) => boolean | void;
  onRetryDetail?: () => boolean | void;
  canLoadEarlier?: boolean;
  canLoadNewer?: boolean;
  onLoadEarlier?: () => void;
  onLoadNewer?: () => void;
  pages?: ProcessPages;
  onReadPage?: (cursor: string) => boolean | void;
  imageAssets?: Record<string, InlineImageAsset>;
  onLoadImage?: (path: string, previewId?: string) => boolean;
  onAuthorizeImage?: (
    authorization: PreviewAuthorizationState,
    decision: "allow" | "deny",
  ) => boolean;
  onPreviewImage?: (src: string, alt: string) => void;
  historyTurnId?: string;
  historyImageAssets?: Record<string, HistoryImageAsset>;
  onLoadHistoryImage?: (
    turnId: string,
    imageId: string,
    variant: HistoryImageVariant,
  ) => boolean;
  onPreviewHistoryImage?: (turnId: string, imageId: string) => void;
  engine?: Engine;
  /** The session-level progress strip owns this plan instead of this row. */
  externalPlanItemId?: string | null;
  autoCollapseOnDone?: boolean;
  detailAnchorKey?: string;
  openOverride?: boolean;
  preserveToolGroups?: boolean;
  onOpenChange?: (open: boolean) => void;
  itemOpen?: (key: string) => boolean | undefined;
  onItemOpenChange?: (key: string, open: boolean) => void;
  onInteractionStart?: () => number;
  onInteractionEnd?: (token: number, followOutput?: boolean) => void;
  onReadStep?: BeginProcessRead;
  onOpenAgent?: (runId: string, title?: string) => void;
} & SessionMessageToolContext) {
  const { grouped, keepReplies, full, sticky } = useProcessAppearance(engine);
  // Agent details have no ChatView bookmark owner. Keep the reader's
  // choices at the timeline level so changing a row's parent is harmless.
  const [localItems, setLocalItems] = useState<Record<string, boolean>>({});
  const readItem = itemOpen ?? (key => localItems[key]);
  const rememberItem = onItemOpenChange ?? ((key, value) =>
    setLocalItems(previous => ({ ...previous, [key]: value })));
  const compact = grouped && supportsProcessStyle(engine);
  const groupedLive = grouped && !done && !foregroundPaused;
  const retainedPlanBlock = useRef<ProcessBlock | null>(null);
  // Keep answering in the native dialog. Show its read-only receipt at
  // the same position as the original message in the process.
  const projectedItems = presentableProcessBlocks(blocks, engine,
    asyncCalls?.size ? id => asyncCalls.has("async/" + id) : undefined);
  const needsAuthoritativeDetail = deferredCount > 0 || detailPending;
  // Summary History may include bounded lifecycle/tool shells so the header can
  // report that work exists, but their inputs and outputs are intentionally
  // absent. Hide only those payload-free command shells: a same-revision cache
  // may already contain useful recent rows which must remain visible while one
  // click fetches the rest of the authoritative detail.
  const items = needsAuthoritativeDetail
    ? projectedItems.filter(
        (block) => !isPayloadFreeUnfinishedCommandShell(block),
      )
    : projectedItems;
  const planBlocks = items.filter((block): block is ProcessBlock =>
    block.kind === "process" && block.processKind === "plan");
  // Prefer the newest structured update for the compact progress control. A
  // turn can also contain older free-form plan records with a different item
  // id; keep those in chronology instead of deleting every plan-shaped row.
  const planBlock = [...planBlocks].reverse().find(
    (block) => block.plan != null) ?? planBlocks.at(-1);
  // Authoritative detail replaces the provisional cache page before all older
  // pages arrive. Keep the already-painted plan affordance mounted through that
  // transition; otherwise one click makes its own popover disappear briefly.
  if (planBlock) retainedPlanBlock.current = planBlock;
  const visiblePlanBlock = planBlock ?? retainedPlanBlock.current;
  const inlinePlanBlock = visiblePlanBlock?.item_id === externalPlanItemId
    ? null : visiblePlanBlock;
  const timelineItems = planBlock
    ? items.filter((block) => block !== planBlock)
    : items;
  const processActive = !foregroundPaused && (active ?? (!done && (
    hasActiveProcess(projectedItems) || projectedItems.length > 0
  )));
  const foregroundItems = done ? projectedItems.filter((block) => !(
    block.kind === "process" && block.background === true
  )) : projectedItems;
  const collapseReady = foregroundPaused || (done && !processActive
    && (!!outcome || !hasActiveProcess(foregroundItems)));
  const processSettled = !processActive;
  const terminalOutcome = processSettled && done ? outcome : undefined;
  const compactInterrupted = compact && terminalOutcome === "interrupted";
  const [uncontrolledOpen, setUncontrolledOpen] = useState(!collapseReady);
  const [autoCollapsed, setAutoCollapsed] = useState(false);
  const open = openOverride ?? uncontrolledOpen;
  const captureFold = useProcessFold(open, sticky, groupedLive, grouped ? onReadStep : undefined, onProcessRestore);
  const [localDetailError, setLocalDetailError] = useState<string | null>(null);
  const [failedPage, setFailedPage] = useState<string>();
  useEffect(() => {
    if (!open || detailLoading || (failedPage !== pages?.older && failedPage !== pages?.newer)) {
      setFailedPage(undefined);
    }
  }, [open, detailLoading, failedPage, pages?.older, pages?.newer]);
  const [now, setNow] = useState(Date.now());
  const manuallyToggled = useRef(false);
  const wasDone = useRef(done);
  const detailKey = JSON.stringify([historyTurnId, detailRevision]);
  const detailAttempt = useRef<{ key?: string; requested: boolean }>({ requested: false });
  const tapGuard = useRef(new PointerTapGuard());
  const interaction = useProcessInteraction(onInteractionStart, onInteractionEnd);

  useLayoutEffect(() => {
    // Grouped mode closes once at the terminal boundary, even if
    // the user inspected live steps. Never close a reopened history row.
    const justFinished = grouped && done && !wasDone.current;
    wasDone.current = done;
    if (!autoCollapseOnDone || (!justFinished && (!collapseReady || manuallyToggled.current))
        || !uncontrolledOpen || openOverride != null) return;
    setAutoCollapsed(true);
    setUncontrolledOpen(false);
    onOpenChange?.(false);
  }, [autoCollapseOnDone, collapseReady, grouped, done, uncontrolledOpen, openOverride, onOpenChange]);
  useEffect(() => {
    if (detailLoading || !needsAuthoritativeDetail) {
      setLocalDetailError(null);
    }
  }, [detailLoading, needsAuthoritativeDetail]);
  useEffect(() => {
    if (!processActive) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [processActive]);

  useEffect(() => {
    // A restored/default-open disclosure needs the same request as a click.
    // One attempt per opening prevents rerenders, StrictMode and failed loads
    // from starting a retry loop. Explicit Retry remains available.
    if (detailAttempt.current.key !== detailKey || !open || !needsAuthoritativeDetail) {
      detailAttempt.current = { key: detailKey, requested: false };
      if (localDetailError) setLocalDetailError(null);
    }
    if (!open || !needsAuthoritativeDetail) return;
    if (detailLoading) {
      // The previous revision's loading bit can outlive its request for one
      // render. Only consume a versioned attempt when we start that read.
      if (detailRevision == null) detailAttempt.current.requested = true;
      return;
    }
    if (detailAttempt.current.requested || detailError || localDetailError || !onLoadDetail) return;
    detailAttempt.current.requested = true;
    if (onLoadDetail(true) === false) setLocalDetailError(DETAIL_REQUEST_ERROR);
  }, [open, needsAuthoritativeDetail, detailLoading, detailError, localDetailError,
    onLoadDetail, detailKey, detailRevision]);

  const questionCalls = supportsQuestionHistory(engine) ? claudeQuestions(timelineItems, questionSummaries, done) : undefined;
  if (questionCalls && asyncCalls) {
    for (const [id, entries] of asyncCalls) questionCalls.set(id, entries);
  }
  const questions = questionCalls ? [...questionCalls.values()].flat() : [];
  const [localTarget, setLocalTarget] = useState<QuestionTarget>();
  const reveal = questionTarget ?? localTarget;
  const hasTarget = reveal && questions.some(q => q.key === reveal.key);
  useLayoutEffect(() => {
    if (!hasTarget || open) return;
    manuallyToggled.current = true;
    setUncontrolledOpen(true);
    onOpenChange?.(true);
  }, [hasTarget, open, onOpenChange]);

  const hasDeferredOnly = timelineItems.length === 0 && needsAuthoritativeDetail;
  const waitingForContent = timelineItems.length === 0
    && !visiblePlanBlock && processActive;
  const visibleDetailError = detailError ?? localDetailError ?? (failedPage ? DETAIL_REQUEST_ERROR
    : pages?.stalled && !detailLoading ? "部分过程未加载" : null);
  const readPage = (cursor: string) => {
    if (onReadPage?.(cursor) === false) setFailedPage(cursor);
  };
  const showOuterDisclosure = timelineItems.length > 0 || questions.length > 0
    || hasDeferredOnly || waitingForContent || !!visibleDetailError
    || canLoadEarlier || canLoadNewer;
  const toolGroupKey = useToolGroupKey(!!preserveToolGroups && open && !grouped);
  if (!inlinePlanBlock && !showOuterDisclosure && !compactInterrupted) return null;
  // A completed timeline is collapsed. Do not allocate/group hundreds of
  // historical rows until the user actually opens it.
  const displayRows = open ? displayTimelineRows(timelineItems, engine, grouped, questionCalls) : [];
  const classic = !grouped && (engine === "claude" || engine === "codex");
  const separateCount = classic && !!questions.length;
  // Step numbers continue across commentary, questions and compression.
  let stepCount = 0;
  let callCount = 0;
  let firstStep = 0;
  let lastStep = 0;
  type FlowRow = TimelineRow | ProcessStep | { kind: "question"; entry: QuestionRecord };
  const flow = displayRows.flatMap<FlowRow>(row => {
    if (row.kind !== "activity") return [row];
    const steps = processSteps(row.rows, engine, stepCount);
    stepCount = steps.count;
    for (const step of steps.rows) if (step.kind === "step") {
      callCount += step.tools.length;
      firstStep ||= step.number;
      lastStep = step.number;
    }
    return steps.rows;
  });
  // Previous to-do calls are snapshots, even while this turn is running.
  const liveTodo = groupedLive ? timelineItems.findLast(
    (block): block is ToolBlock => block.kind === "tool" && isActivityTodo(block),
  ) : undefined;
  // Preserve the latest progress when a live reply moves back into the
  // timeline. Never duplicate an answer or fetch cold details for a preview.
  const fallback = !open && !hasAnswer && ((compact && done) || groupedLive)
    ? timelineItems.findLast((block): block is TextBlock => block.kind === "text"
      && block.channel === "commentary" && block.text.trim().length > 0)
      ?? (done && lastCommentary ? { kind: "text", channel: "commentary", done: true,
        message_id: "progress-preview", text: lastCommentary } satisfies TextBlock : undefined)
    : undefined;
  const keptReplies = !open && keepReplies
    ? timelineItems.filter((block): block is TextBlock =>
      block.kind === "text" && block.channel === "commentary")
    : fallback ? [fallback] : [];
  const toolCount = timelineItems.reduce(
    (count, block) => count + (block.kind === "tool" ? 1 : 0), 0);
  const countLabel = visibleDetailError && timelineItems.length === 0
    ? "加载失败"
    : totalCount != null && totalCount > 0
    ? `${Math.max(totalCount, timelineItems.length)} 项`
    : deferredCount > 0
    ? `${deferredCount} 项`
    : waitingForContent
      ? "等待响应"
    : timelineItems.length === 0 && (canLoadEarlier || canLoadNewer)
      ? "更多过程"
    : engine === "codex" && toolCount === timelineItems.length
      ? `${toolCount} 个工具调用`
      : `${timelineItems.length} 项`;
  const rawElapsed: number | null = collapseReady
    ? durationMs != null && durationMs > 0
      ? durationMs
      : startTs != null && doneTs != null
        ? engine === "codex" && durationMs === 0
          ? 0
          : Math.max(0, doneTs - startTs)
        : null
    : processActive
      ? startTs == null ? null : Math.max(0, now - startTs)
      : durationMs != null && durationMs > 0 ? durationMs : null;
  // Rounded sub-second intervals render as "0s", which looks like a broken
  // clock and can be resurrected from a pre-fix browser cache. Presence and
  // timing are independent: keep the process label, omit only the unusable
  // duration until at least one displayable second is available.
  const elapsed = rawElapsed != null && rawElapsed >= 500
    ? rawElapsed : null;
  const label = terminalOutcome ? presentTurnOutcome(terminalOutcome, problem)
    : processSettled ? "已处理" : "正在处理";
  const processLabel = (
    <span className={`turn-process-label ${processActive ? "running" : "done"} status-shimmer${processActive ? " is-active" : ""}`}>
      {compactInterrupted ? <span className="claude-interrupted-title">{label}</span> : label}
      {compactInterrupted && elapsed != null && <span className="claude-interrupted-sep" aria-hidden="true"> ·</span>}
      {elapsed == null ? null : ` ${durationLabel(elapsed)}`}
    </span>
  );
  const requestDetail = (load = onLoadDetail) => {
    if (!load) return;
    detailAttempt.current = { key: detailKey, requested: true };
    setLocalDetailError(null);
    if (load() === false) {
      setLocalDetailError(DETAIL_REQUEST_ERROR);
    }
  };
  const toggle = () => {
    manuallyToggled.current = true;
    setAutoCollapsed(false);
    const next = !open;
    if (next && needsAuthoritativeDetail && !detailLoading) requestDetail();
    setUncontrolledOpen(next);
    onOpenChange?.(next);
  };
  const pointerDown = (event: ReactPointerEvent<HTMLButtonElement>) => {
    tapGuard.current.pointerDown(event.pointerId, event.clientX, event.clientY);
    event.currentTarget.setPointerCapture?.(event.pointerId);
    interaction.begin(event.pointerId);
  };
  const pointerMove = (event: ReactPointerEvent<HTMLButtonElement>) => {
    if (tapGuard.current.pointerMove(
      event.pointerId, event.clientX, event.clientY,
    )) {
      interaction.cancel(event.pointerId);
      releaseDraggedPointer(
        event.currentTarget, event.pointerId, event.pointerType);
    }
  };
  const pointerUp = (event: ReactPointerEvent<HTMLButtonElement>) => {
    tapGuard.current.pointerUp(event.pointerId);
    interaction.release(event.pointerId);
  };
  const pointerCancel = (event: ReactPointerEvent<HTMLButtonElement>) => {
    interaction.cancel(event.pointerId);
    cancelDraggedPointer(
      tapGuard.current,
      event.currentTarget, event.pointerId, event.pointerType);
  };
  const renderRow = (row: TimelineRow) => (
    row.kind === "tools"
      ? <ToolGroup key={`tools-${toolGroupKey(row.tools)}`} tools={row.tools}
          active={processActive} sessionMessages={sessionMessages}
          sessionLink={sessionLink} onOpenSession={onOpenSession} />
      : <TimelineItem key={row.block.kind === "text"
          ? `text-${row.block.stream_message_id ?? row.block.message_id}` : `process-${row.block.item_id}`}
          block={row.block} engine={engine} grouped={grouped}
          onOpenFile={onOpenFile}
          imageAssets={imageAssets} onLoadImage={onLoadImage}
          onAuthorizeImage={onAuthorizeImage}
          onPreviewImage={onPreviewImage}
          historyTurnId={historyTurnId}
          historyImageAssets={historyImageAssets}
          onLoadHistoryImage={onLoadHistoryImage}
          onPreviewHistoryImage={onPreviewHistoryImage}
          onOpenAgent={onOpenAgent}
          itemOpen={readItem} onItemOpenChange={rememberItem}
          onInteractionStart={onInteractionStart}
          onInteractionEnd={onInteractionEnd} />
  );
  return (
    <section data-process-detail-root data-process-detail-key={detailAnchorKey} data-process-engine={engine}
      data-full-process={full || undefined} data-sticky-process={sticky || undefined}
      data-process-auto-collapsed={!open && autoCollapsed || undefined}
      className={`turn-process${grouped ? " dsh-process" : ""}${compact && engine === "codex" ? " codex-process" : ""}${open ? " open" : ""}`}>
      <div className={"turn-process-controls" + (classic ? " traditional-head" : "")}>
        {compactInterrupted && !showOuterDisclosure && processLabel}
        {showOuterDisclosure && <button type="button" className="turn-process-head"
          aria-expanded={open} aria-busy={open && detailLoading && (!compact || !displayRows.length)}
          onPointerDown={pointerDown} onPointerMove={pointerMove}
          onPointerUp={pointerUp} onPointerCancel={pointerCancel}
          onClick={(event) => {
            if (!tapGuard.current.consumeClick(event.detail)) {
              event.preventDefault();
              return;
            }
            captureFold(event.currentTarget);
            toggle();
          }}>
          {terminalOutcome && !compactInterrupted && <span className={`turn-process-state ${terminalOutcome}`}>
            <Icon name={terminalOutcome === "interrupted" ? "stop" : "info"} size={14} />
          </span>}
          {processLabel}
          {(!grouped || (visibleDetailError && !compact)) &&
            <span className={separateCount ? "proc-count-a11y" : "turn-process-count"}>{countLabel}</span>}
          {!classic && <Icon name="chev" size={15} />}
          {grouped && !canLoadEarlier && !canLoadNewer && stepCount > 0 && <span className="flow-count">
            {firstStep > 1 ? `第 ${firstStep === lastStep ? lastStep : `${firstStep}–${lastStep}`} 步` : `${stepCount} 步`}
            {callCount !== stepCount && ` · ${callCount} 次调用`}
          </span>}
        </button>}
        {questions.length > 0 && <button type="button" className="qa-badge"
          aria-label="查看本轮提问" onClick={() => setLocalTarget({ key: questions[0].key })}>
          <QuestionIcon /><span>{questions.length} 次提问</span>
        </button>}
        {separateCount && <span className="turn-process-count" aria-hidden="true">{countLabel}</span>}
        {inlinePlanBlock && <Suspense fallback={
          <span className="plan-progress-control" role="status"
            aria-label="正在加载计划进度">
            <span className="plan-progress-trigger" aria-hidden="true" />
          </span>
        }>
          <PlanProgressPopover block={inlinePlanBlock} showProgress={compact && engine === "codex"}
            openOverride={itemOpen?.(`plan:${inlinePlanBlock.item_id}`)}
            onOpenChange={(next) => onItemOpenChange?.(
              `plan:${inlinePlanBlock.item_id}`, next)}
            detailLoading={detailLoading}
            onNeedDetail={needsAuthoritativeDetail && !detailLoading
              ? requestDetail : undefined} />
        </Suspense>}
      </div>
      {keptReplies.length > 0 && <ProcessRows full={full} grouped={grouped} live={false}>
        {keptReplies.map(block => renderRow({ kind: "item", block }))}
      </ProcessRows>}
      {showOuterDisclosure && open && <ProcessRows full={full} grouped={grouped} live={groupedLive} onReadStep={onReadStep}
        onRestore={onProcessRestore}
        pages={pages && { ...pages, loading: detailLoading, error: !!visibleDetailError, read: readPage }}>
        {visibleDetailError && (
          <div className="process-detail-error" role="alert">
            <span>{visibleDetailError}</span>
            <button type="button" disabled={detailLoading || (!onRetryDetail && !onLoadDetail)}
              onClick={(event) => {
                event.stopPropagation();
                const cursor = failedPage ?? (!detailError && pages?.stalled);
                if (cursor) readPage(cursor);
                else requestDetail(onRetryDetail ?? onLoadDetail);
              }}>
              重试
            </button>
          </div>
        )}
        {compact && !displayRows.length && !inlinePlanBlock && !visibleDetailError
          && (detailLoading || hasDeferredOnly || pages?.automatic) && <SlowDetailHint />}
        {(!compact || (waitingForContent && !detailLoading && !hasDeferredOnly)) &&
          (detailLoading ? !quietDetailLoading || timelineItems.length === 0 : hasDeferredOnly || waitingForContent)
          && !visibleDetailError && (
          <div className="process-detail-loading" role="status">
            {detailLoading ? (
              <><span className="process-spin" aria-hidden="true" />正在加载过程…</>
            ) : hasDeferredOnly ? (
              <button type="button" onClick={() => requestDetail()}>加载过程</button>
            ) : "等待模型响应…"}
          </div>
        )}
        {!compact && canLoadEarlier && (
          <button type="button" className="process-page-control earlier"
            disabled={detailLoading} onClick={onLoadEarlier}>
            <Icon name="chev" size={14} />
            加载更早过程
          </button>
        )}
        <Suspense fallback={<SlowDetailHint />}>
          {flow.map((row, index) => {
            if (row.kind === "question") {
              const key = "question:" + row.entry.key;
              // Native async messages already contain the complete options.
              const loading = !asyncCalls?.has(row.entry.toolId)
                && needsAuthoritativeDetail && !visibleDetailError && !!onLoadDetail;
              return <QuestionRow entry={row.entry} key={key}
                openOverride={itemOpen?.(key)}
                onOpenChange={value => onItemOpenChange?.(key, value)}
                reveal={reveal?.key === row.entry.key && !loading ? reveal : undefined}
                onReveal={element => {
                  setLocalTarget(undefined);
                  const viewport = element.closest<HTMLElement>(".claude-process-viewport");
                  if (viewport && !full) {
                    viewport.scrollTop += element.getBoundingClientRect().top
                      - viewport.getBoundingClientRect().top - 18;
                  }
                  if (onQuestionReveal) onQuestionReveal(element);
                  else element.scrollIntoView({ block: "nearest" });
                }} />;
            }
            if (row.kind !== "step") return renderRow(row);
            const { tools, thought, heading } = row;
            const next = flow[index + 1];
            const task = next?.kind === "item" && next.block.kind === "process"
              && next.block.processKind === "task" ? next.block : undefined;
            const time = tools[0].activityTs ?? tools[0].startedTs;
            const busy = processActive && tools.some(tool => !tool.done);
            const multi = tools.length > 1 && engine !== "dsh";
            return <div key={"step:" + row.key} className="dsh-activity flow-step"
              data-step={row.number} data-running={busy || undefined}
              data-connected={next?.kind === "step" && !next.heading || undefined}>
              {heading && <div className="flow-heading"><Icon name={heading.icon} size={16} />
                <span>{heading.label}</span>
                {!!time && <time>{new Date(time).toTimeString().slice(0, 8)}</time>}
              </div>}
              <div className="dsh-activity-body flow-line" data-multi={multi || undefined}>
                <span className="flow-index">{String(row.number).padStart(2, "0")}</span>
                <div className="flow-tools">
                  {multi && <div className="flow-batch">{stepSummary(tools, engine).label}</div>}
                  <DshToolTree tools={tools} engine={engine} active={processActive} liveTodoId={liveTodo?.tool_use_id}
                    task={task} sessionMessages={sessionMessages} sessionLink={sessionLink} onOpenSession={onOpenSession} />
                </div>
                {thought && renderRow(thought)}
              </div>
            </div>;
          })}
        </Suspense>
        {!compact && canLoadNewer && (
          <button type="button" className="process-page-control newer"
            disabled={detailLoading} onClick={onLoadNewer}>
            返回较新过程
            <Icon name="chev" size={14} />
          </button>
        )}
      </ProcessRows>}
    </section>
  );
}
