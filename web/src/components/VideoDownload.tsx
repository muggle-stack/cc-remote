import { type ReactNode, useEffect, useRef, useState } from "react";
import { Icon } from "../icons";
import "./VideoDownload.css";

type Download =
  | { phase: "idle" | "error" }
  | { phase: "loading"; loaded: number; total?: number; speed: number }
  | { phase: "ready"; file: File };

const mib = (bytes: number) => (bytes / 1048576).toFixed(1) + " MiB";

// The share sheet needs a fresh gesture after the transfer. Keep the blob
// attached to this player so dismissing the sheet never repeats the request.
function SaveVideo({ file }: { file: File }) {
  const [fallback, setFallback] = useState(false);
  const [saving, setSaving] = useState(false);
  const [url, setUrl] = useState<string>();
  useEffect(() => {
    const href = URL.createObjectURL(file);
    setUrl(href);
    return () => URL.revokeObjectURL(href);
  }, [file]);

  const share = async () => {
    if (saving) return;
    setSaving(true);
    try {
      await navigator.share({ files: [file] });
    } catch (error) {
      if (error && typeof error === "object" && "name" in error && error.name === "AbortError") return;
      setFallback(true);
    } finally {
      setSaving(false);
    }
  };
  const canShare = !fallback && typeof navigator.share === "function"
    && navigator.canShare?.({ files: [file] });
  return <div className="video-download-row">
    <span role="status"><Icon name="check" size={19} />
      <span>视频已就绪<small>{fallback ? "无法分享，请直接保存" : mib(file.size)}</small></span>
    </span>
    {canShare
      ? <button type="button" className="video-save" disabled={saving} onClick={share}>
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor"
            strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M12 14V2m-4 4 4-4 4 4M8 9H4v12h16V9h-4" />
          </svg>保存或分享
        </button>
      : <a className="video-save" href={url} download={file.name}>保存视频</a>}
  </div>;
}

// Mounted under a player keyed by machine and media ID. Only iOS uses this
// path. Desktop and other devices keep their native, streaming download link.
export function VideoDownload({ src, title, size, info }: {
  src: string; title: string; size?: number; info: ReactNode;
}) {
  const [state, setState] = useState<Download>({ phase: "idle" });
  const active = useRef<XMLHttpRequest | null>(null);
  const [canCancel, setCanCancel] = useState(false);
  const loading = state.phase === "loading";
  useEffect(() => {
    if (!loading) return;
    // A rapid second tap hits the same spot as the old download link.
    const timer = window.setTimeout(() => setCanCancel(true), 350);
    return () => window.clearTimeout(timer);
  }, [loading]);
  const href = src + "?download=1";
  useEffect(() => () => {
    const request = active.current;
    active.current = null;
    request?.abort();
  }, []);

  function start() {
    if (active.current) return;
    setCanCancel(false);
    const request = new XMLHttpRequest();
    active.current = request;
    const started = performance.now();
    let timer: number;
    const watch = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => {
        if (active.current === request) {
          finish({ phase: "error" });
          request.abort();
        }
      }, 60_000);
    };
    const finish = (next: Download) => {
      window.clearTimeout(timer);
      if (active.current !== request) return;
      active.current = null;
      setState(next);
    };
    const expected = size && size > 0 ? size : undefined;
    setState({ phase: "loading", loaded: 0, total: expected, speed: 0 });
    request.open("GET", href);
    request.responseType = "blob";
    request.onabort = () => finish({ phase: "idle" });
    request.onerror = () => finish({ phase: "error" });
    request.onprogress = event => {
      if (active.current !== request || request.status !== 200) return;
      watch();
      const seconds = (performance.now() - started) / 1000;
      setState({
        phase: "loading", loaded: event.loaded,
        total: event.lengthComputable && event.total > 0 ? event.total : expected,
        speed: seconds >= 0.25 ? event.loaded / seconds : 0,
      });
    };
    request.onload = () => {
      if (active.current !== request) return;
      const blob: Blob | null = request.response;
      const length = Number(request.getResponseHeader("Content-Length"));
      if (request.status !== 200 || !blob?.size
          || (expected && expected !== blob.size) || (length && length !== blob.size)
          || !["video/mp4", "video/webm", "video/quicktime", "application/octet-stream"].includes(blob.type)) {
        finish({ phase: "error" });
        return;
      }
      const fallback = /\.webm$/i.test(title) ? "video/webm"
        : /\.mov$/i.test(title) ? "video/quicktime" : "video/mp4";
      const type = blob.type === "application/octet-stream" ? fallback : blob.type;
      finish({ phase: "ready", file: new File([blob], title, { type }) });
    };
    watch();
    request.send();
  }

  const percent = state.phase === "loading" && state.total && state.loaded
    ? Math.min(99, Math.floor(state.loaded / state.total * 100)) : undefined;
  return <div className="artifact-video-footer video-download">
    {state.phase === "idle" && <>
      {info}
      <a href={href} download={title} onClick={e => {
        e.preventDefault();
        start();
      }}>下载视频</a>
    </>}
    {state.phase === "loading" && <div className="video-transfer">
      <div className="video-download-row">
        <span><Icon name="download" size={17} />
          <span role="status">{state.loaded ? "正在下载" : "正在连接…"}</span>
          {percent != null && <b>{percent}%</b>}
        </span>
        <button type="button" disabled={!canCancel} onClick={() => active.current?.abort()}>取消</button>
      </div>
      <progress aria-label="下载进度" max={100} value={percent} />
      {state.loaded > 0 && <div className="video-transfer-meta">
        <span>{mib(state.loaded)}{state.total ? " / " + mib(state.total) : ""}</span>
        {state.speed > 0 && <span>{mib(state.speed)}/s</span>}
      </div>}
    </div>}
    {state.phase === "ready" && <SaveVideo file={state.file} />}
    {state.phase === "error" && <div className="video-download-row">
      <span role="alert"><Icon name="warning" size={18} />
        <span>下载中断<small>请检查网络或设备连接</small></span>
      </span>
      <button type="button" onClick={start}><Icon name="refresh" size={15} />重试</button>
    </div>}
  </div>;
}
