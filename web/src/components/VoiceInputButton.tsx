import { useEffectEvent, useLayoutEffect, useRef, useSyncExternalStore } from "react";
import { Icon } from "../icons";
import type { VoiceInputGesture, VoiceInputStage } from "../use-voice-input";

const COARSE_POINTER = "(pointer: coarse)";
const APPEND_HOLD_MS = 350;

type TapAction = {
  label: string;
  title?: string;
  icon: "send" | "stop";
  className: string;
  prepare: () => void;
  run: () => void;
};

type Press = {
  id: number;
  timer?: number;
  icon?: TapAction["icon"];
  downAt: number;
  held: boolean;
};

function subscribeToPointer(callback: () => void) {
  const query = window.matchMedia(COARSE_POINTER);
  query.addEventListener("change", callback);
  return () => query.removeEventListener("change", callback);
}

function useHoldGesture() {
  return useSyncExternalStore(
    subscribeToPointer,
    () => navigator.userAgent.includes("cc-remote-harmony/") || window.matchMedia(COARSE_POINTER).matches,
    () => false,
  );
}

export function VoiceInputStatus({ stage }: { stage: VoiceInputStage }) {
  if (stage === "idle") return null;
  const text = stage === "starting" ? "正在打开麦克风"
    : stage === "recording" ? "正在录音" : "正在完成语音转写";
  return <div className="composer-notice voice-input-status" role="status" data-stage={stage}>{text}</div>;
}

export function VoiceInputButton({ stage, start, release, cancel, disabled, tap, onInterrupted }: {
  stage: VoiceInputStage;
  start: (gesture: VoiceInputGesture) => void;
  release: () => void;
  cancel: () => void;
  disabled?: boolean;
  tap?: TapAction;
  onInterrupted?: (message: string) => void;
}) {
  const pointer = useRef<Press | null>(null);
  const consumed = useRef(false);
  const hold = useHoldGesture();
  const active = stage === "starting" || stage === "recording";
  const finishing = stage === "finishing";
  const action = stage === "idle" ? tap : undefined;
  const label = action ? action.label : finishing ? "正在完成语音转写"
    : hold ? "按住说话"
      : active ? "停止语音转写" : "开始语音转写";
  // A retained panel can become hidden or switch drafts before pointerup.
  useLayoutEffect(() => {
    const reset = () => {
      if (!pointer.current) return;
      window.clearTimeout(pointer.current.timer);
      pointer.current = null;
      consumed.current = true;
      cancel();
    };
    const hide = () => { if (document.hidden) reset(); };
    if (disabled) reset();
    document.addEventListener("visibilitychange", hide);
    return () => {
      document.removeEventListener("visibilitychange", hide);
      reset();
    };
  }, [cancel, disabled]);
  const abort = (event: { pointerId: number }) => {
    if (pointer.current?.id !== event.pointerId) return;
    const opening = pointer.current.held && stage === "starting";
    window.clearTimeout(pointer.current.timer);
    pointer.current = null;
    consumed.current = true;
    cancel();
    // The system permission prompt can take capture away. Never record
    // after losing the press, even if permission is subsequently granted.
    if (opening && !document.hidden) onInterrupted?.("录音已取消，若刚允许麦克风访问，请重新按住说话。");
  };
  // WebKit can lose a pending capture before delivering gotpointercapture
  // and omit lostpointercapture. A release outside must still cancel.
  const missedRelease = useEffectEvent(abort);
  useLayoutEffect(() => {
    if (!active || !pointer.current) return;
    // A release on the button is consumed by React before it reaches window.
    window.addEventListener("pointerup", missedRelease);
    window.addEventListener("pointercancel", missedRelease);
    return () => {
      window.removeEventListener("pointerup", missedRelease);
      window.removeEventListener("pointercancel", missedRelease);
    };
  }, [active]);
  return <button
    type="button"
    className={action?.className ?? ("sendbtn voice-input" + (stage === "recording" ? " voice-input-held" : ""))}
    aria-label={label}
    title={action ? (action.title ?? label) + "，长按追加语音" : label}
    aria-description={action ? "长按追加语音，松开后可编辑" : undefined}
    aria-busy={finishing || disabled || undefined}
    disabled={disabled}
    onPointerDown={(event) => {
      if (event.button !== 0 || pointer.current || !event.isPrimary) return;
      // A final result may turn this button back into Send before pointerup.
      consumed.current = finishing;
      if (finishing) return;
      if (!action && !hold) return;
      event.preventDefault();
      if (active) return;
      const button = event.currentTarget;
      button.setPointerCapture(event.pointerId);
      const press: Press = {
        id: event.pointerId, icon: action?.icon, downAt: event.timeStamp, held: !action,
      };
      pointer.current = press;
      consumed.current = true;
      if (action) {
        action.prepare();
        // Ordinary sends never open an AudioContext or request mic access.
        press.timer = window.setTimeout(() => {
          if (pointer.current !== press) return;
          // Capture may be released before gotpointercapture is delivered.
          if (!button.hasPointerCapture(press.id) || button.disabled || document.hidden) {
            pointer.current = null;
            return;
          }
          press.held = true;
          start("held");
        }, APPEND_HOLD_MS);
      } else start("hold");
    }}
    onPointerUp={(event) => {
      const press = pointer.current;
      if (press?.id !== event.pointerId) return;
      window.clearTimeout(press.timer);
      pointer.current = null;
      event.preventDefault();
      if (press.held) {
        release();
      } else if (action && action.icon === press.icon && event.timeStamp - press.downAt < APPEND_HOLD_MS) {
        const box = event.currentTarget.getBoundingClientRect();
        // WebKit may omit click after a captured touch. Consume it if delivered.
        if (event.clientX >= box.left && event.clientX <= box.right
          && event.clientY >= box.top && event.clientY <= box.bottom) action.run();
      }
    }}
    onLostPointerCapture={abort}
    onPointerCancel={abort}
    onKeyDown={(event) => {
      if (event.key !== " " && event.key !== "Enter") return;
      if (action) {
        if (event.repeat || pointer.current) event.preventDefault();
        else consumed.current = false;
        return;
      }
      if (hold || event.repeat) event.preventDefault();
      if (hold && !event.repeat && !finishing) start("hold");
    }}
    onKeyUp={(event) => {
      if (action || !hold || (event.key !== " " && event.key !== "Enter")) return;
      event.preventDefault();
      release();
    }}
    onBlur={() => { if (hold && pointer.current === null && !finishing) cancel(); }}
    onContextMenu={(event) => { if (hold || tap) event.preventDefault(); }}
    onClick={() => {
      if (pointer.current) return;
      if (consumed.current) { consumed.current = false; return; }
      if (action) { action.run(); return; }
      if (hold || finishing) return;
      if (active) release();
      else start("toggle");
    }}
  >
    <Icon name={action?.icon === "stop" || (active && !hold) ? "stop" : "waveform"} size={19} />
  </button>;
}
