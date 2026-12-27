// Icon paths lifted verbatim from design/prototype.html (the I dictionary).
// One <Icon name="..."/> component renders the SVG; sizes via prop.
import { memo, useEffect, useId, useState } from "react";
import type { Engine } from "./protocol";
import { DshWhale, DshWhaleReplay } from "./components/DshWhale";
import geminiMark from "./assets/gemini-mark.svg?no-inline";
import dshMark from "./assets/dsh-mark.svg?no-inline";
import engineMarks from "./assets/engine-marks.svg?no-inline";
import claudeWorkingFrames from "./assets/claude-working.svg?no-inline";
import claudeAlternatingFrames from "./assets/claude-working-alternating.svg?no-inline";

export function EngineIcon({ engine, size = 16 }: { engine: Engine; size?: number }) {
  if (engine === "antigravity") return <img className="engine-brand-icon antigravity" src={geminiMark} width={size} height={size} alt="" aria-hidden="true" draggable={false} />;
  if (engine === "dsh") return <span className="engine-brand-icon dsh" aria-hidden="true" style={{ width: size, height: size, maskImage: `url(${dshMark})`, WebkitMaskImage: `url(${dshMark})` }} />;
  return <svg viewBox="0 0 24 24" width={size} height={size}
    className={`engine-brand-icon ${engine}`} aria-hidden="true" focusable="false">
    <use href={`${engineMarks}#${engine}`} />
  </svg>;
}

// Keep the completed mark's click replay independent of the live animation.
function ClaudeDoneReplay({ size }: { size: number }) {
  return <span className="claude-working-mark" style={{ width: size, height: size }} aria-hidden="true">
    <img src={claudeWorkingFrames} width={size * 9} height={size} alt="" draggable={false} />
  </span>;
}

export function EngineWorking({ engine, size = 22 }: { engine: Engine; size?: number }) {
  if (engine === "dsh") return <DshWhale size={Math.min(18, size)} />;
  return engine === "claude"
    ? <span className="claude-working-mark is-alternating" style={{ width: size, height: size }} aria-hidden="true">
        <img src={claudeAlternatingFrames} width={size * 326} height={size} alt="" draggable={false} />
      </span>
    : <WorkingSpark size={size} gemini={engine === "antigravity"} />;
}

export function EngineDone({ engine, size = 22, label }: {
  engine: Engine; size?: number; label?: string;
}) {
  const [playing, setPlaying] = useState(false);
  useEffect(() => {
    if (!playing) return;
    const timer = window.setTimeout(() => setPlaying(false), 810);
    return () => window.clearTimeout(timer);
  }, [playing]);
  if (engine === "dsh") return <DshWhaleReplay size={size} label={label} />;
  if (engine !== "claude") {
    return <SparkReplay key={engine} engine={engine} size={size} label={label} />;
  }
  return <button type="button" className="engine-done-mark spark-btn" aria-label={label ?? "Claude 已完成"}
    title="重播完成动画" onClick={() => {
      if (!window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) setPlaying(true);
    }}>
    {playing ? <ClaudeDoneReplay size={size} /> : <EngineIcon engine={engine} size={size} />}
  </button>;
}

