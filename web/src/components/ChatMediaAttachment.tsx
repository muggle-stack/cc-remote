import { useEffect, useRef, useState } from "react";
import { Icon } from "../icons";
import { artifactMediaUrl } from "../preview-path";
import type { QueryFile, UserFileMeta } from "../protocol";
import {
  mediaUploadTarget, removeMediaUpload, type MediaUploadProgress,
} from "../media-upload";

const WAVEFORM_BARS = 48;

function clock(seconds: number): string {
  const rounded = Math.floor(seconds);
  return `${Math.floor(rounded / 60)}:${String(rounded % 60).padStart(2, "0")}`;
}

function fileSize(size: number | undefined): string {
  if (size === undefined) return "";
  return size >= 1024 * 1024 ? `${(size / (1024 * 1024)).toFixed(1)} MiB` : `${Math.ceil(size / 1024)} KiB`;
}

export function ChatMediaUploadProgress({ progress, onCancel }: {
  progress: MediaUploadProgress; onCancel: () => void;
}) {
  const percent = Math.floor(100 * progress.offset / progress.size);
  return <div className="attach show" role="status">
    <span className="attach-file chat-media-upload">
      <span className="attach-fn">{progress.filename}</span>
      <progress value={progress.offset} max={progress.size} aria-label="上传进度" />
      <span>{percent}%</span>
      <button type="button" className="attach-x" onClick={onCancel} aria-label="取消上传">
        <Icon name="close" size={12} />
      </button>
    </span>
  </div>;
}

export function AudioMessageAttachment({ src, file, compact = false, onRemove }: {
  src: string; file: UserFileMeta; compact?: boolean; onRemove?: () => void;
}) {
  const audio = useRef<HTMLAudioElement>(null);
  const playbackAttempt = useRef(0);
  const [playing, setPlaying] = useState(false);
  const [duration, setDuration] = useState(0);
  const [position, setPosition] = useState(0);
  const [error, setError] = useState(false);
  const [waveform, setWaveform] = useState<number[]>([]);
  const [showWaveform, setShowWaveform] = useState(false);
  useEffect(() => {
    const player = audio.current;
    if (!player) return;
    playbackAttempt.current++;
    setPlaying(false);
    setDuration(0);
    setPosition(0);
    setError(false);
    setWaveform([]);
    setShowWaveform(false);
    player.src = src;
    return () => {
      player.pause();
      player.removeAttribute("src");
      player.load();
    };
  }, [src]);
  const eligible = !compact && file.size !== undefined && file.size <= 6 * 1024 * 1024
    && duration > 0 && duration <= 90;
  useEffect(() => {
    if (!eligible || !showWaveform || !window.AudioContext) return;
    const controller = new AbortController();
    const context = new AudioContext();
    void (async () => {
      try {
        const response = await fetch(src, { signal: controller.signal, credentials: "same-origin" });
        if (!response.ok) return;
        const buffer = await context.decodeAudioData(await response.arrayBuffer());
        if (controller.signal.aborted) return;
        const samples = buffer.getChannelData(0);
        const bars = Array.from({ length: WAVEFORM_BARS }, (_, index) => {
          const from = Math.floor(index * samples.length / WAVEFORM_BARS);
          const to = Math.floor((index + 1) * samples.length / WAVEFORM_BARS);
          let peak = 0;
          for (let sample = from; sample < to; sample += 4) peak = Math.max(peak, Math.abs(samples[sample]));
          return peak;
        });
        const maximum = Math.max(0.02, ...bars);
        setWaveform(bars.map(peak => Math.max(0.13, peak / maximum)));
      } catch { /* Playback and the time slider are available without waveform decoding. */ }
    })();
    return () => { controller.abort(); void context.close().catch(() => {}); };
  }, [eligible, showWaveform, src]);

  const toggle = () => {
    const player = audio.current;
    if (!player) return;
    const attempt = ++playbackAttempt.current;
    if (!player.paused) {
      player.pause();
      return;
    }
    if (player.error) player.load();
    setError(false);
    void player.play().catch((cause: unknown) => {
      if (audio.current === player && playbackAttempt.current === attempt
          && !(cause instanceof DOMException && cause.name === "AbortError")) {
        setError(true);
        setPlaying(false);
      }
    });
  };
  const updateDuration = (player: HTMLAudioElement) => {
    if (Number.isFinite(player.duration) && player.duration > 0) setDuration(player.duration);
  };
  return <div className={`chat-audio${compact ? " compact" : ""}`}>
    <audio ref={audio} preload="metadata"
      onLoadedMetadata={event => updateDuration(event.currentTarget)}
      onDurationChange={event => updateDuration(event.currentTarget)}
      onTimeUpdate={event => {
        updateDuration(event.currentTarget);
        setPosition(event.currentTarget.currentTime);
      }}
      onPlay={event => {
        updateDuration(event.currentTarget);
        setPlaying(true);
        setError(false);
        setShowWaveform(true);
      }}
      onPause={() => setPlaying(false)} onEnded={() => setPlaying(false)} onError={event => {
        if (event.currentTarget.error) { setError(true); setPlaying(false); }
      }} />
    <button type="button" className="chat-audio-toggle" onClick={toggle}
      aria-label={`${playing ? "暂停" : error ? "重试播放" : "播放"} ${file.filename}`}>
      <span className={playing ? "chat-audio-pause" : "chat-audio-play"} aria-hidden="true" />
    </button>
    <div className="chat-audio-body">
      <span className="chat-audio-name" title={file.filename}>{file.filename}</span>
      {error ? <a className="chat-audio-meta" href={`${src}?download=1`} download={file.filename}>下载音频</a>
        : compact ? <span className="chat-audio-meta">
          {[duration > 0 ? clock(duration) : "", fileSize(file.size)].filter(Boolean).join(" · ")}
        </span> : <div className="chat-audio-progress">
          <div className={`chat-audio-track${waveform.length ? " waveform" : ""}`}>
            {waveform.length > 0 && <div aria-hidden="true" className="chat-audio-wave">
              {waveform.map((peak, index) => <i key={index} style={{ height: `${peak * 100}%` }}
                className={duration && index / waveform.length <= position / duration ? "played" : ""} />)}
            </div>}
            <input type="range" min={0} max={duration || 1} step={0.05} value={position}
              disabled={!duration} aria-label={`${file.filename} 播放进度`}
              onChange={event => {
                const time = Number(event.currentTarget.value);
                if (audio.current) audio.current.currentTime = time;
                setPosition(time);
              }} />
          </div>
          <span className="chat-audio-meta">{clock(position)} / {duration ? clock(duration) : "–:––"}</span>
        </div>}
    </div>
    {onRemove && <button type="button" className="attach-x" onClick={onRemove} aria-label={`移除 ${file.filename}`}>
      <Icon name="close" size={12} />
    </button>}
  </div>;
}

