import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { DshTodo } from "../dsh-activity";
import type { ActivityFile, dshStopReceipt } from "../activity-details";
import type { ProcessStatus } from "../protocol";
import { Icon } from "../icons";

const commandStatus: Record<ProcessStatus, string> = {
  pending: "等待运行", running: "运行中", succeeded: "已完成", failed: "失败",
  declined: "已拒绝", cancelled: "已取消", interrupted: "已打断", unknown: "",
};

// Cosmetic accents only. Keep every byte of the original command for copy,
// and avoid generating a large number of nodes for pasted scripts.
function commandTokens(source: string) {
  if (source.length > 16384) return source;
  const parts = source.match(/'[^']*'|"(?:[^"\\]|\\.)*"|[^\s'"|&;]+|[ \t]+|[\s\S]/g);
  if (!parts || parts.length > 1200) return source;
  let program = true;
  return parts.map((part, index) => {
    if (/^[\n|&;]$/.test(part)) { program = true; return part; }
    if (!part.trim()) return part;
    const kind = program ? "program" : /^--?\w/.test(part) ? "flag"
      : /^['"]/.test(part) ? "string" : null;
    program = false;
    return kind ? <span key={index} data-token={kind}>{part}</span> : part;
  });
}

function ClaudeCommandSource({ command, name, status, exitCode, copyButton }: {
  command: string; name: string; status?: ProcessStatus; exitCode?: number | null;
  copyButton: React.ReactNode;
}) {
  const [wrapped, setWrapped] = useState(true);
  const [long, setLong] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const source = useRef<HTMLElement>(null);
  const tokens = useMemo(() => commandTokens(command), [command]);
  useLayoutEffect(() => {
    const el = source.current;
    if (!el) return;
    const measure = () => setLong(el.offsetHeight > parseFloat(getComputedStyle(el).lineHeight) * 3 + 1);
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  return <>
    <div className="claude-command-bar">
      <span className="dsh-command-dot" data-status={status} aria-hidden="true" />
      <span className="claude-command-kind">{name}</span>
      <span className="claude-command-state" data-status={status}>
        {exitCode != null && exitCode !== 0 ? "退出码 " + exitCode : status && commandStatus[status]}
      </span>
      <button type="button" title="自动换行" aria-label="自动换行" aria-pressed={wrapped}
        onClick={() => setWrapped(!wrapped)}>
        <Icon name="wrap" size={16} />
      </button>
      {copyButton}
    </div>
    <div className="claude-command-scroll">
      <pre className="claude-command-code" data-folded={long && !expanded || undefined}
        data-nowrap={!wrapped || undefined}><code ref={source}>{tokens}</code></pre>
    </div>
    {long && <button type="button" className="claude-command-more" aria-expanded={expanded}
      onClick={() => setExpanded(!expanded)}>{expanded ? "收起命令" : "查看完整命令"}</button>}
  </>;
}

export function ActivityFileDetails({ file }: { file: ActivityFile }) {
  return <div className="activity-file">
    <div className="activity-file-head">
      <bdi title={file.path} tabIndex={0}>{file.path}</bdi>
      {file.range && <span>{file.range}</span>}
      {(file.numbers || file.code) && <ProcessCopyButton label="复制代码" text={file.code} icon />}
    </div>
    {(file.numbers || file.code) && <div className="activity-file-source" tabIndex={0} role="region" aria-label="文件内容">
      {file.numbers && <pre aria-hidden="true">{file.numbers}</pre>}
      <pre><code>{file.code}</code></pre>
    </div>}
    {file.capped && <div className="tool-diff-note">输出已截断</div>}
  </div>;
}

export function DshStopDetails({ receipt, reason }: {
  receipt: NonNullable<ReturnType<typeof dshStopReceipt>>; reason?: string;
}) {
  return <div className="activity-stop">
    <span><Icon name={receipt.detail ? "check" : "clock"} size={14} />{receipt.status}</span>
    <code>{receipt.id}</code>
    {receipt.detail && <small>{receipt.detail}</small>}
    {reason && <div>{reason}</div>}
  </div>;
}

export function ProcessCopyButton({ text, label, icon }: {
  text: string; label: string; icon?: boolean;
}) {
  const [copy, setCopy] = useState<"idle" | "copied" | "failed">("idle");
  useEffect(() => {
    if (copy === "idle") return;
    const timer = window.setTimeout(() => setCopy("idle"), 2200);
    return () => window.clearTimeout(timer);
  }, [copy]);
  const copyText = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopy("copied");
    } catch {
      setCopy("failed");
    }
  };
  return <button type="button" onClick={copyText} aria-label={label} aria-live="polite">
    {icon && <Icon name={copy === "copied" ? "check" : "copy"} size={14} />}
    {copy === "copied" ? "已复制" : copy === "failed" ? "复制失败" : "复制"}
  </button>;
}

export function DshCommandDetails({ command, output, status, truncated, claudeLabel, exitCode }: {
  command: string;
  output?: string;
  status?: ProcessStatus;
  truncated?: boolean | null;
  claudeLabel?: string;
  exitCode?: number | null;
}) {
  const copyButton = <ProcessCopyButton text={command} label="复制命令" icon={!!claudeLabel} />;
  return <div className="dsh-command">
    {claudeLabel ? <ClaudeCommandSource command={command} name={claudeLabel}
      status={status} exitCode={exitCode} copyButton={copyButton} /> : <div className="dsh-command-line">
      <span className="dsh-command-dot" data-status={status} aria-hidden="true" />
      <pre>{command}</pre>
      {copyButton}
    </div>}
    {output && <pre className="dsh-command-output">{output}{truncated && "\n…（输出已截断）"}</pre>}
  </div>;
}

const todoLabel = { pending: "待处理", in_progress: "进行中", completed: "已完成" };

export function DshTodoDetails({ todos, live }: { todos: DshTodo[]; live: boolean }) {
  if (!todos.length) return <div className="tool-progress">待办清单为空</div>;
  return <ul className="dsh-todos" role="list" aria-label="本次更新的待办清单" data-live={live || undefined}>
    {todos.map(({ text, status }, i) => <li key={i} data-status={status}>
      <span className="dsh-todo-icon" role="img" aria-label={todoLabel[status]}>
        {status === "completed" && <Icon name="check" size={16} sw={2} />}
      </span>
      <span>{text}</span>
    </li>)}
  </ul>;
}
