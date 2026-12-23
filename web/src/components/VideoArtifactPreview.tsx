import { useContext, useEffect, useRef, useState } from "react";
import { isIOS } from "../use-mobile-viewport";
import { VideoDownload } from "./VideoDownload";
import { PanelVisible } from "../right-panel-presentation";
import { artifactMediaUrl } from "../preview-path";

const STALL_CONFIRM_MS = 120;
const REPEAT_STALL_MS = 10_000;
const REFILL_SECONDS = 3;
const MAX_REFILL_MS = 4_000;

function bufferedAhead(video: HTMLVideoElement) {
  const ranges = video.buffered;
  const time = video.currentTime;
  for (let i = 0; i < ranges.length; i++) {
    if (ranges.start(i) <= time && time < ranges.end(i)) return ranges.end(i) - time;
  }
  return 0;
}

export function VideoArtifactPreview({ machineId, mediaId, title, size }: {
  machineId?: string | null;
  mediaId?: string;
  title: string;
  size?: number;
}) {
  const src = artifactMediaUrl(machineId, mediaId);
  if (!src) {
    return <div className="preview-error">视频地址已失效，请刷新文件重试。</div>;
  }
  return <VideoPlayer key={src} src={src} title={title} size={size} />;
}

function VideoPlayer({ src, title, size }: { src: string; title: string; size?: number }) {
  const visible = useContext(PanelVisible);
  const ref = useRef<HTMLVideoElement>(null);
  const [error, setError] = useState<string>();
  const [refilling, setRefilling] = useState(false);
  const playback = useRef<"idle" | "playing" | "refilling">("idle");
  const stallTimer = useRef<number | undefined>(undefined);
  const lastStall = useRef(-Infinity);

  function resetPlayback() {
    window.clearTimeout(stallTimer.current);
    playback.current = "idle";
    lastStall.current = -Infinity;
    setRefilling(false);
  }

  function onWaiting(video: HTMLVideoElement) {
    // Startup, seeking and a single late packet should use native playback.
    if (playback.current !== "playing" || video.paused || video.seeking || video.ended || document.hidden
        || !visible || video.readyState >= video.HAVE_FUTURE_DATA) return;
    playback.current = "idle";
    // Chrome can emit waiting/playing within a single frame. Give the native
    // player a chance to recover before counting this as a real stall.
    stallTimer.current = window.setTimeout(() => {
      if (video.paused || video.seeking || video.ended || video.error || document.hidden
          || video.readyState >= video.HAVE_FUTURE_DATA) return;
      const now = performance.now();
      const repeated = now - lastStall.current < REPEAT_STALL_MS;
      lastStall.current = now;
      if (!repeated || video.duration - video.currentTime < 1) return;
      playback.current = "refilling";
      video.pause();
      setRefilling(true);
    }, STALL_CONFIRM_MS);
  }

  useEffect(() => {
    const video = ref.current;
    if (!video || !refilling || !visible) return;
    // Only resume a pause we initiated. A manual play, seek, hidden panel
    // or source change ends this wait and drops its resume callback.
    const resume = () => {
      // Cancellation must take effect even before React removes the listeners.
      if (playback.current !== "refilling") return;
      resetPlayback();
      if (!video.paused || video.error || video.seeking || video.ended || document.hidden) return;
      void video.play().catch(() => { /* Native controls remain available. */ });
    };
    const check = () => {
      const target = Math.min(video.duration - video.currentTime, REFILL_SECONDS * video.playbackRate);
      if (bufferedAhead(video) >= target) resume();
    };
    const timer = window.setTimeout(resume, MAX_REFILL_MS);
    video.addEventListener("progress", check);
    document.addEventListener("visibilitychange", resetPlayback);
    check();
    return () => {
      window.clearTimeout(timer);
      video.removeEventListener("progress", check);
      document.removeEventListener("visibilitychange", resetPlayback);
    };
  }, [refilling, visible]);

  useEffect(() => {
    const video = ref.current;
    if (!video) return;
    video.src = src;
    return () => {
      window.clearTimeout(stallTimer.current);
      video.pause();
      video.removeAttribute("src");
      video.load(); // Cancel outstanding ranges, including Safari's metadata read.
    };
  }, [src]);
  useEffect(() => {
    if (!visible) {
      resetPlayback();
      ref.current?.pause();
    }
  }, [visible]);
  const info = refilling
    ? <span>正在缓冲 · <button type="button" onClick={resetPlayback}>保持暂停</button></span>
    : <span>{size != null ? `${(size / 1024 / 1024).toFixed(1)} MiB` : "视频"}</span>;
  return <div className="artifact-video-stage">
    <video ref={ref} controls playsInline preload="metadata" aria-label={title}
      onPlay={event => {
        resetPlayback();
        event.currentTarget.preload = "auto";
      }}
      onPlaying={event => {
        window.clearTimeout(stallTimer.current);
        if (!event.currentTarget.paused) playback.current = "playing";
      }}
      onWaiting={event => onWaiting(event.currentTarget)}
      onPause={() => { if (playback.current !== "refilling") resetPlayback(); }}
      onSeeking={resetPlayback}
      onEnded={resetPlayback}
      onError={() => {
        resetPlayback();
        const code = ref.current?.error?.code;
        setError(code === 3 || code === 4
          ? "无法播放这段视频，可能是当前浏览器不支持其编码。可以下载后播放，或刷新文件重试。"
          : "视频读取中断，请确认设备在线后刷新文件重试。");
      }} />
    {isIOS()
      ? <VideoDownload src={src} title={title} size={size} info={info} />
      : <div className="artifact-video-footer">
          {info}
          <a href={`${src}?download=1`} download={title}>下载视频</a>
        </div>}
    {error && <p className="artifact-video-error" role="alert">{error}</p>}
  </div>;
}
