import { useEffect } from "react";

export function isIOS(): boolean {
  return typeof navigator !== "undefined" && (/iPad|iPhone|iPod/.test(navigator.userAgent)
    || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1));
}

type ViewportListener = () => void;

export type MobileViewportEvent =
  | "viewport-resize"
  | "viewport-scroll"
  | "window-resize"
  | "orientation-change"
  | "page-show"
  | "focus-in"
  | "focus-out";

export interface ViewportReading {
  height: number;
  layoutHeight: number;
  offsetTop: number;
  scale: number;
}

/** Browser operations are injected so the iOS settling behavior is unit-testable. */
export interface MobileViewportBindings {
  readViewport(): ViewportReading;
  setCssProperty(name: string, value: string): void;
  clearCssProperty(name: string): void;
  setRootAttribute(name: string, value: string): void;
  clearRootAttribute(name: string): void;
  listen(event: MobileViewportEvent, listener: ViewportListener): () => void;
  requestFrame(listener: ViewportListener): number;
  cancelFrame(id: number): void;
  setDelay(listener: ViewportListener, delayMs: number): number;
  clearDelay(id: number): void;
  isEditableFocused(): boolean;
  syncChatKeyboard?(visible: boolean): void;
  resetLayoutScroll(): void;
}

const APP_HEIGHT = "--app-height";
const APP_OFFSET_TOP = "--app-offset-top";
const KEYBOARD_INSET = "--keyboard-inset";
const SHORT_VIEWPORT_ATTRIBUTE = "data-short-viewport";
const SHORT_VIEWPORT_MAX_HEIGHT = 720;
const KEYBOARD_OPEN_MIN_INSET = 80;
const SETTLE_DELAYS_MS = [80, 260] as const;

function finitePositive(value: number, fallback: number): number {
  return Number.isFinite(value) && value > 0 ? value : fallback;
}

function px(value: number): string {
  return `${Math.round(value * 100) / 100}px`;
}

/**
 * Keep the app shell aligned with the visual viewport while a mobile keyboard
 * animates. Focus-out/orientation events get two delayed reads because iOS can
 * report the keyboard-sized viewport for a short time after the first resize.
 */
export function createMobileViewportSync(bindings: MobileViewportBindings): () => void {
  let stopped = false;
  let frameId: number | null = null;
  const delayIds = new Set<number>();

  const clearSettleDelays = () => {
    for (const id of delayIds) bindings.clearDelay(id);
    delayIds.clear();
  };

  const apply = () => {
    if (stopped) return;
    const reading = bindings.readViewport();
    const layoutHeight = finitePositive(reading.layoutHeight, reading.height);
    const height = finitePositive(reading.height, layoutHeight);
    const offsetTop = Number.isFinite(reading.offsetTop)
      ? Math.max(0, reading.offsetTop)
      : 0;
    const scale = finitePositive(reading.scale, 1);

    // A pinched page also has a shorter visual viewport; do not mistake that
    // user-controlled zoom for an on-screen keyboard.
    const keyboardInset = scale <= 1.01
      ? Math.max(0, layoutHeight - height - offsetTop)
      : 0;
    bindings.setCssProperty(APP_HEIGHT, px(height));
    bindings.setCssProperty(APP_OFFSET_TOP, px(scale <= 1.01 ? offsetTop : 0));
    bindings.setCssProperty(KEYBOARD_INSET, px(keyboardInset));
    // A focus pan can consume the apparent bottom inset without closing
    // the keyboard. Use the full height loss for the standalone chat guard.
    bindings.syncChatKeyboard?.(scale <= 1.01 && layoutHeight - height >= KEYBOARD_OPEN_MIN_INSET);
    // A browser toolbar or pinch zoom can also shorten visualViewport. Only
    // expose the keyboard state when a real editor owns focus and the inset is
    // large enough to be an input method. Auxiliary controls can then yield
    // without disappearing on ordinary mobile viewport chrome changes.
    bindings.setRootAttribute(
      SHORT_VIEWPORT_ATTRIBUTE,
      keyboardInset >= KEYBOARD_OPEN_MIN_INSET && bindings.isEditableFocused()
        ? "ime"
        : (scale <= 1.01 ? height : layoutHeight) <= SHORT_VIEWPORT_MAX_HEIGHT
        ? "true"
        : "false",
    );
  };

  const schedule = () => {
    if (stopped) return;
    if (frameId !== null) bindings.cancelFrame(frameId);
    frameId = bindings.requestFrame(() => {
      frameId = null;
      apply();
    });
  };

  const settle = () => {
    clearSettleDelays();
    schedule();
    for (const delay of SETTLE_DELAYS_MS) {
      const id = bindings.setDelay(() => {
        delayIds.delete(id);
        if (stopped) return;
        const reading = bindings.readViewport();
        if (!bindings.isEditableFocused() && reading.scale <= 1.01) {
          // The document itself is not meant to scroll; chat panes own their
          // scroll positions. This clears Safari's residual focus pan without
          // disturbing deliberate pinch zoom.
          bindings.resetLayoutScroll();
        }
        schedule();
      }, delay);
      delayIds.add(id);
    }
  };

  const unsubscribers = [
    bindings.listen("viewport-resize", schedule),
    bindings.listen("viewport-scroll", schedule),
    bindings.listen("window-resize", schedule),
    bindings.listen("orientation-change", settle),
    bindings.listen("page-show", settle),
    bindings.listen("focus-in", schedule),
    bindings.listen("focus-out", settle),
  ];

  apply();

  return () => {
    stopped = true;
    for (const unsubscribe of unsubscribers) unsubscribe();
    if (frameId !== null) bindings.cancelFrame(frameId);
    clearSettleDelays();
    bindings.syncChatKeyboard?.(false);
    bindings.clearCssProperty(APP_HEIGHT);
    bindings.clearCssProperty(APP_OFFSET_TOP);
    bindings.clearCssProperty(KEYBOARD_INSET);
    bindings.clearRootAttribute(SHORT_VIEWPORT_ATTRIBUTE);
  };
}