const PATHS: Record<string, string> = {
  search: '<circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  paperclip: '<path d="m21 11-8.5 8.5a6 6 0 0 1-8.5-8.5l9-9a4 4 0 0 1 5.7 5.7l-9 9a2 2 0 0 1-2.8-2.8l8.4-8.4"/>',
  'panel-right': '<rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M15 4v16"/>',
  image: '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8" cy="8" r="1.5"/><path d="m3 16 5-5 4 4 3-3 6 6"/>',
  camera: '<path d="M8 6l1.5-2h5L16 6h3a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2z"/><circle cx="12" cy="13" r="4"/>',
  back: '<path d="M15 18l-6-6 6-6"/>',
  bold: '<path d="M6 12h8a4 4 0 0 1 0 8H6V4h7a4 4 0 0 1 0 8"/>',
  dots: '<circle cx="12" cy="5" r="1.4"/><circle cx="12" cy="12" r="1.4"/><circle cx="12" cy="19" r="1.4"/>',
  settings: '<path d="M10 3h4l.8 2.6 2 1.15 2.65-.6 2 3.46-1.85 2v2.3l1.85 2-2 3.46-2.65-.6-2 1.15L14 22h-4l-.8-2.6-2-1.15-2.65.6-2-3.46 1.85-2v-2.3l-1.85-2 2-3.46 2.65.6 2-1.15z"/><circle cx="12" cy="12" r="3"/>',
  send: '<path d="M12 19V6M6 12l6-6 6 6"/>',
  waveform: '<path d="M3 11v2m4-5v8m5-12v16m5-12v8m4-5v2"/>',
  volume: '<path d="M3 9v6h4l5 4V5L7 9H3Zm13 0a4.2 4.2 0 0 1 0 6m2.5-8.5a7.8 7.8 0 0 1 0 11"/>',
  stop: '<rect x="6" y="6" width="12" height="12" rx="2.5"/>',
  pause: '<path d="M8 5v14M16 5v14"/>',
  'arrow-right': '<path d="M5 12h14m-5-5 5 5-5 5"/>',
  bolt: '<path d="M13 2L4 14h7l-1 8 9-12h-7l1-8z"/>',
  queue: '<path d="M4 7h16M4 12h16M4 17h10"/>',
  term: '<path d="M5 8l4 4-4 4M12 16h7"/>',
  wrap: '<path d="M3 5h18M3 11h14a4 4 0 0 1 0 8h-4m2.5-2.7L13 19l2.5 2.5M3 17h5"/>',
  analysis: '<ellipse cx="12" cy="12" rx="5" ry="11" transform="rotate(-45 12 12)"/><ellipse cx="12" cy="12" rx="5" ry="11" transform="rotate(45 12 12)"/><circle cx="12" cy="12" r="1" fill="currentColor" stroke="none"/>',
  keyboard: '<rect x="2" y="5" width="20" height="14" rx="2"/><path d="M5 9h1m3 0h1m3 0h1m3 0h1M5 12h1m3 0h1m3 0h1m3 0h1M7 15h10"/>',
  logout: '<path d="M9 21H5a2 2 0 01-2-2V5a2 2 0 012-2h4"/><path d="M16 17l5-5-5-5M21 12H9"/>',
  notify: '<path d="M18 8a6 6 0 00-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9"/><path d="M10 21h4"/>',
  close: '<path d="M18 6L6 18M6 6l12 12"/>',
  sun: '<circle cx="12" cy="12" r="4.2"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
  moon: '<path d="M20 14.5A8 8 0 019.5 4 8 8 0 1020 14.5z"/>',
  lock: '<rect x="4.5" y="10" width="15" height="10" rx="2.5"/><path d="M8 10V7a4 4 0 018 0v3"/>',
  eye: '<path d="M2.5 12S6 5 12 5s9.5 7 9.5 7-3.5 7-9.5 7-9.5-7-9.5-7z"/><circle cx="12" cy="12" r="2.7"/>',
  'eye-off': '<path d="M3 3l18 18M10.6 5.2A9.7 9.7 0 0112 5c6 0 9.5 7 9.5 7a15 15 0 01-2.3 3.2M6.2 6.2C3.8 8 2.5 12 2.5 12s3.5 7 9.5 7a9.7 9.7 0 004-1M9.9 9.9a3 3 0 004.2 4.2"/>',
  user: '<circle cx="12" cy="8" r="3.4"/><path d="M5.5 20a6.5 6.5 0 0113 0"/>',
  sliders: '<path d="M4 7h3m6 0h7M4 17h7m6 0h3"/><circle cx="10" cy="7" r="3"/><circle cx="14" cy="17" r="3"/>',
  spark: '<path d="M12 3l1.6 4.9L18.5 9.5l-4.9 1.6L12 16l-1.6-4.9L5.5 9.5l4.9-1.6L12 3z"/>',
  message: '<path d="M20 14a3 3 0 01-3 3H9l-5 4v-4a3 3 0 01-2-3V6a3 3 0 013-3h12a3 3 0 013 3z"/><path d="M7 8h8M7 12h5"/>',
  read: '<path d="M5 4h9l5 5v11H5z"/><path d="M14 4v5h5"/>',
  'file-text': '<path d="M14 3H6a1.5 1.5 0 0 0-1.5 1.5v15A1.5 1.5 0 0 0 6 21h12a1.5 1.5 0 0 0 1.5-1.5V9z"/><path d="M14 3v6h5.5M8 13h8M8 17h6"/>',
  'file-plus': '<path d="M5 4h9l5 5v11H5z"/><path d="M14 4v5h5M9 14h6M12 11v6"/>',
  bash: '<rect x="3.5" y="5" width="17" height="14" rx="2.5"/><path d="M7 10l2.5 2L7 14M12.5 14.5H16"/>',
  edit: '<path d="M4 20h4L18.5 9.5a2.1 2.1 0 00-3-3L5 17v3z"/>',
  plan: '<path d="M9 6h11M9 12h11M9 18h11"/><path d="M4.5 6h.01M4.5 12h.01M4.5 18h.01"/>',
  review: '<path d="M2.5 12S6 5 12 5s9.5 7 9.5 7-3.5 7-9.5 7-9.5-7-9.5-7z"/><circle cx="12" cy="12" r="2.7"/>',
  shield: '<path d="M12 3l7 3v5c0 4.5-3 8-7 10-4-2-7-5.5-7-10V6l7-3z"/><path d="M9.2 12l2 2 3.6-4"/>',
  verify: '<circle cx="12" cy="12" r="8.5"/><path d="M8.5 12.5l2.3 2.3 4.7-5"/>',
  info: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5v5M12 16h.01"/>',
  warning: '<path d="M10.3 4.4 2.5 18a2 2 0 001.7 3h15.6a2 2 0 001.7-3L13.7 4.4a2 2 0 00-3.4 0Z"/><path d="M12 9v4M12 17h.01"/>',
  run: '<path d="M8 5.5v13l11-6.5-11-6.5z"/>',
  research: '<circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.5-4.5M11 8v6M8 11h6"/>',
  simplify: '<path d="M4 7h16M7 12h10M10 17h4"/>',
  init: '<path d="M12 3v18M3 12h18" opacity=".25"/><circle cx="12" cy="12" r="8.5"/><path d="M12 8v4l2.5 2.5"/>',
  folder: '<path d="M3.5 7.5A1.5 1.5 0 015 6h4l2 2.5h8A1.5 1.5 0 0120.5 10v8A1.5 1.5 0 0119 19.5H5A1.5 1.5 0 013.5 18z"/>',
  'folder-open': '<path d="M3.5 10V7.5A1.5 1.5 0 015 6h4l2 2.5h7.5A1.5 1.5 0 0120 10"/><path d="M4.5 10.5h16l-2 8.5h-16z"/>',
  work: '<rect x="3.5" y="7" width="17" height="12.5" rx="2.5"/><path d="M8.5 7V5.5A1.5 1.5 0 0110 4h4a1.5 1.5 0 011.5 1.5V7M3.5 12h17M10 12v2h4v-2"/>',
  code: '<path d="M8.5 7L3.5 12l5 5M15.5 7l5 5-5 5M14 4l-4 16"/>',
  chev: '<path d="M6 9l6 6 6-6"/>',
  'chevrons-left': '<path d="M11 7l-5 5 5 5M18 7l-5 5 5 5"/>',
  'chevrons-right': '<path d="M13 7l5 5-5 5M6 7l5 5-5 5"/>',
  cpu: '<rect x="6.5" y="6.5" width="11" height="11" rx="2"/><path d="M9.5 2.5v2M14.5 2.5v2M9.5 19.5v2M14.5 19.5v2M2.5 9.5h2M2.5 14.5h2M19.5 9.5h2M19.5 14.5h2"/>',
  devices: '<rect x="3" y="4" width="14" height="11" rx="2"/><path d="M8 20h4M10 15v5"/><rect x="18" y="8" width="3" height="10" rx="1"/>',
  monitor: '<rect x="2" y="3.5" width="20" height="13" rx="2"/><path d="M12 16.5v4M8 20.5h8"/>',
  check: '<path d="M5 12.5l4.5 4.5L19 7"/>',
  archive: '<rect x="3" y="4" width="18" height="4" rx="1.5"/><path d="M5 8v9a2 2 0 002 2h10a2 2 0 002-2V8"/><path d="M10 12h4"/>',
  layers: '<path d="m12 3 9 5-9 5-9-5zM3 12l9 5 9-5M3 16l9 5 9-5"/>',
  pin: '<path d="M9 3h6l-1 6 3 3v2H7v-2l3-3zM12 14v7"/>',
  trash: '<path d="M4 7h16M9 7V4h6v3M7 7l1 13h8l1-13M10 11v5M14 11v5"/>',
  branch: '<circle cx="6" cy="5" r="2"/><circle cx="18" cy="7" r="2"/><circle cx="6" cy="19" r="2"/><path d="M6 7v10M8 8.5c4.5 0 5.5-1.5 8-1.5"/>',
  copy: '<rect x="8" y="8" width="14" height="14" rx="2"/><path d="M4 16a2 2 0 01-2-2V4a2 2 0 012-2h10a2 2 0 012 2"/>',
  clipboard: '<rect x="5" y="5" width="14" height="16" rx="2"/><rect x="9" y="2" width="6" height="6" rx="1"/>',
  expand: '<path d="M9 4H4v5M15 4h5v5M20 15v5h-5M9 20H4v-5"/>',
  refresh: '<path d="M20 7v5h-5"/><path d="M19 12a7.5 7.5 0 10.4 4.7"/>',
  sync: '<path d="M20 4v5h-5M4 20v-5h5M20 9A8.5 8.5 0 0 0 5 7M4 15a8.5 8.5 0 0 0 15 2"/>',
  activity: '<path d="M2 12h5l3-7 4 14 3-7h5"/>',
  palette: '<path d="M21 12a9 9 0 1 0-9 9h1.5a2 2 0 0 0 1.6-3.2 1.8 1.8 0 0 1 1.4-2.8H18a3 3 0 0 0 3-3z"/><path d="M7.5 13h.01M8.5 8.5h.01M12.5 6.8h.01M16.5 9h.01"/>',
  download: '<path d="M12 3v12m-5-5 5 5 5-5M4 16v5h16v-5"/>',
  history: '<path d="M4 8V3m0 0h5M4 3l3.2 3.2"/><path d="M5.2 17.5A8.5 8.5 0 1012 3.5"/><path d="M12 7.5V12l3 2"/>',
  globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 010 18M12 3a14 14 0 000 18"/>',
  calendar: '<rect x="3.5" y="5.5" width="17" height="15" rx="2.5"/><path d="M8 3.5v4M16 3.5v4M3.5 10h17"/>',
  clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
  'chevron-left': '<path d="M15 18l-6-6 6-6"/>',
  'chevron-right': '<path d="M9 18l6-6-6-6"/>',
  // model-tier glyphs (one per model, so the picker rows are distinct)
  // reasoning-effort gauges: same dial, needle sweeps left(低)->right(最大)
  gauge1: '<path d="M4 16a8 8 0 0116 0"/><path d="M12 16L7.5 12.6"/><circle cx="12" cy="16" r="1.3"/>',
  gauge2: '<path d="M4 16a8 8 0 0116 0"/><path d="M12 16L9.4 11"/><circle cx="12" cy="16" r="1.3"/>',
  gauge3: '<path d="M4 16a8 8 0 0116 0"/><path d="M12 16L12.3 10"/><circle cx="12" cy="16" r="1.3"/>',
  gauge4: '<path d="M4 16a8 8 0 0116 0"/><path d="M12 16L14.9 11"/><circle cx="12" cy="16" r="1.3"/>',
  gauge5: '<path d="M4 16a8 8 0 0116 0"/><path d="M12 16L16.8 12.8"/><circle cx="12" cy="16" r="1.3"/>',
  crown: '<path d="M4 17L3 8l5 3.5L12 5.5l4 6 5-3.5-1 9"/><path d="M4 17h16"/>',
  gem: '<path d="M7 4h10l4 5.5-9 11L3 9.5z"/><path d="M3 9.5h18M7 4l2 5.5M17 4l-2 5.5M9 9.5l3 11 3-11"/>',
  leaf: '<path d="M20.5 3C17 5 12 3.5 7.7 6.3a7 7 0 009.7 10C20 13.5 20.5 8.5 20.5 3Z"/><path d="M3 21c2-5 6-8 11-11"/>',
  balance: '<path d="M12 5v13M9 18.5h6M4.5 8.5h15"/><path d="M2 12.5l2.5-4 2.5 4M17 12.5l2.5-4 2.5 4"/><path d="M2 12.5a2.45 2.1 0 004.9 0M17 12.5a2.45 2.1 0 004.9 0"/>',
  book: '<path d="M3 5.5c3-1 6-1 9 .5 3-1.5 6-1.5 9-.5v13c-3-1-6-1-9 .5-3-1.5-6-1.5-9-.5z"/><path d="M12 6v13"/>',
};

