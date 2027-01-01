import {
  useCallback, useContext, useEffect, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState,
  type MouseEvent, type Ref, type UIEvent,
} from "react";
import { Icon } from "../icons";
import { navigationEffect, usesDragPreview } from "../appearance";
import { canonicalTurnId } from "../history-browse";
import { ProcessAppearance } from "../process-appearance";
import { PanelVisible } from "../right-panel-presentation";
import type { TurnNavigationMark } from "../turn-navigation";
import { ROW_HEIGHT, startTurnDrag } from "../turn-navigation-drag";
import { turnTickStyle } from "../turn-navigation-effect";
import { useTouchRail } from "../use-turn-navigation";
import "./TurnNavigator.css";

export { TOUCH_RAIL } from "../use-turn-navigation";
const MAX_VISIBLE = 50;
const SCROLL_HINT_IDLE_MS = 720;
const TRACK_IDLE_MS = 1400;
type TouchPhase = "hidden" | "hint" | "active";

export interface TurnNavigatorHandle {
  showScrollHint: () => void;
}

export interface TurnNavigatorProps {
  scopeKey: string;
  label?: string;
  marks: readonly TurnNavigationMark[];
  onJump: (mark: TurnNavigationMark) => void;
  onPin?: (mark: TurnNavigationMark) => Promise<void>;
  isPinned?: (mark: TurnNavigationMark) => boolean;
}