function isEditableElement(element: Element | null): boolean {
  return !!element?.matches(
    'textarea:not([disabled]), select:not([disabled]), input:not([type="button"]):not([type="submit"]):not([type="reset"]):not([type="checkbox"]):not([type="radio"]):not([type="file"]):not([type="hidden"]):not([disabled]), [contenteditable="true"]',
  );
}

// WebKit can pan the entire page when a swipe starts at a scroll boundary
// with the keyboard up (webkit.org/b/332417). Cancel only an outward swipe.
// Leave the thread's own touch handlers, native momentum and pinch zoom alone.
function containChatEdges(): () => void {
  const controller = new AbortController();
  const { signal } = controller;
  let start: { thread: HTMLElement; x: number; y: number; id: number } | undefined;
  const reset = () => { start = undefined; };
  document.addEventListener("touchend", reset, { passive: true, signal });
  document.addEventListener("touchcancel", reset, { passive: true, signal });
  document.addEventListener("touchstart", event => {
    reset();
    if (event.touches.length !== 1 || !(event.target instanceof Element)) return;
    const thread = event.target.closest<HTMLElement>(".thread");
    if (!thread || event.target.closest("input,textarea,[contenteditable=true]")
        || window.getSelection()?.isCollapsed === false) return;
    const touch = event.touches[0];
    start = { thread, x: touch.clientX, y: touch.clientY, id: touch.identifier };
  }, { passive: true, signal });
  document.addEventListener("touchmove", event => {
    if (!start || !event.cancelable || event.defaultPrevented || event.touches.length !== 1) return;
    const touch = event.touches[0];
    const dy = touch.clientY - start.y;
    const dx = touch.clientX - start.x;
    start.x = touch.clientX;
    start.y = touch.clientY;
    if (touch.identifier !== start.id || Math.abs(dy) <= Math.abs(dx)) return;
    // Check the thread first. At its boundary an inner code block or tool
    // result may still be able to scroll in the requested direction.
    const canScroll = (el: Element) => dy > 0
      ? el.scrollTop > 0 : el.scrollHeight - el.clientHeight - el.scrollTop > 0.5;
    if (canScroll(start.thread)) return;
    for (let el = event.target instanceof Element ? event.target : null;
      el && el !== start.thread; el = el.parentElement) {
      if (canScroll(el) && /auto|scroll/.test(getComputedStyle(el).overflowY)) return;
    }
    event.preventDefault();
  }, { passive: false, signal });
  return () => controller.abort();
}

function browserBindings(): MobileViewportBindings {
  const iosStandalone = isIOS() && ((navigator as Navigator & { standalone?: boolean }).standalone
    || window.matchMedia("(display-mode: standalone)").matches);
  let releaseEdges: (() => void) | undefined;
  return {
    syncChatKeyboard: iosStandalone ? visible => {
      const active = visible && !!document.activeElement?.matches(".composer textarea[data-chat-composer]");
      if (active === !!releaseEdges) return;
      document.documentElement.toggleAttribute("data-ios-chat-ime", active);
      releaseEdges?.();
      releaseEdges = active ? containChatEdges() : undefined;
    } : undefined,
    readViewport: () => {
      const viewport = window.visualViewport;
      const layoutHeight = Math.max(window.innerHeight, document.documentElement.clientHeight);
      return {
        height: viewport?.height ?? layoutHeight,
        layoutHeight,
        offsetTop: viewport?.offsetTop ?? 0,
        scale: viewport?.scale ?? 1,
      };
    },
    setCssProperty: (name, value) => document.documentElement.style.setProperty(name, value),
    clearCssProperty: (name) => document.documentElement.style.removeProperty(name),
    setRootAttribute: (name, value) => document.documentElement.setAttribute(name, value),
    clearRootAttribute: (name) => document.documentElement.removeAttribute(name),
    listen: (event, listener) => {
      let target: EventTarget = window;
      let eventName: string = event;
      if (event === "viewport-resize" || event === "viewport-scroll") {
        if (!window.visualViewport) return () => {};
        target = window.visualViewport;
        eventName = event === "viewport-resize" ? "resize" : "scroll";
      } else if (event === "window-resize") {
        eventName = "resize";
      } else if (event === "orientation-change") {
        eventName = "orientationchange";
      } else if (event === "page-show") {
        eventName = "pageshow";
      } else {
        target = document;
        eventName = event === "focus-in" ? "focusin" : "focusout";
      }
      target.addEventListener(eventName, listener, { passive: true });
      return () => target.removeEventListener(eventName, listener);
    },
    requestFrame: (listener) => window.requestAnimationFrame(listener),
    cancelFrame: (id) => window.cancelAnimationFrame(id),
    setDelay: (listener, delayMs) => window.setTimeout(listener, delayMs),
    clearDelay: (id) => window.clearTimeout(id),
    isEditableFocused: () => isEditableElement(document.activeElement),
    resetLayoutScroll: () => {
      // Focus can leave a drawer toggle too, without any keyboard pan. Avoid
      // issuing delayed programmatic scrolls while a nested pane is coasting
      // when the document is already at its intended position.
      if (window.scrollX !== 0 || window.scrollY !== 0) window.scrollTo(0, 0);
    },
  };
}

/** Install visual-viewport synchronization for the lifetime of the React app. */
export function useMobileViewport(): void {
  useEffect(() => createMobileViewportSync(browserBindings()), []);
}
