import { useEffect, useState } from "react";
import type { DshItem } from "../protocol";
import type { DshApiClient } from "../dsh-api";
import { retryWatch, useDshWatch } from "../use-dsh-watch";
import { DshConfirm } from "./DshConfirm";
import { Icon } from "../icons";

function Files({ api, sid, onOpenFile }: { api: DshApiClient; sid: string; onOpenFile: (path: string) => void }) {
  const [text, setText] = useState("");
  const [search, setSearch] = useState<{ text: string }>();
  const [rows, setRows] = useState<DshItem[]>([]);
  const [path, setPath] = useState("");
  const [status, setStatus] = useState("");
  const [message, setMessage] = useState("");
  useDshWatch(api, sid, path ? { watch: "files", path } : null, ([event]) => {
    setStatus(event?.state === "ready" ? "正在监听" : event?.state === "missing" ? "文件已移除" :
      "文件已更新 · " + new Date().toLocaleTimeString());
  }, error => {
    if (retryWatch(error)) setStatus("正在重新连接…");
    else { setPath(""); setMessage(error || "监听已结束，请重新选择"); }
  });
  useEffect(() => {
    if (!search) return;
    const abort = new AbortController();
    setRows([]); setMessage("搜索中…"); setPath("");
    api.read(sid, "settings", { query: JSON.stringify({ panel: "files", text: search.text }), signal: abort.signal })
      .then(result => {
        if (abort.signal.aborted) return;
        setRows(result.items); setMessage(result.error ?? (result.items.length ? "" : "没有匹配文件"));
      }).catch(e => { if (!abort.signal.aborted) setMessage(e.message); });
    return () => abort.abort();
  }, [api, sid, search]);
  return <>
    <form className="dsh-catalog-search" onSubmit={event => { event.preventDefault(); if (text.trim()) setSearch({ text }); }}>
      <Icon name="search" size={18} /><input value={text} maxLength={200} placeholder="搜索当前会话目录" aria-label="搜索工作区文件" onChange={e => setText(e.target.value)} />
      <button disabled={!text.trim()}>搜索</button>
    </form>
    {message && <p role="status" className="dsh-management-caption">{message}</p>}
    {rows.map(row => row.path ? <article key={row.id} className="dsh-management-card">
      <strong>{row.title}</strong><p>{row.path}</p>
      <div className="dsh-management-actions">
        <button onClick={() => onOpenFile(row.path!)}>预览</button>
        <button aria-pressed={path === row.path} disabled={row.path.length > 680} onClick={() => {
          setMessage(""); setStatus("正在连接…"); setPath(path === row.path ? "" : row.path!);
        }}>{path === row.path ? "停止监听" : "监听变化"}</button>
        {path === row.path && <small role="status">{status}</small>}
      </div>
    </article> : <p key={row.id}>{row.title}</p>)}
  </>;
}

export default function DshWorkspace({ api, sid, onOpenFile }: { api: DshApiClient; sid: string; onOpenFile: (path: string) => void }) {
  const [files, setFiles] = useState(false);
  const [rows, setRows] = useState<DshItem[]>([]);
  const [revision, setRevision] = useState(0);
  const [archive, setArchive] = useState<DshItem>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    setBusy(true); setError("");
    api.read(sid, "settings", { query: '{"panel":"workspaces"}', signal: abort.signal }).then(result => {
      if (!abort.signal.aborted) { setRows(result.items); setError(result.error ?? ""); }
    }).catch(e => { if (!abort.signal.aborted) setError(e.message); })
      .finally(() => { if (!abort.signal.aborted) setBusy(false); });
    return () => abort.abort();
  }, [api, sid, revision]);
  const change = async (action: string, row?: DshItem, step?: number) => {
    setBusy(true); setNotice("");
    try {
      const result = await api.control(sid, "manage", JSON.stringify({ action, id: row?.id, step,
        generation: row?.data?.generation, order: row?.data?.order, revision: row?.data?.revision,
        confirm: action === "workspace_archive" }));
      setNotice(result.text);
    } catch (e) { setNotice((e as Error).message); }
    finally { setArchive(undefined); setRevision(n => n + 1); }
  };
  return <div className="dsh-management"><div className="dsh-management-content">
    <div className="dsh-catalog-tabs"><button aria-pressed={!files} onClick={() => setFiles(false)}>工作区</button>
      <button aria-pressed={files} onClick={() => setFiles(true)}>搜索文件</button>
      <button className="iconbtn" aria-label="刷新工作区" disabled={busy} onClick={() => setRevision(n => n + 1)}><Icon name="refresh" /></button>
    </div>
    {notice && <p role="status" className="dsh-management-notice">{notice}</p>}
    {files ? <Files api={api} sid={sid} onOpenFile={onOpenFile} /> : error ? <p role="alert">{error}</p> : <>
      <p className="dsh-management-caption">调整 DSH 原生工作区的顺序。添加目录后，在该目录新建的会话会归入工作区，已有会话保持原位。</p>
      {rows.map((row, i) => <article key={row.id} className="dsh-management-card">
        <div className="dsh-management-title"><strong>{row.title}</strong><small>{row.data?.current ? "当前 · " : ""}{Number(row.data?.count)} 个会话</small></div>
        <p>{row.detail}</p>
        {row.data?.unavailable === true && <small className="dsh-feature-error">主目录不可用，请检查设备上的目录后刷新。</small>}
        <div className="dsh-management-actions">
          <button disabled={busy || i === 0} onClick={() => void change("workspace_move", row, -1)}>上移</button>
          <button disabled={busy || i === rows.length - 1} onClick={() => void change("workspace_move", row, 1)}>下移</button>
          <button disabled={busy || !row.data?.eligible} onClick={() => setArchive(row)}>归档空闲会话</button>
        </div>
      </article>)}
      <button className="dsh-install-link" disabled={busy} onClick={() => void change("workspace_add")}>＋ 添加当前会话目录</button>
    </>}
    {archive && <DshConfirm title="归档空闲会话" busy={busy} onClose={() => setArchive(undefined)}>
      <p>将归档「{archive.title}」中的 {Number(archive.data?.eligible)} 个空闲会话。{archive.data?.includes_current === true ? "其中包括当前会话。" : archive.data?.includes_current === false ? "不包括当前会话。" : ""}运行中、有待答问题或已排队的会话会跳过。</p>
      <footer><button disabled={busy} onClick={() => setArchive(undefined)}>取消</button>
        <button disabled={busy} onClick={() => void change("workspace_archive", archive)}>确认归档</button></footer>
    </DshConfirm>}
  </div></div>;
}
