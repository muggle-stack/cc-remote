import { useEffect, useState } from "react";
import whale from "../assets/dsh-whale.png?no-inline";
import "./DshWhale.css";

// DeepSeek Harness dsh-v0.3.0-rc.4, RunningWhaleTail + running-whale@2x.png.
// MIT, Copyright (c) 2026 DeepSeek. See public/licenses/deepseek-harness.txt.
const REST_PATH = "M8.844 13.742C8.967 12.328 8.45 10.4 8.45 9.65C8.45 8.94 8.88 8.43 9.6 8.43C11.285 8.43 12.106 8.281 12.685 8.104C13.71 7.791 14.585 6.768 15.055 5.945C15.137 5.803 14.99 5.641 14.829 5.671C13.829 5.86 12.828 5.376 11.827 4.978C10.659 4.514 9.491 4.707 8.935 4.876C8.805 4.915 8.658 4.819 8.636 4.686C8.468 3.643 7.405 2.615 5.498 2.238C4.54 2.048 3.748 1.574 3.347 1.202C3.252 1.113 3.088 1.125 3.03 1.242C2.628 2.059 2.168 3.82 5.248 6.115C5.82 6.494 6.31 6.785 6.574 7.637C6.72 8.104 6.157 9.168 6.061 9.368C5.157 11.27 5.089 12.19 4.926 13.742";

export function DshWhale({ size, playing = true, replay = 0 }: {
  size: number;
  playing?: boolean;
  replay?: number;
}) {
  return <span className="dsh-whale" style={{ width: size, height: size }} aria-hidden="true">
    {playing && <span key={replay} className="dsh-whale-motion"
      style={{ maskImage: `url("${whale}#${replay}")` }} />}
    <svg className="dsh-whale-rest" width="100%" height="100%" viewBox="0 0 16 16" fill="none">
      <path d={REST_PATH} stroke="currentColor" strokeWidth={1} />
    </svg>
  </span>;
}

export function DshWhaleReplay({ size, label }: { size: number; label?: string }) {
  const [replay, setReplay] = useState(0);
  const play = () => {
    if (!window.matchMedia("(prefers-reduced-motion: reduce)").matches) setReplay(value => value + 1);
  };
  useEffect(() => {
    if (!replay) return;
    // One cycle of the original 60-frame APNG. A second tap restarts the cycle.
    const timer = window.setTimeout(() => setReplay(0), 3000);
    return () => window.clearTimeout(timer);
  }, [replay]);
  return <button type="button" className="engine-done-mark dsh-whale-replay"
    aria-label={label ?? "重播鲸尾动画"}
    onPointerEnter={event => { if (event.pointerType === "mouse") play(); }}
    onClick={play}>
    <DshWhale size={size} playing={replay > 0} replay={replay} />
  </button>;
}
