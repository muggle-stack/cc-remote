import {
  useCallback, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState,
  type MouseEvent, type Ref, type UIEvent,
} from "react";
import { Icon } from "../icons";
import { canonicalTurnId } from "../history-browse";
import type { TurnNavigationMark } from "../turn-navigation";
import "./TurnNavigator.css";

const ROW_HEIGHT = 12;
const MAX_VISIBLE = 50;
const TOUCH_RAIL = "(hover: none), (pointer: coarse)";
const SCROLL_HINT_IDLE_MS = 720;
const TRACK_IDLE_MS = 1400;
type TouchPhase = "hidden" | "hint" | "active";

export interface TurnNavigatorHandle {
  showScrollHint: () => void;
}

export interface TurnNavigatorProps {
  scopeKey: string;
  marks: readonly TurnNavigationMark[];
  hasOlder: boolean;
  paged: boolean;
  loading: boolean;
  error: boolean;
  onLoadOlder: () => void;
  onJump: (mark: TurnNavigationMark) => void;
  onPin?: (mark: TurnNavigationMark) => Promise<void>;
  isPinned: (mark: TurnNavigationMark) => boolean;
  mobileOpen: boolean;
  onClose: () => void;
}

export function TurnNavigator({ marks, hasOlder, paged, loading, error, onLoadOlder, onJump, onPin,
  isPinned, activeId, mobileOpen, onClose, ref }: TurnNavigatorProps & {
    activeId?: string;
    ref?: Ref<TurnNavigatorHandle>;
  }) {
  const trackRef = useRef<HTMLDivElement>(null);
  const navRef = useRef<HTMLElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const previous = useRef<{ marks: readonly TurnNavigationMark[]; top: number; height: number } | null>(null);
  const gesture = useRef<{ y: number; touch: boolean; moved: boolean } | null>(null);
  const hideTimer = useRef<number | null>(null);
  const touchLease = useRef<{ phase: TouchPhase; expiresAt: number; timer: number | null }>({
    phase: "hidden", expiresAt: 0, timer: null,
  });
  const [touchInput, setTouchInput] = useState(() => typeof window !== "undefined"
    && window.matchMedia(TOUCH_RAIL).matches);
  const [touchPhase, setTouchPhase] = useState<TouchPhase>("hidden");
  const [position, setPosition] = useState({ top: 0, height: 0 });
  const [engaged, setEngaged] = useState(false);
  const [peekId, setPeekId] = useState<string | null>(null);
  const [pinning, setPinning] = useState<string | null>(null);
  const peekIndex = peekId === null ? -1 : marks.findIndex(mark => canonicalTurnId(mark) === peekId);
  const peek = peekIndex < 0 ? undefined : marks[peekIndex];
  const touchVisibility = touchInput ? (mobileOpen || peek ? "active" : touchPhase) : undefined;
  const touchHidden = touchVisibility === "hidden";
  const from = Math.max(0, Math.floor(position.top / ROW_HEIGHT));
  const count = position.height ? Math.ceil(position.height / ROW_HEIGHT) + 1 : 0;
  const older = hasOlder || position.top > 1;
  const newer = marks.length * ROW_HEIGHT - position.height - position.top > 1;

  const changeTouchPhase = useCallback((phase: TouchPhase) => {
    if (touchLease.current.phase === phase) return;
    touchLease.current.phase = phase;
    setTouchPhase(phase);
  }, []);
  const hideTouch = useCallback(() => {
    const lease = touchLease.current;
    if (lease.timer !== null) window.clearTimeout(lease.timer);
    lease.timer = null;
    changeTouchPhase("hidden");
  }, [changeTouchPhase]);
  const showTouch = (phase: Exclude<TouchPhase, "hidden">, duration: number) => {
    changeTouchPhase(phase);
    const lease = touchLease.current;
    lease.expiresAt = performance.now() + duration;
    if (lease.timer !== null) return;
    const expire = () => {
      const remaining = lease.expiresAt - performance.now();
      if (remaining > 0) lease.timer = window.setTimeout(expire, Math.ceil(remaining));
      else {
        lease.timer = null;
        changeTouchPhase("hidden");
      }
    };
    lease.timer = window.setTimeout(expire, duration);
  };
  useImperativeHandle(ref, () => ({
    showScrollHint: () => {
      if (touchInput && !mobileOpen && !peek && touchLease.current.phase !== "active") {
        showTouch("hint", SCROLL_HINT_IDLE_MS);
      }
    },
  }));

  useEffect(() => {
    const media = window.matchMedia(TOUCH_RAIL);
    const update = () => {
      hideTouch();
      setPeekId(null);
      setTouchInput(media.matches);
    };
    media.addEventListener("change", update);
    return () => media.removeEventListener("change", update);
  }, [hideTouch]);

  const measure = useCallback((track: HTMLDivElement) => {
    const next = { top: track.scrollTop, height: track.clientHeight };
    previous.current = { marks, ...next };
    setPosition(current => current.top === next.top && current.height === next.height ? current : next);
  }, [marks]);

  useLayoutEffect(() => {
    const track = trackRef.current;
    if (!track) return;
    const prior = previous.current;
    if (!prior || prior.marks !== marks) {
      if (!prior || prior.height === 0 || prior.marks.length * ROW_HEIGHT - prior.height - prior.top <= 1) {
        track.scrollTop = track.scrollHeight;
      } else {
        const first = Math.floor(prior.top / ROW_HEIGHT);
        const anchor = prior.marks[first];
        const next = anchor ? marks.findIndex(mark => canonicalTurnId(mark) === canonicalTurnId(anchor)) : -1;
        if (next >= 0) track.scrollTop = next * ROW_HEIGHT + prior.top % ROW_HEIGHT;
      }
    }
    measure(track);
    const observer = new ResizeObserver(() => {
      if (track.clientHeight && !previous.current?.height) track.scrollTop = track.scrollHeight;
      measure(track);
    });
    observer.observe(track);
    return () => observer.disconnect();
  }, [marks, measure]);

  useLayoutEffect(() => {
    const card = cardRef.current;
    const nav = navRef.current;
    const track = trackRef.current;
    if (!card || !nav || !track || !position.height) return;
    // Prepending older ticks can move the track in the layout effect above,
    // before the new position state commits. Use the live rail geometry here.
    const y = (peekIndex + 0.5) * ROW_HEIGHT - track.scrollTop;
    if (y < 0 || y > track.clientHeight) {
      setPeekId(null);
      return;
    }
    const max = Math.max(0, nav.clientHeight - card.offsetHeight);
    const trackTop = track.getBoundingClientRect().top - nav.getBoundingClientRect().top;
    card.style.top = `${Math.max(0, Math.min(max, trackTop + y - card.offsetHeight / 2))}px`;
  }, [peek, peekIndex, position, touchVisibility]);

  useEffect(() => {
    const browsing = touchInput ? touchVisibility !== "hidden" : engaged;
    if (paged && browsing && trackRef.current?.clientHeight
        && marks.length < MAX_VISIBLE && hasOlder && !loading && !error) onLoadOlder();
  }, [paged, engaged, touchInput, touchVisibility, marks.length, hasOlder, loading, error, onLoadOlder, position.height]);

  useEffect(() => {
    if (!peek && !mobileOpen && touchVisibility !== "active") return;
    const dismiss = (event: PointerEvent) => {
      if (!(event.target instanceof Node) || navRef.current?.contains(event.target)) return;
      setPeekId(null);
      hideTouch();
      if (mobileOpen) onClose();
    };
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, [peek, mobileOpen, onClose, hideTouch, touchVisibility]);

  useEffect(() => {
    if (!mobileOpen) return;
    const track = trackRef.current;
    if (track) track.scrollTop = track.scrollHeight;
    const frame = window.requestAnimationFrame(() => closeRef.current?.focus({ preventScroll: true }));
    return () => window.cancelAnimationFrame(frame);
  }, [mobileOpen]);

  useEffect(() => {
    const lease = touchLease.current;
    return () => {
      if (hideTimer.current !== null) window.clearTimeout(hideTimer.current);
      if (lease.timer !== null) window.clearTimeout(lease.timer);
    };
  }, []);

  const show = (mark: TurnNavigationMark) => {
    if (hideTimer.current !== null) window.clearTimeout(hideTimer.current);
    hideTimer.current = null;
    setPeekId(canonicalTurnId(mark));
  };
  const jump = (mark: TurnNavigationMark) => {
    setPeekId(null);
    hideTouch();
    if (mobileOpen) onClose();
    onJump(mark);
  };
  const close = () => {
    setPeekId(null);
    hideTouch();
    onClose();
  };
  const loadOlder = () => { if (paged && hasOlder && !loading && !error) onLoadOlder(); };
  const scroll = (event: UIEvent<HTMLDivElement>) => {
    const track = event.currentTarget;
    const towardOlder = track.scrollTop < (previous.current?.top ?? 0);
    if (towardOlder && track.scrollTop < ROW_HEIGHT * 4) loadOlder();
    if (touchInput && touchLease.current.phase === "active") showTouch("active", TRACK_IDLE_MS);
    measure(track);
  };
  const activate = (event: MouseEvent<HTMLButtonElement>, mark: TurnNavigationMark) => {
    const pointer = gesture.current;
    if (event.detail !== 0 && pointer?.moved) return;
    if (event.detail !== 0 && (pointer?.touch || touchInput)) show(mark);
    else jump(mark);
  };

  if (!marks.length) return null;
  const pinLabel = peek && isPinned(peek) ? "取消置顶这轮问答" : "置顶这轮问答";
  return <nav ref={navRef} className="turn-navigation" aria-label="会话导航"
    data-touch-phase={touchVisibility} data-mobile-open={mobileOpen}
    aria-hidden={touchHidden || undefined} inert={touchHidden} data-lock-horizontal-swipe
    onPointerEnter={event => {
      if (!touchInput && event.pointerType === "mouse") setEngaged(true);
      if (hideTimer.current !== null) window.clearTimeout(hideTimer.current);
    }}
    onPointerLeave={event => {
      if (touchInput || event.pointerType !== "mouse") return;
      if (hideTimer.current !== null) window.clearTimeout(hideTimer.current);
      hideTimer.current = window.setTimeout(() => setPeekId(null), 140);
    }}
    onKeyDown={event => {
      if (event.key !== "Escape") return;
      if (peek) setPeekId(null);
      else if (touchInput) close();
    }}>
    {mobileOpen && <button ref={closeRef} type="button" className="turn-navigation-close"
      aria-label="收起会话导航" onClick={close}><Icon name="close" size={16} /></button>}
    <div className="turn-navigation-strip" data-older={older} data-newer={newer}
      style={{ height: Math.min(MAX_VISIBLE, marks.length) * ROW_HEIGHT - 1 }}>
      <div className="turn-navigation-track" ref={trackRef} onScroll={scroll}
        onWheel={event => { if (event.deltaY < 0 && event.currentTarget.scrollTop < ROW_HEIGHT * 4) loadOlder(); }}
        onPointerDown={event => {
          gesture.current = { y: event.clientY, touch: event.pointerType === "touch", moved: false };
          if (touchInput) showTouch("active", TRACK_IDLE_MS);
          else setEngaged(true);
        }}
        onPointerCancel={() => {
          if (gesture.current) gesture.current.moved = true;
          setPeekId(null);
        }}
        onTouchMove={event => {
          const point = event.touches[0];
          if (!point || !gesture.current) return;
          const delta = point.clientY - gesture.current.y;
          if (Math.abs(delta) > 7) {
            gesture.current.moved = true;
            setPeekId(null);
            if (touchInput) showTouch("active", TRACK_IDLE_MS);
            if (delta > 0 && event.currentTarget.scrollTop < ROW_HEIGHT * 4) loadOlder();
          }
        }}>
        <div className="turn-navigation-ticks" style={{ height: marks.length * ROW_HEIGHT }}>
          <div style={{ top: from * ROW_HEIGHT }}>
            {marks.slice(from, from + count).map((mark, index) => {
              const key = canonicalTurnId(mark);
              return <button type="button" key={key} className="turn-navigation-tick"
                aria-label={mark.question} aria-current={key === activeId}
                aria-expanded={key === peekId} data-major={(marks.length - from - index) % 5 === 0}
                onPointerEnter={event => { if (!touchInput && event.pointerType === "mouse") show(mark); }}
                onFocus={event => {
                  if (event.currentTarget.matches(":focus-visible")) {
                    setEngaged(true);
                    show(mark);
                  }
                }}
                onClick={event => activate(event, mark)}><span /></button>;
            })}
          </div>
        </div>
      </div>
      {loading && (!paged || position.top <= ROW_HEIGHT) && <span className="turn-navigation-status" role="status"
        aria-label="正在准备会话导航"><span className="process-spin" aria-hidden="true" /></span>}
      {error && (!paged || position.top <= ROW_HEIGHT) && <button type="button" className="turn-navigation-status"
        aria-label="重试会话导航" title="重试会话导航" onClick={onLoadOlder}><Icon name="refresh" size={14} /></button>}
    </div>
    {peek && <div className="turn-navigation-card" ref={cardRef}>
      <button type="button" className="turn-navigation-copy" onClick={() => jump(peek)}
        aria-label={`跳到 ${peek.question}`}>
        <strong>{peek.question}</strong><span>{peek.answer}</span>
      </button>
      {onPin && <button type="button" className="turn-navigation-pin" aria-label={pinLabel}
        title={pinLabel} disabled={pinning !== null} aria-pressed={isPinned(peek)}
        onClick={() => {
          setPinning(peekId);
          void onPin(peek).finally(() => setPinning(null));
        }}><Icon name="pin" size={16} /></button>}
    </div>}
  </nav>;
}
