import { useState } from "react";
import type { SessionInfo } from "../protocol";
import type { useDshActivity } from "../use-dsh-activity";
import { DshConfirm } from "./DshConfirm";
import "./DshFeatures.css";

const status: Record<string, string> = {
  "awaiting-decision": "等待确认", queued: "排队中", resuming: "正在恢复", resumed: "已恢复", failed: "恢复失败",
};

export default function DshRecovery({ activity, sessions }: {
  activity: ReturnType<typeof useDshActivity>; sessions: SessionInfo[];
}) {
  const [open, setOpen] = useState(false);
  const { current, pending, error, decide } = activity;
  const rows = current?.recovery ?? [];
  if (!rows.length) return null;
  const count = rows.filter(r => r.state === "awaiting-decision").length;
  return <>
    <button className="dsh-recovery-link" onClick={() => setOpen(true)}>
      {count ? count + " 个中断会话待确认" : "重启恢复记录 · " + rows.length}
    </button>
    {open && <DshConfirm title="重启后恢复会话" busy={pending} onClose={() => setOpen(false)}>
      {current?.unsettled && <p>上次启动后服务很快中断，请确认哪些任务可以继续。</p>}
      {error && <p role="alert">{error}</p>}
      {rows.map(row => {
        const session = sessions.find(s => s.session_id === row.sid);
        const report = row.state === "report";
        return <article key={row.id} className="dsh-feature-row">
          <strong>{report ? new Date(Number(row.data?.startedAt)).toLocaleString()
            : session?.summary || session?.first_prompt?.slice(0, 60) || row.sid}</strong>
          <p>{report ? "上次恢复 · 共 " + row.data?.count + " 个，失败 " + row.data?.failed + " 个"
            : row.data?.unconfirmed ? "已继续，保存结果未确认" : status[row.state]}</p>
          {row.state === "awaiting-decision" && <>
            <button disabled={pending || session?.tag === "archived"} onClick={() => decide(row, "resume")}>继续执行</button>
            <button disabled={pending} onClick={() => decide(row, "dismiss")}>不再恢复</button>
          </>}
          {(report || row.state === "failed" || row.state === "resumed") &&
            <button disabled={pending} onClick={() => decide(row, report ? "acknowledge" : "dismiss")}>知道了</button>}
        </article>;
      })}
    </DshConfirm>}
  </>;
}
