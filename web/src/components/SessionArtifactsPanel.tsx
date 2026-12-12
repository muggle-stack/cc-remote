import { Fragment, lazy, Suspense, useCallback, useContext, useEffect, useRef, useState, type ComponentProps } from "react";
import { PanelVisible } from "../right-panel-presentation";
import { Icon } from "../icons";
import { isAbsolutePreviewPath, isDevicePreviewArtifact } from "../preview-path";
import { uuid } from "../util";
import type { Engine, FilePreview, Space, SessionArtifactInfo, SessionArtifacts } from "../protocol";
import type { RelayWs } from "../ws";
import type { ArtifactPanel as ArtifactPanelType } from "./ArtifactPanel";
import { ArtifactDevicePicker, type PreviewDeviceSelection } from "./ArtifactHeader";
import { PanelExpandButton, PanelFrame } from "./RightPanelPresentation";
import { PanelResizer } from "./PanelResizer";
import { useArtifactThumbnails } from "./artifact-thumbnails";
import { PanelCloseButton, RefreshButton } from "./PanelActions";
import "./SessionArtifactsPanel.css";

const ArtifactPanel = lazy(() => import("./ArtifactPanel").then(m => ({ default: m.ArtifactPanel })));

function dateGroup(timestamp: number) {
  const date = new Date(timestamp * 1000);
  const today = new Date();
  const yesterday = new Date(today);
  yesterday.setDate(today.getDate() - 1);
  if (date.toDateString() === today.toDateString()) return "今天";
  if (date.toDateString() === yesterday.toDateString()) return "昨天";
  return date.toLocaleDateString("zh-CN", {
    ...(date.getFullYear() !== today.getFullYear() ? { year: "numeric" as const } : {}),
    month: "long", day: "numeric",
  });
}

type PreviewProps = Omit<ComponentProps<typeof ArtifactPanelType>, "active" | "hasBtw" | "onTab" | "artifact" | "displayName"> & {
  artifact: ComponentProps<typeof ArtifactPanelType>["artifact"] | null;
};

