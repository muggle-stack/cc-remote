import {
  useCallback, useContext, useEffect, useId, useLayoutEffect, useRef, useState, useSyncExternalStore,
  type RefObject,
} from "react";
import { createPortal } from "react-dom";
import { isTaskAlert, taskAlertKey, useTaskAlertReviews } from "../background-task-alerts";
import type { AsyncQuestionSource } from "../use-async-question-dismissals";
import { PanelVisible } from "../right-panel-presentation";
import { useAnchoredPopoverGeometry } from "../chat-dialog-geometry";
import type { ProcessBlock } from "../domain/conversation";
import { Icon } from "../icons";
import type { ProcessEvent } from "../protocol";
import { CenteredSheet } from "./CenteredSheet";
import { ProcessActivity } from "./ProcessTimeline";
import { AgentSettingsLabel } from "./AgentSettings";
import "./BackgroundTaskControl.css";

export type RequestTaskParameters = (itemId: string, receive: (event: ProcessEvent | null) => void) => () => void;

interface Props {
  /** The runtime's authoritative active list; parent reply completion is unrelated. */
  processes: ProcessBlock[];
  alertScope?: string;
  alertSource?: AsyncQuestionSource;
  onReviewed?: (key: string) => void;
  onStopAgent?: (runId: string, stopId: string) => boolean;
  onOpenFile?: (path: string, line?: number) => void;
  onOpenAgent?: (runId: string, title?: string) => void;
  onRequestParameters?: RequestTaskParameters;
}

const MOBILE_QUERY = "(max-width: 600px)";
function subscribeMobile(listener: () => void) {
  const media = window.matchMedia(MOBILE_QUERY);
  media.addEventListener("change", listener);
  return () => media.removeEventListener("change", listener);
}
const isMobile = () => window.matchMedia(MOBILE_QUERY).matches;

function isActive(process: ProcessBlock): boolean {
  return !process.task_notification && (process.status === "running" || process.status === "pending");
}

function taskStatus(process: ProcessBlock, now: number): string {
  if (process.task_notification === "pending") return "等待通知";
  if (isTaskAlert(process) && process.status === "succeeded") return process.summary || "已完成 · 通知异常";
  if (process.status === "cancelled") return "已取消";
  if (process.status === "failed" || process.status === "interrupted"
      || process.status === "declined") return "需要查看";
  const status = process.status === "pending" ? "等待中"
    : process.status === "unknown" ? "状态待确认" : "运行中";
  if (!process.startedTs) return status;
  const seconds = Math.max(0, Math.floor((now - process.startedTs) / 1000));
  const duration = seconds < 60 ? `${seconds}秒`
    : seconds < 3600 ? `${Math.floor(seconds / 60)}分${seconds % 60}秒`
    : `${Math.floor(seconds / 3600)}小时${Math.floor(seconds / 60) % 60}分`;
  return `${status} · ${duration}`;
}

function TaskActivity({ process, onOpenFile, onOpenAgent, onRequestParameters, alertScope, onReviewed }: Omit<Props, "processes"> & {
  process: ProcessBlock;
}) {
  const [parameters, setParameters] = useState<ProcessEvent | "loading" | "unavailable" | null>(null);
  const cancelRequest = useRef<(() => void) | null>(null);
  useEffect(() => () => cancelRequest.current?.(), []);

  const request = process.item_id.startsWith("async-task:") ? onRequestParameters : undefined;
  const alert = taskAlertKey(alertScope, process);
  const openedAlert = useRef<string | null>(null);
  // Opening a running task doesn't acknowledge a later failure, even if
  // the detail panel stayed open across the transition.
  useLayoutEffect(() => { openedAlert.current = null; }, [alert]);
  const openChanged = (open: boolean) => {
    if (!open && alert && openedAlert.current === alert) onReviewed?.(alert);
    openedAlert.current = open ? alert : null;
    cancelRequest.current?.();
    cancelRequest.current = null;
    setParameters(open && request ? "loading" : null);
    if (open && request) {
      cancelRequest.current = request(process.item_id, detail => setParameters(detail ?? "unavailable"));
    }
  };

  const base = alert && process.status === "succeeded" ? { ...process, summary: "任务结果已保留" } : process;
  let block = base;
  if (parameters === "loading" || parameters === "unavailable") {
    block = { ...base, detail: parameters === "loading" ? "正在读取任务参数…" : "任务参数暂不可用" };
  } else if (parameters) {
    const timeout = parameters.input?.timeout_seconds;
    const summary = typeof timeout === "number"
      ? [base.summary, `超时 ${timeout} 秒`].filter(Boolean).join(" · ")
      : base.summary;
    block = { ...base, command: parameters.command, cwd: parameters.cwd, summary,
      detail: parameters.truncated ? "命令预览已截断" : process.detail };
  }
  return <ProcessActivity block={block} onOpenFile={onOpenFile} onOpenAgent={onOpenAgent}
    onOpenChange={request || alert ? openChanged : undefined} />;
}

