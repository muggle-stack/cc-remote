import {
  useCallback, useContext, useLayoutEffect, useRef,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { RightPanelPresentation } from "../right-panel-presentation";
import type { PanelSide } from "../responsive-layout";
import { PanelWidthContext } from "../use-panel-width";

export function PanelResizer({ ariaLabel, side = "right" }: {
  ariaLabel: string; side?: PanelSide;
}) {
  const { expanded } = useContext(RightPanelPresentation);
  const setWidth = useContext(PanelWidthContext);
  const sidebar = side === "sidebar";
  const direction = sidebar ? 1 : -1;
  const desktop = sidebar ? "(min-width: 980px)" : "(min-width: 981px)";
  const drag = useRef<{
    pointerId: number; startX: number; startWidth: number; frame?: number;
  } | null>(null);

  const endDrag = useCallback(() => {
    const current = drag.current;
    if (!current) return;
    drag.current = null;
    if (current.frame !== undefined) cancelAnimationFrame(current.frame);
    document.documentElement.classList.remove("panel-resizing");
    return current;
  }, []);

  const cancel = useCallback(() => {
    if (endDrag()) setWidth();
  }, [endDrag, setWidth]);

  useLayoutEffect(() => {
    window.addEventListener("blur", cancel);
    window.addEventListener("resize", cancel);
    return () => {
      window.removeEventListener("blur", cancel);
      window.removeEventListener("resize", cancel);
      cancel();
    };
  }, [cancel, expanded]);

  const start = (event: ReactPointerEvent<HTMLButtonElement>) => {
    const panel = event.currentTarget.parentElement;
    if (!panel || drag.current || !event.isPrimary || event.button !== 0
        || !window.matchMedia(desktop).matches) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    drag.current = {
      pointerId: event.pointerId, startX: event.clientX,
      startWidth: panel.getBoundingClientRect().width,
    };
    document.documentElement.classList.add("panel-resizing");
    event.preventDefault();
  };
  const move = (event: ReactPointerEvent<HTMLButtonElement>) => {
    const current = drag.current;
    if (!current || current.pointerId !== event.pointerId) return;
    const width = current.startWidth + direction * (event.clientX - current.startX);
    if (current.frame !== undefined) cancelAnimationFrame(current.frame);
    current.frame = requestAnimationFrame(() => setWidth(side, width));
  };
  const finish = (event: ReactPointerEvent<HTMLButtonElement>) => {
    if (drag.current?.pointerId !== event.pointerId) return;
    const current = endDrag()!;
    const delta = event.clientX - current.startX;
    if (delta && window.matchMedia(desktop).matches) {
      setWidth(side, current.startWidth + direction * delta, true);
    } else setWidth();
  };
  const cancelPointer = (event: ReactPointerEvent<HTMLButtonElement>) => {
    if (drag.current?.pointerId === event.pointerId) cancel();
  };
  const keyDown = (event: ReactKeyboardEvent<HTMLButtonElement>) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    const width = event.currentTarget.parentElement?.getBoundingClientRect().width;
    if (!width) return;
    setWidth(side, width + direction * (event.key === "ArrowLeft" ? -24 : 24), true);
    event.preventDefault();
  };
  const reset = () => setWidth(side, null, true);

  if (expanded) return null;
  return <button type="button" className={sidebar ? "panel-resizer sidebar-resizer" : "panel-resizer"}
    aria-label={ariaLabel} aria-keyshortcuts="ArrowLeft ArrowRight"
    title={sidebar ? "左右拖动调整会话栏宽度，双击恢复默认" : "左右拖动调整面板宽度"}
    onPointerDown={start} onPointerMove={move} onPointerUp={finish}
    onPointerCancel={cancelPointer} onLostPointerCapture={cancelPointer}
    onDoubleClick={sidebar ? reset : undefined}
    onClick={event => { if (sidebar && event.detail === 0) reset(); }}
    onKeyDown={keyDown} />;
}
