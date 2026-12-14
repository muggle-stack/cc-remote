import {
  useCallback, useEffect, useLayoutEffect, useRef, useState,
  type MouseEvent, type UIEvent,
} from "react";
import { Icon } from "../icons";
import { canonicalTurnId } from "../history-browse";
import type { TurnNavigationMark } from "../turn-navigation";
import "./TurnNavigator.css";

const ROW_HEIGHT = 12;
const MAX_VISIBLE = 50;

export interface TurnNavigatorProps {
  scopeKey: string;
  marks: readonly TurnNavigationMark[];
  hasOlder: boolean;
  loading: boolean;
  error: boolean;
  onLoadOlder: () => void;
  onJump: (mark: TurnNavigationMark) => void;
  onPin?: (mark: TurnNavigationMark) => Promise<void>;
  isPinned: (mark: TurnNavigationMark) => boolean;
  mobileOpen: boolean;
  onClose: () => void;
}

export function TurnNavigator({ marks, hasOlder, loading, error, onLoadOlder, onJump, onPin,
  isPinned, activeId, mobileOpen, onClose }: TurnNavigatorProps & { activeId?: string }) {
  const trackRef = useRef<HTMLDivElement>(null);
  const navRef = useRef<HTMLElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const previous = useRef<{ marks: readonly TurnNavigationMark[]; top: number; height: number } | null>(null);
  const gesture = useRef<{ y: number; top: number; touch: boolean; moved: boolean } | null>(null);
  const hideTimer = useRef<number | null>(null);
  const [position, setPosition] = useState({ top: 0, height: 0 });
  const [engaged, setEngaged] = useState(false);
  const [peekId, setPeekId] = useState<string | null>(null);
  const [pinning, setPinning] = useState<string | null>(null);
  const peekIndex = peekId === null ? -1 : marks.findIndex(mark => canonicalTurnId(mark) === peekId);
  const peek = peekIndex < 0 ? undefined : marks[peekIndex];
  const from = Math.max(0, Math.floor(position.top / ROW_HEIGHT));
  const count = position.height ? Math.ceil(position.height / ROW_HEIGHT) + 1 : 0;
  const older = hasOlder || position.top > 1;
  const newer = marks.length * ROW_HEIGHT - position.height - position.top > 1;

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
    if (!card || !nav || !track) return;
    const y = (peekIndex + 0.5) * ROW_HEIGHT - position.top;
    if (y < 0 || y > position.height) {
      setPeekId(null);
      return;
    }
    const max = Math.max(0, nav.clientHeight - card.offsetHeight);
    const trackTop = track.getBoundingClientRect().top - nav.getBoundingClientRect().top;
    card.style.top = `${Math.max(0, Math.min(max, trackTop + y - card.offsetHeight / 2))}px`;
  }, [peek, peekIndex, mobileOpen, position]);

  useEffect(() => {
    if ((engaged || mobileOpen) && trackRef.current?.clientHeight
        && marks.length < MAX_VISIBLE && hasOlder && !loading && !error) onLoadOlder();
  }, [engaged, mobileOpen, marks.length, hasOlder, loading, error, onLoadOlder, position.height]);

  useEffect(() => {
    if (!peek && !mobileOpen) return;
    const dismiss = (event: PointerEvent) => {
      if (!(event.target instanceof Node) || navRef.current?.contains(event.target)) return;
      setPeekId(null);
      if (mobileOpen) onClose();
    };
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, [peek, mobileOpen, onClose]);

  useEffect(() => {
    if (!mobileOpen) return;
    const frame = window.requestAnimationFrame(() => closeRef.current?.focus({ preventScroll: true }));
    return () => window.cancelAnimationFrame(frame);
  }, [mobileOpen]);

  useEffect(() => () => {
    if (hideTimer.current !== null) window.clearTimeout(hideTimer.current);
  }, []);

  const show = (mark: TurnNavigationMark) => {
    if (hideTimer.current !== null) window.clearTimeout(hideTimer.current);
    hideTimer.current = null;
    setPeekId(canonicalTurnId(mark));
  };
  const jump = (mark: TurnNavigationMark) => {
    setPeekId(null);
    if (mobileOpen) onClose();
    onJump(mark);
  };
  const close = () => {
    setPeekId(null);
    onClose();
  };
  const loadOlder = () => { if (hasOlder && !loading) onLoadOlder(); };
  const scroll = (event: UIEvent<HTMLDivElement>) => {
    const track = event.currentTarget;
    const towardOlder = track.scrollTop < (previous.current?.top ?? 0);
    if (towardOlder && track.scrollTop < ROW_HEIGHT * 4) loadOlder();
    if (gesture.current?.touch && Math.abs(track.scrollTop - gesture.current.top) > 4) {
      gesture.current.moved = true;
      setPeekId(null);
    }
    measure(track);
  };
  const activate = (event: MouseEvent<HTMLButtonElement>, mark: TurnNavigationMark) => {
    const pointer = gesture.current;
    if (event.detail !== 0 && pointer?.moved) return;
    if (event.detail !== 0 && (pointer?.touch || mobileOpen)) show(mark);
    else jump(mark);
  };

  if (!marks.length) return null;
  const pinLabel = peek && isPinned(peek) ? "取消置顶这轮问答" : "置顶这轮问答";
  return <nav ref={navRef} className="turn-navigation" aria-label="会话导航"
    data-mobile-open={mobileOpen} data-lock-horizontal-swipe
    onPointerEnter={event => {
      if (event.pointerType === "mouse") setEngaged(true);
      if (hideTimer.current !== null) window.clearTimeout(hideTimer.current);
    }}
    onPointerLeave={event => {
      if (event.pointerType !== "mouse") return;
      if (hideTimer.current !== null) window.clearTimeout(hideTimer.current);
      hideTimer.current = window.setTimeout(() => setPeekId(null), 140);
    }}
    onKeyDown={event => {
      if (event.key !== "Escape") return;
      if (peek) setPeekId(null);
      else if (mobileOpen) close();
    }}>
    {mobileOpen && <button ref={closeRef} type="button" className="turn-navigation-close"
      aria-label="收起会话导航" onClick={close}><Icon name="close" size={16} /></button>}
    <div className="turn-navigation-strip" data-older={older} data-newer={newer}
      style={{ height: Math.min(MAX_VISIBLE, marks.length) * ROW_HEIGHT - 1 }}>
      <div className="turn-navigation-track" ref={trackRef} onScroll={scroll}
        onWheel={event => { if (event.deltaY < 0 && event.currentTarget.scrollTop < ROW_HEIGHT * 4) loadOlder(); }}
        onPointerDown={event => {
          gesture.current = { y: event.clientY, top: event.currentTarget.scrollTop,
            touch: event.pointerType === "touch", moved: false };
          setEngaged(true);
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
                onPointerEnter={event => { if (event.pointerType === "mouse") show(mark); }}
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
      {loading && position.top <= ROW_HEIGHT && <span className="turn-navigation-status" role="status"
        aria-label="正在加载更早的历史"><span className="process-spin" aria-hidden="true" /></span>}
      {error && position.top <= ROW_HEIGHT && <button type="button" className="turn-navigation-status"
        aria-label="重试加载更早的历史" title="重试加载更早的历史" onClick={loadOlder}><Icon name="refresh" size={14} /></button>}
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