export function TurnNavigator({ marks, onJump, onPin, label = "会话导航",
  isPinned, activeId, ref }: TurnNavigatorProps & {
    activeId?: string;
    ref?: Ref<TurnNavigatorHandle>;
  }) {
  const trackRef = useRef<HTMLDivElement>(null);
  const navRef = useRef<HTMLElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  const previous = useRef<{ marks: readonly TurnNavigationMark[]; top: number; height: number } | null>(null);
  const gesture = useRef<{ y: number; touch: boolean; moved: boolean } | null>(null);
  const hideTimer = useRef<number | null>(null);
  const touchLease = useRef<{ phase: TouchPhase; expiresAt: number; timer: number | null }>({
    phase: "hidden", expiresAt: 0, timer: null,
  });
  const touchInput = useTouchRail();
  const visible = useContext(PanelVisible);
  const { preferences } = useContext(ProcessAppearance);
  const effect = navigationEffect(preferences);
  // A swipe can reveal the rail before the archive arrives. Loading its
  // first marks must not look like a gesture change and clear that hint.
  const dragEnabled = usesDragPreview(preferences) && touchInput && visible;
  const drag = useRef<ReturnType<typeof startTurnDrag>>(null);
  const [dragOffset, setDragOffset] = useState<number | null>(null);
  const [touchPhase, setTouchPhase] = useState<TouchPhase>("hidden");
  const [position, setPosition] = useState({ top: 0, height: 0 });
  const [peekId, setPeekId] = useState<string | null>(null);
  const [pinning, setPinning] = useState<string | null>(null);
  const peekIndex = useMemo(() => peekId === null ? -1 : marks.findIndex(mark => canonicalTurnId(mark) === peekId),
    [marks, peekId]);
  const peek = peekIndex < 0 ? undefined : marks[peekIndex];
  const centre = peekIndex + (effect === "plain" ? 0 : dragOffset ?? 0);
  const touchVisibility = touchInput ? (peek ? "active" : touchPhase) : undefined;
  const touchHidden = touchVisibility === "hidden";
  const from = Math.max(0, Math.floor(position.top / ROW_HEIGHT));
  const count = position.height ? Math.ceil(position.height / ROW_HEIGHT) + 1 : 0;
  const older = position.top > 1;
  const newer = marks.length * ROW_HEIGHT - position.height - position.top > 1;

  const changeTouchPhase = useCallback((phase: TouchPhase) => {
    if (touchLease.current.phase === phase) return;
    touchLease.current.phase = phase;
    setTouchPhase(phase);
  }, []);
  const stopDrag = useCallback(() => {
    const current = drag.current;
    if (!current) return;
    drag.current = null;
    current.stop();
    setDragOffset(null);
  }, []);
  const hideTouch = useCallback(() => {
    stopDrag();
    const lease = touchLease.current;
    if (lease.timer !== null) window.clearTimeout(lease.timer);
    lease.timer = null;
    changeTouchPhase("hidden");
  }, [changeTouchPhase, stopDrag]);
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
      if (touchInput && !peek && touchLease.current.phase !== "active") {
        showTouch("hint", SCROLL_HINT_IDLE_MS);
      }
    },
  }));

  useLayoutEffect(() => {
    hideTouch();
    setPeekId(null);
    if (!dragEnabled) return;
    const cancel = () => {
      if (!drag.current) return;
      hideTouch();
      setPeekId(null);
    };
    window.addEventListener("blur", cancel);
    document.addEventListener("visibilitychange", cancel);
    return () => {
      stopDrag();
      window.removeEventListener("blur", cancel);
      document.removeEventListener("visibilitychange", cancel);
    };
  }, [touchInput, dragEnabled, hideTouch, stopDrag]);

  const measure = useCallback((track: HTMLDivElement) => {
    const next = { top: track.scrollTop, height: track.clientHeight };
    previous.current = { marks, ...next };
    setPosition(current => current.top === next.top && current.height === next.height ? current : next);
  }, [marks]);

  useLayoutEffect(() => {
    const track = trackRef.current;
    if (!track) {
      if (drag.current) { hideTouch(); setPeekId(null); }
      return;
    }
    const prior = previous.current;
    if (!prior || prior.marks !== marks) {
      if (!prior || prior.height === 0 || (!drag.current && prior.marks.length * ROW_HEIGHT - prior.height - prior.top <= 1)) {
        track.scrollTop = track.scrollHeight;
      } else {
        const first = Math.floor(prior.top / ROW_HEIGHT);
        const anchor = prior.marks[first];
        const next = anchor ? marks.findIndex(mark => canonicalTurnId(mark) === canonicalTurnId(anchor)) : -1;
        if (next >= 0) track.scrollTop = next * ROW_HEIGHT + prior.top % ROW_HEIGHT;
      }
    }
    measure(track);
    drag.current?.sample();
    const observer = new ResizeObserver(() => {
      if (track.clientHeight && !previous.current?.height) track.scrollTop = track.scrollHeight;
      measure(track);
    });
    observer.observe(track);
    return () => observer.disconnect();
  }, [marks, measure, hideTouch]);

  useLayoutEffect(() => {
    const card = cardRef.current;
    const nav = navRef.current;
    const track = trackRef.current;
    if (!card || !nav || !track || !position.height) return;
    // Prepending older ticks can move the track in the layout effect above,
    // before the new position state commits. Use the live rail geometry here.
    const y = drag.current?.y ?? (peekIndex + 0.5) * ROW_HEIGHT - track.scrollTop;
    if (!drag.current && (y < 0 || y > track.clientHeight)) {
      setPeekId(null);
      return;
    }
    const max = Math.max(0, nav.clientHeight - card.offsetHeight);
    const trackTop = track.getBoundingClientRect().top - nav.getBoundingClientRect().top;
    card.style.top = `${Math.max(0, Math.min(max, trackTop + y - card.offsetHeight / 2))}px`;
  }, [peek, peekIndex, position, touchVisibility, dragOffset]);

  useEffect(() => {
    if (!peek && touchVisibility !== "active") return;
    const dismiss = (event: PointerEvent) => {
      if (!(event.target instanceof Node) || navRef.current?.contains(event.target)) return;
      setPeekId(null);
      hideTouch();
    };
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, [peek, hideTouch, touchVisibility]);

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
    onJump(mark);
  };
  const scroll = (event: UIEvent<HTMLDivElement>) => {
    if (touchInput && touchLease.current.phase === "active") showTouch("active", TRACK_IDLE_MS);
    measure(event.currentTarget);
  };
  const activate = (event: MouseEvent<HTMLButtonElement>, mark: TurnNavigationMark) => {
    const pointer = gesture.current;
    if (event.detail !== 0 && pointer?.moved) return;
    if (event.detail !== 0 && (pointer?.touch || touchInput)) show(mark);
    else jump(mark);
  };

  if (!marks.length) return null;
  const pinned = !!peek && !!isPinned?.(peek);
  const pinLabel = pinned ? "取消置顶这轮问答" : "置顶这轮问答";
  return <nav ref={navRef} className="turn-navigation" aria-label={label}
    data-touch-phase={touchVisibility}
    data-drag-preview={dragEnabled || undefined}
    data-tick-effect={touchInput ? effect : undefined}
    data-dragging={dragOffset !== null || undefined}
    aria-hidden={touchHidden || undefined} inert={touchHidden} data-lock-horizontal-swipe
    onPointerEnter={() => {
      if (hideTimer.current !== null) window.clearTimeout(hideTimer.current);
    }}
    onPointerLeave={event => {
      if (touchInput || event.pointerType !== "mouse") return;
      if (hideTimer.current !== null) window.clearTimeout(hideTimer.current);
      hideTimer.current = window.setTimeout(() => setPeekId(null), 140);
    }}
    onKeyDown={event => {
      if (event.key !== "Escape") return;
      if (peek) { stopDrag(); setPeekId(null); }
      else if (touchInput && !touchHidden) hideTouch();
      else return;
      event.preventDefault();
      event.stopPropagation();
    }}>
    <div className="turn-navigation-strip" data-older={older} data-newer={newer}
      style={{ height: Math.min(MAX_VISIBLE, marks.length) * ROW_HEIGHT - 1 }}>
      <div className="turn-navigation-track" ref={trackRef} onScroll={scroll}
        onPointerDown={event => {
          if (drag.current || (dragEnabled && !event.isPrimary)) return;
          gesture.current = { y: event.clientY, touch: event.pointerType === "touch", moved: false };
          if (touchInput) showTouch("active", TRACK_IDLE_MS);
          if (!dragEnabled || !gesture.current.touch) return;
          event.preventDefault();
          const smooth = effect !== "plain" && !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
          drag.current = startTurnDrag(event.currentTarget, event.pointerId, event.clientY, (index, offset) => {
            const mark = previous.current?.marks[index];
            if (!mark) return;
            setPeekId(canonicalTurnId(mark));
            if (smooth) setDragOffset(offset);
          });
          // Ignore the compatibility click only if capture succeeded.
          gesture.current.moved = !!drag.current;
        }}
        onPointerMove={event => {
          if (event.pointerId === drag.current?.pointerId) drag.current.move(event.clientY);
        }}
        onPointerUp={event => {
          if (event.pointerId !== drag.current?.pointerId) return;
          drag.current.move(event.clientY);
          stopDrag();
        }}
        onLostPointerCapture={event => {
          if (event.pointerId === drag.current?.pointerId && !event.currentTarget.hasPointerCapture(event.pointerId)) {
            hideTouch();
            setPeekId(null);
          }
        }}
        onPointerCancel={event => {
          if (drag.current && event.pointerId !== drag.current.pointerId) return;
          if (drag.current) hideTouch();
          if (gesture.current) gesture.current.moved = true;
          setPeekId(null);
        }}
        onTouchMove={event => {
          if (dragEnabled) return;
          const point = event.touches[0];
          if (!point || !gesture.current) return;
          const delta = point.clientY - gesture.current.y;
          if (Math.abs(delta) > 7) {
            gesture.current.moved = true;
            setPeekId(null);
            if (touchInput) showTouch("active", TRACK_IDLE_MS);
          }
        }}>
        <div className="turn-navigation-ticks" style={{ height: marks.length * ROW_HEIGHT }}>
          <div style={{ top: from * ROW_HEIGHT }}>
            {marks.slice(from, from + count).map((mark, index) => {
              const key = canonicalTurnId(mark);
              const major = (marks.length - from - index) % 5 === 0;
              const tick = touchInput && peek
                ? turnTickStyle(effect, Math.abs(from + index - centre), major)
                : undefined;
              return <button type="button" key={key} className="turn-navigation-tick"
                aria-label={mark.question} aria-current={key === activeId}
                aria-expanded={key === peekId} data-major={major}
                onPointerMove={event => { if (!touchInput && event.pointerType === "mouse") show(mark); }}
                onFocus={event => { if (event.currentTarget.matches(":focus-visible")) show(mark); }}
                onClick={event => activate(event, mark)}><span style={tick} /></button>;
            })}
          </div>
        </div>
      </div>
    </div>
    {peek && <div className="turn-navigation-card" ref={cardRef}>
      <button type="button" className="turn-navigation-copy" onClick={() => jump(peek)}
        aria-label={`跳到 ${peek.question}`}>
        {dragEnabled && <small>第 {peekIndex + 1} 轮 / {marks.length} <b>查看原文</b></small>}
        <strong>{peek.question}</strong><span>{peek.answer}</span>
      </button>
      {onPin && <button type="button" className="turn-navigation-pin" aria-label={pinLabel}
        title={pinLabel} disabled={pinning !== null} aria-pressed={pinned}
        onClick={() => {
          setPinning(peekId);
          void onPin(peek).finally(() => setPinning(null));
        }}><Icon name="pin" size={16} /></button>}
    </div>}
  </nav>;
}