export function DraftFileAttachments({ draftKey, files, onRemove }: {
  draftKey: string; files: QueryFile[]; onRemove: (index: number) => void;
}) {
  const target = mediaUploadTarget(draftKey);
  return files.map((file, index) => {
    const remove = () => {
      onRemove(index);
      if (target && file.upload_id) void removeMediaUpload(target, file.upload_id);
    };
    const src = artifactMediaUrl(target?.machineId, file.upload_id);
    return src && file.media_type?.startsWith("audio/")
      ? <AudioMessageAttachment key={file.upload_id} compact src={src} file={file} onRemove={remove} />
      : <span key={file.upload_id ?? index} className="attach-file">
        <Icon name="read" size={14} />
        <span className="attach-fn">{file.filename}</span>
        {file.upload_id && <span className="chat-audio-meta">{fileSize(file.size)}</span>}
        <button type="button" className="attach-x" onClick={remove} aria-label="移除"><Icon name="close" size={12} /></button>
      </span>;
  });
}

export function ChatMediaAttachment({ file, machineId }: { file: UserFileMeta; machineId?: string }) {
  const src = artifactMediaUrl(machineId, file.media_id);
  if (src && file.media_type?.startsWith("audio/")) return <AudioMessageAttachment src={src} file={file} />;
  if (src && file.media_type?.startsWith("video/")) return <div className="chat-video-attachment">
    <span title={file.filename}>{file.filename}</span>
    <video src={src} controls playsInline preload="none" aria-label={file.filename} />
  </div>;
  return <span className="ubub-file"><Icon name="read" size={14} />{file.filename}</span>;
}
