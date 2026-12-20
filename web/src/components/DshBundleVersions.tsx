import { useEffect, useState } from "react";
import type { DshApiClient } from "../dsh-api";
import type { DshItem } from "../protocol";
import { DshExemption } from "./DshExemptions";
import { ChoicePicker } from "./ChoicePicker";

export function DshBundleVersions({ sid, item, api, busy, sources, onUpdate, onManage }: {
  onManage: (body: Record<string, unknown>) => Promise<boolean>;
  sid: string; item: DshItem; api: DshApiClient; busy: boolean; sources: DshItem[];
  onUpdate: (version: string, pin?: { git: true; source: string; revision: string }) => Promise<boolean>;
}) {
  const [open, setOpen] = useState(false), [loading, setLoading] = useState(false);
  const [versions, setVersions] = useState<DshItem[]>([]), [version, setVersion] = useState("");
  const [error, setError] = useState("");
  const git = item.data?.update === "git";
  const [selected, setSelected] = useState("");
  const available = sources.find(row => row.id === selected) ?? sources[0];
  const source = git ? String(item.data?.source || available?.id || "") : "";
  useEffect(() => {
    if (!open) return;
    setVersion(""); setVersions([]);
    if (git && !source) { setError("请先在插件市场配置可用的插件源。"); setLoading(false); return; }
    const abort = new AbortController(); setLoading(true); setError("");
    api.read(sid, "bundles", { query: JSON.stringify({ versions: true, name: item.id, ...(git ? { git, source } : {}) }), signal: abort.signal }).then(result => {
      if (abort.signal.aborted) return;
      setVersions(result.items); setVersion((result.items.find(row => row.state === "compatible" && !row.data?.deprecated && !row.data?.prerelease)
        ?? result.items.find(row => row.state === "compatible" && !row.data?.deprecated))?.id ?? "");
      setError(result.error ?? "");
    }).catch(error => { if (!abort.signal.aborted) setError(error.message); })
      .finally(() => { if (!abort.signal.aborted) setLoading(false); });
    return () => abort.abort();
  }, [api, sid, item.id, open, git, source]);
  const revision = versions.find(row => row.id === version)?.data?.revision;
  return <div className="dsh-bundle-versions">
    {!open ? <button disabled={busy} onClick={() => setOpen(true)}>检查更新</button> : <>
      {git && <p className="dsh-management-meta">仅显示同一 Git 仓库目录中固定到提交的兼容更新。</p>}
      {git && !item.data?.source && sources.length > 1 && <ChoicePicker label="Git 更新来源" value={source}
        options={sources.map(row => ({ value: row.id, label: row.title }))} disabled={busy}
        onChange={value => { setSelected(value); setVersion(""); }}>{sources.find(row => row.id === source)?.title}</ChoicePicker>}
      {loading && <p role="status">正在读取版本…</p>}
      {error && <p role="alert">{error}</p>}
      {!loading && !error && <>
        {!versions.length ? <p>{git ? "当前插件源没有可用的 Git 更新。" : "当前已是插件源中的最新版本。"}</p> : <>
          <ChoicePicker label="选择插件版本" disabled={busy || loading} value={version} options={versions.filter(row => row.state === "compatible").map(row => ({
            value: row.id, label: row.title, description: [row.data?.prerelease ? "预发布" : "稳定版", row.data?.deprecated ? "已弃用" : "", ...(row.data?.tags as string[] ?? [])].filter(Boolean).join(" · "),
          }))} onChange={setVersion}>{version || "没有兼容版本"}</ChoicePicker>
          {versions.some(row => row.state === "incompatible") && <p className="dsh-management-meta">不兼容的版本不可选择。</p>}
          {versions.filter(row => typeof row.data?.exemption === "string").map(row =>
            <DshExemption key={row.id} target={item.id + "@" + row.id} runtime={String(row.data?.exemption)}
              enable busy={busy} onManage={onManage} />)}
          <p className="dsh-management-meta">{String(item.data?.installedVersion ?? item.data?.version ?? "当前版本")} → {version || "待选择"}</p>
        </>}
      </>}
      <div className="dsh-management-actions">
        <button disabled={busy} onClick={() => setOpen(false)}>取消</button>
        <button className="dsh-primary" disabled={busy || loading || !!error || !version || (git && typeof revision !== "string")} onClick={async () => {
          if (await onUpdate(version, git ? { git: true, source, revision: String(revision) } : undefined)) setOpen(false);
        }}>{busy ? "正在更新…" : "更新到所选版本"}</button>
      </div>
    </>}
  </div>;
}