export default function SessionArtifactsPanel({ sid, engine, space, ws, revision, onListen,
  selected, onSelect, onBack, onClose, previewDevice, preview }: {
  sid: string; engine: Engine; space: Space; ws: RelayWs | null; revision: string;
  onListen: (listener: (message: SessionArtifacts | FilePreview) => boolean) => () => void;
  selected: SessionArtifactInfo | null;
  onSelect: (entry: SessionArtifactInfo) => void; onBack: () => void; onClose: () => void;
  previewDevice?: PreviewDeviceSelection;
  preview: PreviewProps;
}) {
  const visible = useContext(PanelVisible);
  const visibleRef = useRef(visible);
  visibleRef.current = visible;
  const [entries, setEntries] = useState<SessionArtifactInfo[]>([]);
  const [filter, setFilter] = useState<SessionArtifactInfo["kind"] | "all">("all");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [cursor, setCursor] = useState<number | null>(null);
  const [more, setMore] = useState(false);
  const [history, setHistory] = useState<{ before: string | null; more: boolean }>({ before: null, more: true });
  const pending = useRef<{ id: string; scan: boolean; append: boolean } | null>(null);
  const refreshPending = useRef(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const firstScan = useRef(false);
  const catalogLoaded = useRef(false);
  const requestedRevision = useRef<string | null>(null);
  const paged = useRef(false);
  const lastRequest = useRef<[number | null, boolean, string | null]>([null, false, null]);
  const scrollRef = useRef<HTMLDivElement>(null);
  const hasPreview = !!selected && !!preview.artifact;
  const visibleEntries = filter === "all" ? entries : entries.filter(entry => entry.kind === filter);
  const remotePreview = previewDevice && previewDevice.current.id !== previewDevice.sessionDevice;
  // Catalog thumbnails and sizes describe the session device's file. Hide
  // them for path-based deliveries when a different device serves the preview.
  const thumbnailEntries = remotePreview
    ? visibleEntries.filter(entry => !isDevicePreviewArtifact(entry)) : visibleEntries;
  const thumbnails = useArtifactThumbnails(scrollRef, thumbnailEntries, visible && !hasPreview, ws, sid, engine, space);
  const receiveThumbnail = thumbnails.receive;

  const request = useCallback((before: number | null = null, scan = false, historyBefore: string | null = null) => {
    if (pending.current) {
      // Turn completions may arrive while an older page is still loading.
      // Coalesce head refreshes without replacing that page or its cursor.
      if (before === null && !scan) refreshPending.current = true;
      return;
    }
    lastRequest.current = [before, scan, historyBefore];
    const id = uuid();
    setError("");
    if (!ws?.sendGetSessionArtifacts(sid, engine, space, id, before, scan, historyBefore)) {
      setError("连接暂时不可用，请重试"); return;
    }
    pending.current = { id, scan, append: before !== null };
    setBusy(true);
    timer.current = setTimeout(() => {
      pending.current = null; setBusy(false); setError("读取超时，请重试");
    }, 30_000);
  }, [ws, sid, engine, space]);

  useEffect(() => {
    const unsubscribe = onListen(message => {
      if (message.type === "file_preview") return receiveThumbnail(message);
      const owner = pending.current;
      if (message.sid !== sid || owner?.id !== message.request_id) return false;
      if (timer.current) clearTimeout(timer.current);
      pending.current = null;
      setBusy(false);
      if (message.error) { setError(message.error); return true; }
      catalogLoaded.current = true;
      setEntries(current => {
        const merged = new Map(current.map(item => [item.id, item]));
        message.entries.forEach(item => merged.set(item.id, item));
        return [...merged.values()].sort((a, b) => b.created_at - a.created_at);
      });
      if (owner.append || !paged.current) {
        setCursor(message.next_before ?? null);
        setMore(message.has_more);
      }
      if (owner.append) paged.current = true;
      if (owner.scan) setHistory({ before: message.history_before ?? null, more: message.history_more });
      // Paint the durable catalog first; then inspect one bounded history page.
      if (!firstScan.current && visibleRef.current) {
        firstScan.current = true;
        request(null, true);
      }
      return true;
    });
    return () => {
      unsubscribe();
      if (timer.current) clearTimeout(timer.current);
      pending.current = null;
      refreshPending.current = false;
    };
  }, [onListen, request, sid, receiveThumbnail]);

  useEffect(() => {
    if (!visible || requestedRevision.current === revision) return;
    requestedRevision.current = revision;
    request();
  }, [request, revision, visible]);
  useEffect(() => {
    if (visible && !busy && !pending.current && catalogLoaded.current && !firstScan.current) {
      firstScan.current = true;
      request(null, true);
    }
  }, [busy, request, visible]);
  useEffect(() => {
    if (visible && !busy && !pending.current && refreshPending.current) {
      refreshPending.current = false;
      request();
    }
  }, [busy, request, visible]);
  return <PanelFrame className="session-artifacts-panel" label="Artifacts">
    <PanelResizer ariaLabel="调整 Artifacts 面板宽度" />
    <div className="session-artifacts-list" hidden={hasPreview}>
      <div className={`artifact-head${previewDevice ? " with-preview-device" : ""}`}>
        <div className="artifact-title"><Icon name="archive" size={18} /><b>Artifacts</b></div>
        {previewDevice && !hasPreview && <ArtifactDevicePicker selection={previewDevice} />}
        <RefreshButton label="刷新 Artifacts" busy={busy} failed={!!error} onClick={() => {
          thumbnails.refresh(); firstScan.current = false; request();
        }} />
        <PanelExpandButton label="Artifacts" />
        <PanelCloseButton label="收起 Artifacts" onClick={onClose} />
      </div>
      <p className="session-artifacts-caption">附件与交付文件</p>
      <div className="session-artifacts-filters" role="group" aria-label="文件类型">
        {([["all", "全部"], ["image", "图片"], ["document", "文档"], ["file", "其他"]] as const).map(([value, label]) =>
          <button key={value} type="button" aria-pressed={filter === value} onClick={() => setFilter(value)}>
            {label}{value === "all" && <small>{entries.length}</small>}
          </button>)}
      </div>
      <div className="session-artifacts-scroll" ref={scrollRef}>
        {!entries.length && !busy && !error && <div className="session-artifacts-empty">
          <Icon name="archive" size={32} /><p>还没有文件</p><small>上传的附件和回答中的文件会整理在这里。</small>
        </div>}
        {!!entries.length && !visibleEntries.length && <p className="session-artifacts-empty">已加载的文件中没有此类型</p>}
        {visibleEntries.map((entry, index) => {
          const canSwitchDevice = !!previewDevice && isDevicePreviewArtifact(entry);
          const showSessionFileMetadata = !remotePreview || !canSwitchDevice;
          const thumbnail = showSessionFileMetadata && thumbnails.sources.get(entry.id);
          const showSize = entry.available && showSessionFileMetadata
            && (entry.size > 0 || (entry.size === 0 && isAbsolutePreviewPath(entry.path)));
          return <Fragment key={entry.id}>
            {(index === 0 || dateGroup(entry.created_at) !== dateGroup(visibleEntries[index - 1].created_at)) &&
              <h3 className="session-artifacts-date">{dateGroup(entry.created_at)}</h3>}
            <button className="session-artifact-row" data-artifact-image={entry.kind === "image" ? entry.id : undefined}
              title={entry.path} disabled={!entry.available && !canSwitchDevice} onClick={() => onSelect(entry)}>
              <span className={`session-artifact-icon ${entry.kind}`}>
                {entry.kind === "image" && thumbnail
                  ? <img src={thumbnail} alt="" decoding="async" />
                  : <Icon name={entry.kind === "image" ? "image" : entry.kind === "file" ? "code" : "read"} size={22} />}
              </span>
              <span className="session-artifact-info"><b>{entry.name}</b><small>
                {entry.kind === "image" ? "图片" : entry.kind === "document" ? "文档" : "文件"}
                {showSize && ` · ${entry.size < 1024 ? `${entry.size} B` : entry.size < 1048576
                  ? `${(entry.size / 1024).toFixed(1)} KB` : `${(entry.size / 1048576).toFixed(1)} MB`}`}
                {` · ${entry.source === "upload" ? "上传附件" : "AI 交付"}`}
                {!entry.available && (canSwitchDevice ? " · 会话设备上不可用" : " · 文件已移动或删除")}
              </small></span><Icon name="chevron-right" size={16} />
            </button>
          </Fragment>;
        })}
        {error && <p className="session-artifacts-error" role="alert">{error}</p>}
        {(busy || more || history.more || error) && <div className="session-artifacts-footer"><button
          className="session-artifacts-more" disabled={busy} onClick={() => {
          if (error) request(...lastRequest.current);
          else request(cursor, !more, history.before);
        }}><Icon name={error ? "refresh" : "clock"} size={14} />
          <span role={busy ? "status" : undefined}>{busy ? "正在整理…" : error ? "重试" : "查看更早的文件"}</span>
          {!error && <Icon name="chev" size={13} />}
        </button></div>}
      </div>
    </div>
    {hasPreview && <>
      <Suspense fallback={<p role="status">加载预览…</p>}>
        <ArtifactPanel key={`${preview.artifact?.sid}:${preview.artifact?.file}:${preview.artifact?.requestId}`}
          {...preview} artifact={preview.artifact!} active="diff" hasBtw={false} onTab={() => {}}
          onBack={onBack} backLabel="返回 Artifacts"
          displayName={selected?.path === (preview.artifact?.fileSource?.sessionPath ?? preview.artifact?.file)
            ? selected?.name : undefined} />
      </Suspense>
    </>}
  </PanelFrame>;
}
