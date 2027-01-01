import { useCallback, useLayoutEffect, useRef, useState, type PointerEvent, type RefObject } from "react";

const PREVIEW = "cc-header-hover";
const temporary = (mode: string | null) => mode === "hover" || mode === "click";

// The keydown that dismisses a preview can reach the app before React commits.
export function hasOtherOverlay(owner: Element | null) {
  const overlays = document.querySelectorAll(
    '[role="dialog"], [aria-modal="true"], dialog[open], [role="menu"]:not([data-header-preview])',
  );
  return [...overlays].some(node => node !== owner && !node.closest("[inert]") && node.getClientRects().length);
}

// Only the temporary pointer menus share a lifetime. Clicked dialogs and
// keyboard menus keep their own focus management and dismissal rules.
export function useHeaderMenu<T extends string = never>(trigger: RefObject<HTMLButtonElement | null>) {
  const [mode, set] = useState<T | "hover" | null>(null);
  // A move can cross several triggers and leave them before React renders.
  const active = useRef<typeof mode>(null);
  const mouse = useRef<{ x: number; y: number } | null>(null);
  const dismissed = useRef(false);
  const timer = useRef<number | undefined>(undefined);
  const cancelHover = useCallback(() => window.clearTimeout(timer.current), []);
  const setMode = useCallback((next: T | "hover" | null) => {
    cancelHover();
    if (next === null && active.current && mouse.current && trigger.current) {
      // The settings scrim covers its button. Check the actual pointer
      // position so closing over the menu itself never blocks a fresh visit.
      const { x, y } = mouse.current;
      const rect = trigger.current.getBoundingClientRect();
      dismissed.current = x >= rect.left && x < rect.right && y >= rect.top && y < rect.bottom;
    }
    active.current = next;
    set(next);
  }, [cancelHover, trigger]);

  useLayoutEffect(() => {
    const dismiss = () => {
      if (temporary(active.current)) setMode(null);
    };
    const beforePreview = (event: Event) => {
      // Don't cover an explicit dialog or a menu being used by keyboard.
      if (active.current && !temporary(active.current)) event.preventDefault();
      else dismiss();
    };
    const onKey = (event: KeyboardEvent) => {
      if (active.current !== "hover" || event.isComposing || event.keyCode === 229
          || ["Shift", "Control", "Alt", "Meta"].includes(event.key)) return;
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
      }
      setMode(null);
    };
    window.addEventListener("blur", dismiss);
    window.addEventListener(PREVIEW, beforePreview);
    window.addEventListener("keydown", onKey, true);
    window.addEventListener("resize", dismiss);
    return () => {
      cancelHover();
      window.removeEventListener("blur", dismiss);
      window.removeEventListener(PREVIEW, beforePreview);
      window.removeEventListener("keydown", onKey, true);
      window.removeEventListener("resize", dismiss);
    };
  }, [setMode, cancelHover]);

  const hover = {
    onPointerEnter(event: PointerEvent) {
      if (event.pointerType !== "mouse") return;
      mouse.current = { x: event.clientX, y: event.clientY };
      cancelHover();
    },
    onPointerMove(event: PointerEvent) {
      if (event.pointerType !== "mouse") return;
      mouse.current = { x: event.clientX, y: event.clientY };
      // A drawer opening under a stationary pointer also fires pointerenter.
      // Open on the first actual mouse movement, without a dwell timer.
      if (active.current || dismissed.current || event.buttons || !matchMedia("(any-hover: hover)").matches) return;
      if (window.dispatchEvent(new Event(PREVIEW, { cancelable: true }))) setMode("hover");
    },
    onPointerLeave(event: PointerEvent) {
      if (event.pointerType !== "mouse") return;
      mouse.current = null;
      dismissed.current = false;
      cancelHover();
      if (temporary(active.current)) timer.current = window.setTimeout(() => setMode(null), 160);
    },
  };
  return { mode, setMode, hover, cancelHover };
}