// Avoid replacing identical SVG paths whenever a session update re-renders the shell.
export const Icon = memo(function Icon({ name, size = 20, sw = 1.75 }: { name: string; size?: number; sw?: number }) {
  return (
    <svg viewBox="0 0 24 24" width={size} height={size} fill="none" stroke="currentColor"
      strokeWidth={sw} strokeLinecap="round" strokeLinejoin="round"
      dangerouslySetInnerHTML={{ __html: PATHS[name] || "" }} />
  );
});

// A 4-point spark (concave star), the base of the Claude mark. `s` scales it
// about the centre; `rot` rotates it. Original shape, drawn to read as an
// AI "spark" rather than a sun.
const SPARK = "M12 1.7 C 12.5 8.4 15.6 11.5 22.3 12 C 15.6 12.5 12.5 15.6 12 22.3 C 11.5 15.6 8.4 12.5 1.7 12 C 8.4 11.5 11.5 8.4 12 1.7 Z";
function sparkTransform(s: number, rot = 0): string {
  const t = 12 * (1 - s);
  return `rotate(${rot} 12 12) translate(${t} ${t}) scale(${s})`;
}

// Static Claude mark: a spark with a small diagonal spark behind it.
export function ClaudeMark({ size = 16, className }: { size?: number; className?: string }) {
  return (
    <svg viewBox="0 0 24 24" width={size} height={size} fill="currentColor" className={className} aria-hidden="true">
      <path d={SPARK} transform={sparkTransform(0.42, 45)} opacity="0.55" />
      <path d={SPARK} transform={sparkTransform(0.9)} />
    </svg>
  );
}

