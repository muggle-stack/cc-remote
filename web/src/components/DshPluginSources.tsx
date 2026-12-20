import { useState } from "react";
import type { DshItem } from "../protocol";
import { DshConfirm } from "./DshConfirm";

export function DshPluginSources({ sources, busy, notice, onSave }: {
  sources: DshItem[]; busy: boolean; notice: string; onSave: (body: Record<string, unknown>) => Promise<boolean>;
}) {
  const [open, setOpen] = useState(false), [url, setUrl] = useState("");
  const [git, setGit] = useState(false), [path, setPath] = useState(""), [ref, setRef] = useState("");
  const gitSupported = sources[0]?.data?.gitSupported === true;
  const revision = sources[0]?.data?.revision;
  const rows = sources.filter(row => row.state !== "empty");
  return <>
    <button className="dsh-feature-link" disabled={busy || !revision} onClick={() => setOpen(true)}>管理插件源{rows.length ? ` · ${rows.length}` : ""}</button>
    {open && <DshConfirm title="管理插件源" busy={busy} onClose={() => { if (!busy) setOpen(false); }}>
      <p className="dsh-management-meta">使用这台设备的 DSH 插件索引。移除来源会保留已安装插件。</p>
      {notice && <p role="status">{notice}</p>}
      {rows.map(row => <div className="dsh-source-row" key={row.id}><span>{row.title}<small>{String(row.data?.url || "地址由原生 DSH 管理")}</small></span>
        <button disabled={busy} onClick={() => void onSave({ action: "market_source_remove", source: row.id, revision })}>移除</button></div>)}
      <form onSubmit={async event => { event.preventDefault(); if (busy || !revision) return; if (await onSave({ action: "market_source_add", url: url.trim(), revision,
        ...(gitSupported && git ? { git, path: path.trim(), ref: ref.trim() } : {}) })) {
          setUrl(""); setPath(""); setRef("");
        } }}>
        {gitSupported && <label>来源类型<select value={git ? "git" : "json"} onChange={event => setGit(event.target.value === "git")}>
          <option value="json">HTTP(S) 索引</option><option value="git">Git 仓库</option>
        </select></label>}
        {gitSupported && git ? <>
          <label>仓库地址<input required placeholder="https://github.com/org/repo.git" value={url} onChange={event => setUrl(event.target.value)} maxLength={2048} /></label>
          <label>索引文件<input placeholder="index.json" value={path} onChange={event => setPath(event.target.value)} maxLength={1024} /></label>
          <label>分支或完整提交 SHA<input placeholder="默认分支" value={ref} onChange={event => setRef(event.target.value)} maxLength={256} /></label>
          <p className="dsh-management-meta">支持 HTTPS 和 SSH。使用设备上的 Git 凭据，请勿在地址中填写密码或令牌。</p>
        </> : <label>插件索引地址<input aria-label="插件索引地址" type="url" required placeholder="https://example.com/plugins.json" value={url} onChange={event => setUrl(event.target.value)} maxLength={2048} /></label>}
        <footer><button type="button" disabled={busy} onClick={() => setOpen(false)}>关闭</button><button disabled={busy || !revision || !url.trim()}>添加来源</button></footer>
      </form>
    </DshConfirm>}
  </>;
}
