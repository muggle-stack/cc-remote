// Directory picker for selecting an arbitrary cwd. Lists the
// wrapper host's filesystem via the `list_dir` protocol (browsers can't read
// it directly): breadcrumb + one-level-down navigation + a manual path input.
import { useEffect, useState } from "react";
import type { DirEntry } from "../protocol";
import { Icon } from "../icons";
import { useImeSubmit } from "../use-ime-submit";

interface Props {
  open: boolean;
  path: string | null;
  parent: string | null;
  dirs: DirEntry[];
  responseRequestId?: string | null;
  browseError?: string;
  offline?: boolean;
  nextAfter?: string | null;
  skipped?: number;
  onBrowse: (path: string | null, after?: string) => string | null;
  onConfirm: (cwd: string) => void;
  onClose: () => void;
  initialPath?: string | null;
  title?: string;
  confirmLabel?: string;
  busy?: boolean;
  error?: string | null;
}

interface BrowseRequest {
  path: string | null;
  requestId: string | null;
  cursors: string[];
}

export function DirPicker({
  open,
  path,
  parent,
  dirs,
  nextAfter,
  skipped = 0,
  responseRequestId = null,
  browseError,
  offline = false,
  onBrowse,
  onConfirm,
  onClose,
  initialPath = null,
  title = "选择本地工作区",
  confirmLabel = "在此创建",
  busy = false,
  error = null,
}: Props) {
  const [manual, setManual] = useState("");
  const [request, setRequest] = useState<BrowseRequest | null>(null);
  const [timedOut, setTimedOut] = useState(false);
  const received = !!request?.requestId && responseRequestId === request.requestId;
  // Offline notifications may lack a request ID. Keep the pending ID so
  // the original listing can still arrive on reconnect.
  const failure = received ? browseError
    : offline ? (request?.requestId ? "设备离线，等待重新连接…" : "设备离线，连接后请重试。")
    : request && !request.requestId ? "目录请求未发送，请重试。"
    : timedOut ? "读取目录超时，请重试。" : null;
  const ready = received && !failure;
  const pages = request?.cursors ?? [];
  const browse = (p: string | null, cursors: string[] = []) => {
    const requestId = onBrowse(p, cursors.at(-1));
    setManual("");
    setTimedOut(false);
    setRequest({ path: p, requestId, cursors });
  };
  const imeSubmit = useImeSubmit<HTMLInputElement>((value) => {
    const cwd = value.trim() || (ready ? path : null);
    if (cwd) onConfirm(cwd);
  });
  // Each open starts from its caller-owned path so stale state from a previous
  // pick doesn't leak in. `open` is the only dependency on purpose.
  useEffect(() => {
    if (open) browse(initialPath);
    else setRequest(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  useEffect(() => {
    if (!open || !request?.requestId || received || offline) return;
    const timer = window.setTimeout(() => setTimedOut(true), 15_000);
    return () => window.clearTimeout(timer);
  }, [open, request, received, offline]);

  if (!open) return null;

  const visiblePath = ready ? path : request ? request.path : initialPath;
  const failedPath = failure ? visiblePath?.replace(/\/+$/, "") : null;
  const visibleParent = ready ? parent
    : failedPath?.startsWith("/")
      ? failedPath.slice(0, failedPath.lastIndexOf("/")) || "/" : null;
  const visibleDirs = ready ? dirs : [];
  return (
    <div className="dp-overlay" onClick={() => { if (!busy) onClose(); }}>
      <div className="dp" onClick={(e) => e.stopPropagation()} role="dialog" aria-label={title}>
        <div className="dp-head">
          <span className="dp-title">{title}</span>
          <button className="iconbtn" onClick={onClose} disabled={busy}
            aria-label="关闭"><Icon name="close" /></button>
        </div>
        <div className="dp-crumbs" title={visiblePath || ""}>
          {visiblePath || "…"}
        </div>
        {ready && path && (nextAfter || pages.length > 0) && (
          <div className="dp-pages">
            <button disabled={busy || !pages.length} onClick={() => browse(path, pages.slice(0, -1))}>上一页</button>
            <span>第 {pages.length + 1} 页</span>
            <button disabled={busy || !nextAfter} onClick={() => nextAfter && browse(path, [...pages, nextAfter])}>下一页</button>
          </div>
        )}
        <div className="dp-list" key={responseRequestId}>
          {ready && skipped > 0 && <div className="dp-crumbs">已跳过 {skipped} 个无法读取的项目</div>}
          {visibleParent && (
            <button className="dp-row up" onClick={() => browse(visibleParent)} disabled={busy || offline}>
              <Icon name="back" size={14} /><span>返回上级</span>
            </button>
          )}
          {failure ? <div className="dp-pages">
            <span role="alert">{failure}</span>
            <button disabled={busy || offline} onClick={() => browse(visiblePath, pages)}>重试</button>
          </div> : !ready
            ? <div className="dp-empty">正在读取目录…</div>
            : visibleDirs.length === 0
              && <div className="dp-empty">无可见子目录</div>}
          {visibleDirs.map((d) => (
            <button key={d.path} className="dp-row" onClick={() => browse(d.path)}
              title={d.path} disabled={busy}>
              <Icon name="folder" size={16} /><span className="dp-name">{d.name}</span>
              <Icon name="chev" size={13} />
            </button>
          ))}
        </div>
        <div className="dp-foot">
          {error && <div className="dp-error" role="alert">{error}</div>}
          <input ref={imeSubmit.inputRef} className="dp-input" placeholder="或粘贴绝对路径…"
            value={manual} onChange={(e) => setManual(e.target.value)}
            disabled={busy}
            onCompositionStart={imeSubmit.startComposition}
            onCompositionEnd={(e) => {
              imeSubmit.endComposition();
              setManual(e.currentTarget.value);
            }}
            onKeyDown={(e) => {
              if (!imeSubmit.shouldSubmitKey({
                key: e.key,
                shiftKey: e.shiftKey,
                isComposing: e.nativeEvent.isComposing,
                keyCode: e.nativeEvent.keyCode,
              })) return;
              e.preventDefault();
              imeSubmit.requestSubmit();
            }} />
          <button className="dp-confirm"
            onPointerDown={imeSubmit.commitCompositionBeforePointerSubmit}
            onClick={imeSubmit.requestSubmit}
            disabled={
              busy || !(manual.trim() || (ready && path))
            }>
            {busy
              ? <><span className="dp-spinner" />迁移中…</>
              : <><Icon name="plus" size={15} />{confirmLabel}</>}
          </button>
        </div>
      </div>
    </div>
  );
}
