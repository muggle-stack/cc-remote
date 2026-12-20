import { useEffect, useState } from "react";
import type { DshApiClient } from "../dsh-api";
import type { DshItem } from "../protocol";
import { DshConfirm } from "./DshConfirm";

type Props = { busy: boolean; onManage: (body: Record<string, unknown>) => Promise<boolean> };

export function DshExemption({ target, runtime, enable = false, busy, onManage }:
  Props & { target: string; runtime: string; enable?: boolean }) {
  const [open, setOpen] = useState(false);
  const action = enable ? "允许此版本" : "取消例外";
  return <div className="dsh-management-actions">
    <span>{target} · DSH {runtime}</span><button disabled={busy} onClick={() => setOpen(true)}>{action}</button>
    {open && <DshConfirm title={action} busy={busy} onClose={() => setOpen(false)}>
      <p>{target} · DSH {runtime}</p>
      <p>{enable ? "该插件声明与此版本不兼容。允许后可能导致崩溃或数据丢失，仅对这个版本组合生效。"
        : "DSH 将重新检查兼容性，该插件可能停止运行。"}</p>
      <footer><button disabled={busy} onClick={() => setOpen(false)}>返回</button>
        <button disabled={busy} onClick={async () => {
          await onManage({ action: "exemption", package: target, runtime, enabled: enable, acceptRisk: enable });
          setOpen(false);
        }}>{enable ? "接受风险并允许" : "确认取消例外"}</button></footer>
    </DshConfirm>}
  </div>;
}

export function DshExemptions({ api, sid, revision, ...props }: Props & { api: DshApiClient; sid: string; revision: number }) {
  const [open, setOpen] = useState(false);
  const [items, setItems] = useState<DshItem[]>([]);
  const [message, setMessage] = useState("");
  useEffect(() => {
    if (!open) return;
    const abort = new AbortController();
    setMessage("读取中…"); setItems([]);
    api.read(sid, "settings", { query: '{"panel":"exemptions"}', signal: abort.signal }).then(result => {
      if (abort.signal.aborted) return;
      setItems(result.items); setMessage(result.error ?? (result.items.length ? "" : "未设置例外"));
    }).catch(e => { if (!abort.signal.aborted) setMessage(e.message); });
    return () => abort.abort();
  }, [api, sid, open, revision]);
  return <details onToggle={e => setOpen(e.currentTarget.open)} className="dsh-exemptions">
    <summary>版本兼容性例外</summary>
    {message && <p>{message}</p>}
    {items.map(row => <DshExemption key={row.id} target={row.title} runtime={row.detail} {...props} />)}
  </details>;
}