function SparkReplay({ engine, size, label }: {
  engine: "codex" | "antigravity"; size: number; label?: string;
}) {
  const gemini = engine === "antigravity";
  const frameMs = gemini ? WORK_FRAME_MS : 110;
  const [frame, setFrame] = useState<number | null>(null);
  useEffect(() => {
    if (frame === null) return;
    const id = window.setTimeout(() => setFrame(frame + 1 < WORK_FRAMES.length ? frame + 1 : null), frameMs);
    return () => window.clearTimeout(id);
  }, [frame, frameMs]);
  const play = () => {
    if (frame !== null || (gemini && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches)) return;
    setFrame(0);
  };
  return (
    <button type="button" className="spark-btn" onClick={play}
      aria-label={label ?? (gemini ? "Gemini 已完成" : "Codex")} title="重播完成动画">
      {gemini && frame === null ? <EngineIcon engine={engine} size={size} />
        : <SparkFrame size={size} gemini={gemini} frame={frame} />}
    </button>
  );
}

// The main and diagonal sparks trade size frame by frame.
const WORK_FRAMES: Array<[number, number]> = [
  [0.55, 0.0], [0.85, 0.35], [1.0, 0.6], [0.8, 0.85], [0.5, 1.0], [0.32, 0.72],
];
const WORK_FRAME_MS = 125;
function WorkingSpark({ size, gemini }: { size: number; gemini: boolean }) {
  const [i, setI] = useState(0);
  useEffect(() => {
    if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) return;
    const id = window.setInterval(() => setI((x) => (x + 1) % WORK_FRAMES.length), WORK_FRAME_MS);
    return () => clearInterval(id);
  }, []);
  return <SparkFrame size={size} gemini={gemini} frame={i} />;
}

