import { createContext, useCallback, useLayoutEffect, useRef } from "react";
import {
  desktopPanelWidths, SIDEBAR_MAX_WIDTH, SIDEBAR_MIN_WIDTH,
  type PanelSide, type PanelWidths,
} from "./responsive-layout";

const keys = {
  sidebar: "cc_remote_session_sidebar_width",
  right: "cc_remote_artifact_panel_width",
};

function readWidth(side: PanelSide) {
  try {
    const width = Number(localStorage.getItem(keys[side]));
    if (!Number.isFinite(width) || width <= 0) return;
    if (side === "sidebar" && (width < SIDEBAR_MIN_WIDTH || width > SIDEBAR_MAX_WIDTH)) return;
    return width;
  } catch { /* Storage is optional. */ }
}

// No argument restores the saved layout after cancellation. A null width
// explicitly clears a preference, even if the viewport is constraining it.
type SetWidth = (side?: PanelSide, width?: number | null, persist?: boolean) => void;
export const PanelWidthContext = createContext<SetWidth>(() => {});

export function usePanelWidthPreference(bothOpen: boolean) {
  const shell = useRef<HTMLDivElement>(null);
  const preferred = useRef<PanelWidths>({});

  // Only the shell's dimensions change during a drag. The history, composer,
  // and streaming conversation don't need a React render per pointer event.
  const setWidth = useCallback<SetWidth>((side, width, persist = false) => {
    const element = shell.current;
    if (!element) return;
    const viewport = window.innerWidth;
    if (viewport < 980) {
      // Leave the mobile drawer and its swipe transforms entirely to CSS.
      element.style.removeProperty("--sidebar-w");
      element.style.removeProperty("--panel-w");
      return;
    }
    const saved = preferred.current;
    const requested = side && width !== undefined ? { ...saved, [side]: width ?? undefined } : saved;
    const fitted = desktopPanelWidths(requested, viewport, bothOpen);
    element.style.setProperty("--sidebar-w", `${fitted.sidebar}px`);
    if (viewport >= 981) element.style.setProperty("--panel-w", `${fitted.right}px`);
    else element.style.removeProperty("--panel-w");

    if (!persist || !side || width === undefined) return;
    // Dragging against an existing limit must not replace a wider preference.
    if (width !== null && fitted[side] === desktopPanelWidths(saved, viewport, bothOpen)[side]) return;
    saved[side] = width === null ? undefined : fitted[side];
    try {
      if (width === null) localStorage.removeItem(keys[side]);
      else localStorage.setItem(keys[side], String(fitted[side]));
    } catch { /* Keep the in-memory choice when the browser blocks storage. */ }
  }, [bothOpen]);

  useLayoutEffect(() => {
    preferred.current = { sidebar: readWidth("sidebar"), right: readWidth("right") };
  }, []);
  useLayoutEffect(() => {
    const fit = () => setWidth();
    fit();
    window.addEventListener("resize", fit);
    return () => window.removeEventListener("resize", fit);
  }, [setWidth]);
  return { shell, setWidth };
}