function StopAgent({ runId, stopId, onStop }: {
  runId: string; stopId: string; onStop: NonNullable<Props["onStopAgent"]>;
}) {
  const [stage, setStage] = useState<"idle" | "confirm" | "sent" | "offline" | "unconfirmed">("idle");
  useEffect(() => {
    if (stage !== "confirm" && stage !== "sent") return;
    const timer = window.setTimeout(() => setStage(stage === "sent" ? "unconfirmed" : "idle"),
      stage === "sent" ? 12000 : 5000);
    return () => window.clearTimeout(timer);
  }, [stage]);
  return <button type="button" className="background-agent-stop" disabled={stage === "sent"}
    onClick={() => {
      if (stage !== "confirm") setStage("confirm");
      else setStage(onStop(runId, stopId) ? "sent" : "offline");
    }}>
    {stage === "confirm" ? "确认停止" : stage === "sent" ? "停止中…"
      : stage === "offline" ? "未发送，重试" : stage === "unconfirmed" ? "未确认，重试" : "停止"}
  </button>;
}

function TaskList({ processes, preview = false, ...actions }: Props & {
  preview?: boolean;
}) {
  const [now, setNow] = useState(Date.now);
  const active = processes.some(isActive);
  useEffect(() => {
    if (!active) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  const visible = preview ? processes.slice(0, 3) : processes;
  return <ul className={`background-task-list${preview ? " preview" : ""}`}>
    {visible.map(process => <li key={process.item_id}
      className={isTaskAlert(process) && process.status === "succeeded" ? "delivery-warning" : undefined}>
      {(preview || !actions.onOpenAgent) && process.processKind === "agent" &&
        <AgentSettingsLabel runId={process.item_id} running={!process.done} />}
      {preview ? <strong>{process.title}</strong>
        : <TaskActivity process={process} {...actions} />}
      <div className="background-task-meta">
        <span>{taskStatus(process, now)}</span>
        {!preview && actions.onStopAgent && process.processKind === "agent" && process.stop_id
          && (process.status === "running" || process.status === "pending") &&
          <StopAgent key={process.stop_id} runId={process.item_id} stopId={process.stop_id}
            onStop={actions.onStopAgent} />}
      </div>
    </li>)}
    {preview && processes.length > visible.length
      && <li className="background-task-more">还有 {processes.length - visible.length} 项 · 点击查看</li>}
  </ul>;
}

function TaskPopover({ anchor, id, preview, onClose, ...props }: Props & {
  anchor: RefObject<HTMLButtonElement | null>;
  id: string;
  preview: boolean;
  onClose: (restoreFocus?: boolean) => void;
}) {
  const ref = useRef<HTMLElement>(null);
  const position = useAnchoredPopoverGeometry({
    open: true, anchorRef: anchor, maxWidth: 360,
    maxHeight: preview ? 240 : 440, align: "start",
  });
  const visible = !!position;
  useEffect(() => {
    if (preview || !visible) return;
    ref.current?.focus({ preventScroll: true });
  }, [preview, visible]);
  useEffect(() => {
    if (preview) return;
    const outside = (event: PointerEvent) => {
      if (!(event.target instanceof Node) || anchor.current?.contains(event.target)
          || ref.current?.contains(event.target)) return;
      onClose(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      onClose(true);
    };
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("keydown", escape);
    };
  }, [anchor, onClose, preview]);
  if (!position) return null;
  const { placement, ...style } = position;
  return createPortal(<section ref={ref} id={id} tabIndex={preview ? undefined : -1}
    className={`background-task-popover place-${placement}${preview ? " preview" : ""}`}
    data-placement={placement} style={style}
    role={preview ? "tooltip" : "dialog"} aria-label={preview ? undefined : "后台任务"}
    aria-modal={preview ? undefined : false}>
    <TaskList {...props} preview={preview} />
  </section>, document.body);
}

function ActiveBackgroundTasks(props: Props) {
  const visible = useContext(PanelVisible);
  const [open, setOpen] = useState(false);
  const [preview, setPreview] = useState(false);
  const mobile = useSyncExternalStore(subscribeMobile, isMobile, () => false);
  const anchor = useRef<HTMLButtonElement>(null);
  const id = useId();
  const active = props.processes.filter(isActive).length;
  const waiting = props.processes.filter(process => process.task_notification === "pending").length;
  const needsAttention = props.processes.length - active - waiting;
  const onlyDeliveryWarnings = needsAttention > 0 && props.processes.every(process =>
    isActive(process) || process.task_notification === "pending" || (isTaskAlert(process) && process.status === "succeeded"));
  const label = ["后台任务", active && `${active} 项进行中`,
    needsAttention && `${needsAttention} 项需要查看`, waiting && `${waiting} 项等待通知`].filter(Boolean).join("，");
  const showPreview = visible && preview && !open && !mobile;
  const close = useCallback((restoreFocus = false) => {
    setOpen(false);
    setPreview(false);
    if (restoreFocus) anchor.current?.focus({ preventScroll: true });
  }, []);
  useEffect(() => { if (!visible) close(); }, [visible, close]);
  const details: Props = {
    ...props,
    onOpenAgent: props.onOpenAgent ? (runId, title) => {
      close();
      props.onOpenAgent?.(runId, title);
    } : undefined,
    onOpenFile: props.onOpenFile ? (path, line) => {
      close();
      props.onOpenFile?.(path, line);
    } : undefined,
  };
  return <>
    <button ref={anchor} type="button" className="background-task-trigger"
      aria-label={label}
      aria-expanded={open} aria-haspopup="dialog" aria-controls={open ? id : undefined}
      aria-describedby={showPreview ? `${id}-preview` : undefined}
      onPointerEnter={event => { if (event.pointerType === "mouse") setPreview(true); }}
      onPointerLeave={() => setPreview(false)}
      onBlur={() => setPreview(false)}
      onClick={() => { setPreview(false); setOpen(value => !value); }}>
      <span className={`background-task-indicator${onlyDeliveryWarnings ? " warning" : needsAttention ? " attention" : ""}`} aria-hidden="true" />
      <span>{active ? "后台任务" : needsAttention ? "需查看" : "待通知"} · {active || needsAttention || waiting}</span>
      <Icon name="chev" size={13} />
    </button>
    {showPreview && <TaskPopover {...props} anchor={anchor} id={`${id}-preview`}
      preview onClose={close} />}
    {visible && open && (mobile
      ? <CenteredSheet open label="后台任务" header={false}
          className="background-task-sheet" maxWidth={400} maxHeight={480}
          returnFocusRef={anchor} onClose={() => close()}>
          <div id={id} className="background-task-sheet-content">
            <TaskList {...details} />
          </div>
        </CenteredSheet>
      : <TaskPopover {...details} anchor={anchor} id={id} preview={false} onClose={close} />)}
  </>;
}

export default function BackgroundTaskControl(props: Props) {
  // Unmount open state at the last native terminal/empty snapshot. A later task
  // starts collapsed; finishing the parent's reply alone never clears this list.
  const { hidden, review } = useTaskAlertReviews(
    props.alertScope, props.alertSource, props.processes, useContext(PanelVisible));
  const processes = props.processes.filter(process => {
    const key = taskAlertKey(props.alertScope, process);
    return !key || !hidden(key);
  });
  return processes.length ? <ActiveBackgroundTasks {...props} processes={processes}
    onReviewed={review} /> : null;
}