function SparkFrame({ size, gemini, frame }: { size: number; gemini: boolean; frame: number | null }) {
  const id = useId();
  const [a, b] = frame === null ? [0.9, 0.42] : WORK_FRAMES[frame];
  const spark = (scale: number, rotation = 0, opacity?: number) => {
    const transform = sparkTransform(scale, rotation);
    return gemini ? <use href={`#${id}-spark`} transform={transform} opacity={opacity} />
      : <path d={SPARK} transform={transform} opacity={opacity} />;
  };
  return (
    <svg viewBox="0 0 24 24" width={size} height={size} fill="currentColor"
      className={gemini ? "gemini-working-spark" : undefined} aria-hidden="true">
      {gemini && <defs>
        {/* Apply the brand mark's gradients to the shared Codex silhouette. */}
        <linearGradient id={`${id}-green`} gradientUnits="userSpaceOnUse" x1="7" y1="15.5" x2="11" y2="12">
          <stop stopColor="#08B962" /><stop offset="1" stopColor="#08B962" stopOpacity="0" />
        </linearGradient>
        <linearGradient id={`${id}-red`} gradientUnits="userSpaceOnUse" x1="8" y1="5.5" x2="11.5" y2="11">
          <stop stopColor="#F94543" /><stop offset="1" stopColor="#F94543" stopOpacity="0" />
        </linearGradient>
        <linearGradient id={`${id}-yellow`} gradientUnits="userSpaceOnUse" x1="3.5" y1="13.5" x2="17.5" y2="12">
          <stop stopColor="#FABC12" /><stop offset=".46" stopColor="#FABC12" stopOpacity="0" />
        </linearGradient>
        <g id={`${id}-spark`}>
          <path d={SPARK} fill="#3186FF" />
          <path d={SPARK} fill={`url(#${id}-green)`} />
          <path d={SPARK} fill={`url(#${id}-red)`} />
          <path d={SPARK} fill={`url(#${id}-yellow)`} />
        </g>
      </defs>}
      {b > 0 && spark(b, 45, frame === null ? 0.55 : 0.8)}
      {spark(a)}
    </svg>
  );
}
