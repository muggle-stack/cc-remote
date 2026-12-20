import { useEffect, useState } from "react";
import type { DshTodo } from "../dsh-activity";
import type { ProcessStatus } from "../protocol";
import { Icon } from "../icons";

export function DshCommandDetails({ command, output, status, truncated }: {
  command: string;
  output?: string;
  status?: ProcessStatus;
  truncated?: boolean | null;
}) {
  const [copy, setCopy] = useState<"idle" | "copied" | "failed">("idle");
  useEffect(() => {
    if (copy === "idle") return;
    const timer = window.setTimeout(() => setCopy("idle"), 2200);
    return () => window.clearTimeout(timer);
  }, [copy]);
  const copyCommand = async () => {
    try {
      await navigator.clipboard.writeText(command);
      setCopy("copied");
    } catch {
      setCopy("failed");
    }
  };
  return <div className="dsh-command">
    <div className="dsh-command-line">
      <span className="dsh-command-dot" data-status={status} aria-hidden="true" />
      <pre>{command}</pre>
      <button type="button" onClick={copyCommand} aria-label="复制命令" aria-live="polite">
        {copy === "copied" ? "已复制" : copy === "failed" ? "复制失败" : "复制"}
      </button>
    </div>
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
