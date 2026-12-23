import type { State } from "../protocol";

const labels: Record<State | "reconnecting" | "resume-failed" | "read-only", string> = {
  idle: "空闲", running: "运行", interrupting: "中断", draining: "收尾", reconnecting: "同步中",
  "resume-failed": "恢复失败", "read-only": "只读",
};

export function SessionStatus({ state, awaitingConfirmation = false, waitingForSubagents = false, backgroundCount = 0 }: {
  state: keyof typeof labels;
  awaitingConfirmation?: boolean;
  backgroundCount?: number;
  waitingForSubagents?: boolean;
}) {
  const waiting = waitingForSubagents && state === "running";
  const background = state === "idle" && backgroundCount > 0 && !awaitingConfirmation;
  const label = awaitingConfirmation && state !== "reconnecting" && state !== "resume-failed" && state !== "read-only" ? "待确认"
    : background ? "后台" : waiting ? "等待" : labels[state];
  const detail = background ? `后台运行，${backgroundCount} 项` : label === "等待" ? "等待子代理" : label;
  return <span className={`hstat ${background ? "running background" : state}`} role="status"
    data-compact={background || label === labels.idle || label === labels.running ? "dot" : undefined}
    aria-label={`会话状态：${detail}`} title={detail}>
    <span className="sd" aria-hidden="true" /><span className="hstat-label">{label}</span>
  </span>;
}
