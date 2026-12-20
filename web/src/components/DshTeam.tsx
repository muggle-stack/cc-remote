import { useState } from "react";
import type { CatalogModel, DshItem } from "../protocol";
import { DshConfirm } from "./DshConfirm";
import { groupDshModels } from "../dsh-models";

type Manage = (body: Record<string, unknown>) => Promise<boolean>;
type Task = {
  id: string; subject: string; description: string; ownerName?: string; status: string; ready: boolean;
  blockedBy: string[]; writeScopes: string[]; writeScopeWarnings: string[];
};

export function DshTeam({ item, busy, manage, notice }: {
  item: DshItem; busy: boolean; manage: Manage; notice: string;
}) {
  const [confirm, setConfirm] = useState(false);
  const tasks = (item.data?.tasks ?? []) as Task[], enabled = item.data?.enabled === true;
  const done = tasks.filter(t => t.status === "completed").length;
  const save = async (enabled: boolean) => {
    if (await manage({ action: "team_enabled", enabled, generation: item.data?.generation })) setConfirm(false);
  };
  return <section className="dsh-feature-row dsh-team">
    <strong>Agent Team</strong>
    <button type="button" role="switch" aria-label="Agent Team" aria-checked={enabled}
      disabled={busy || !item.controllable} onClick={() => enabled ? setConfirm(true) : void save(true)}>
      {enabled ? "已开启" : "开启协作"}
    </button>
    {!item.controllable && <p>请在运行中的主会话切换团队模式。</p>}
    {item.data?.failed === true && <p role="alert">任务板更新异常，以下为上次可用的记录。</p>}
    {(enabled || tasks.length > 0) && <p>共享任务{tasks.length ? " · " + done + " / " + tasks.length + " 已完成" : " · 暂无任务"}</p>}
    {tasks.map(t => <details key={t.id}>
      <summary><span>{t.subject}</span><small>{t.status === "completed" ? "完成" :
        t.status === "in_progress" ? "进行中" : t.ready ? "待处理" : "等待中"}</small></summary>
      <p>#{t.id} · {t.ownerName || "未分配"}</p>
      {t.description && <p>{t.description}</p>}
      {!!t.blockedBy?.length && <p>前置任务 · {t.blockedBy.join("、")}</p>}
      {!!t.writeScopes?.length && <p>写入范围 · {t.writeScopes.join("、")}</p>}
      {!!t.writeScopeWarnings?.length && <p role="alert">{t.writeScopeWarnings.join("、")}</p>}
    </details>)}
    {Number(item.data?.total) > tasks.length && <p>部分任务较长，其余请在 DSH 查看。</p>}
    {confirm && enabled && <DshConfirm title="关闭团队模式" busy={busy} onClose={() => setConfirm(false)}>
      <p>已有子代理会继续运行，共享任务保留。关闭后团队不能再更新任务。</p>
      {notice && <p role="status">{notice}</p>}
      <footer><button disabled={busy} onClick={() => setConfirm(false)}>取消</button>
        <button disabled={busy} onClick={() => void save(false)}>关闭团队模式</button></footer>
    </DshConfirm>}
  </section>;
}

export function DshChildModel({ item, models, busy, manage, notice }: {
  item: DshItem; models: CatalogModel[]; busy: boolean; manage: Manage; notice: string;
}) {
  const [choice, setChoice] = useState<{ model: string; effort: string } | null>(null);
  const current = models.find(m => m.id === item.data?.model);
  const selected = models.find(m => m.id === choice?.model);
  return <>
    <button type="button" disabled={busy || !models.length} onClick={() => setChoice({
      model: current?.id ?? "", effort: String(item.data?.effort ?? ""),
    })}>{current ? current.display_name : "选择模型"}</button>
    {choice && <DshConfirm title="子代理模型" busy={busy} onClose={() => setChoice(null)}>
      <p>{item.title} · 从下一次调用生效</p>
      <form onSubmit={async event => {
        event.preventDefault();
        if (busy) return;
        if (selected && await manage({ action: "child_model", child: item.sid, generation: item.data?.generation,
          model: selected.id, effort: choice.effort || undefined })) setChoice(null);
      }}>
        <label>模型<select required disabled={busy} value={choice.model}
          onChange={event => setChoice({ model: event.target.value, effort: "" })}>
          <option value="" disabled>选择模型</option>
          {groupDshModels(models).map(group => <optgroup key={group.id} label={group.label}>
            {group.items.map(m => <option key={m.id} value={m.id}>{m.display_name}</option>)}
          </optgroup>)}
        </select></label>
        {!!selected?.efforts.length && <label>推理强度<select disabled={busy} value={choice.effort}
          onChange={event => setChoice({ ...choice, effort: event.target.value })}>
          <option value="">模型默认</option>
          {selected.efforts.map(e => <option key={e} value={e}>{selected.effort_names?.[e] ?? e}</option>)}
        </select></label>}
        {notice && <p role="status">{notice}</p>}
        <footer><button type="button" disabled={busy} onClick={() => setChoice(null)}>取消</button>
          <button disabled={busy || !selected}>保存模型</button></footer>
      </form>
    </DshConfirm>}
  </>;
}
