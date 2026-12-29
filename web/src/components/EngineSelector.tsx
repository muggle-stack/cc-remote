import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { ENGINE_LABELS, type Engine } from "../protocol";
import { EngineIcon } from "../icons";
import { ENGINE_SHORTCUTS, usesAltEngineShortcuts } from "../engine-shortcuts";

const EngineMenu = lazy(() => import("./EngineMenu"));
type MenuSource = "hover" | "click" | "keyboard";

export function EngineSelector({ engine, onChange }: {
  engine: Engine;
  onChange: (engine: Engine) => void;
}) {
  const button = useRef<HTMLButtonElement>(null);
  const [menu, setMenu] = useState<MenuSource | null>(null);
  const hoverTimer = useRef<number | undefined>(undefined);
  const cancelHover = useCallback(() => window.clearTimeout(hoverTimer.current), []);
  const altShortcuts = usesAltEngineShortcuts();
  useEffect(() => {
    const onBlur = () => {
      cancelHover();
      setMenu(current => current === "keyboard" ? current : null);
    };
    window.addEventListener("blur", onBlur);
    return () => {
      cancelHover();
      window.removeEventListener("blur", onBlur);
    };
  }, [cancelHover]);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229 || event.repeat || event.shiftKey) return;
      if (event.key === "Escape") cancelHover();
      if (altShortcuts
          ? !event.altKey || event.ctrlKey || event.metaKey
          : !(event.metaKey || event.ctrlKey) || event.altKey) return;
      const next = ENGINE_SHORTCUTS[Number(event.key) - 1];
      if (!next) return;
      // Harness navigation belongs to the app, even inside a modal or editor.
      // Capture before their key handlers; never submit or dismiss their work.
      event.preventDefault();
      event.stopPropagation();
      cancelHover();
      setMenu(null);
      if (next !== engine) onChange(next);
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [engine, onChange, altShortcuts, cancelHover]);
  const close = (restoreFocus: boolean) => {
    cancelHover();
    setMenu(null);
    if (restoreFocus && menu !== "hover") button.current?.focus();
  };
  const open = (keyboard: boolean) => {
    cancelHover();
    if (!keyboard) button.current?.blur();
    setMenu(keyboard ? "keyboard" : "click");
  };
  // React's pointer boundary includes the portaled menu as well as its trigger.
  return <span className="engine-selector"
    onPointerEnter={event => {
      if (event.pointerType !== "mouse") return;
      cancelHover();
      if (!menu && !event.buttons) hoverTimer.current = window.setTimeout(() => setMenu("hover"), 120);
    }}
    onPointerLeave={event => {
      if (event.pointerType !== "mouse") return;
      cancelHover();
      if (menu && menu !== "keyboard") hoverTimer.current = window.setTimeout(() => setMenu(null), 160);
    }}>
    <button ref={button} type="button" className="engine-toggle" aria-label="切换新会话引擎"
      aria-haspopup="menu" aria-expanded={menu !== null} title={menu ? undefined : "切换会话引擎"}
      onPointerDown={cancelHover}
      onClick={event => !menu || menu === "hover" ? open(event.detail === 0) : close(false)}
      onKeyDown={event => {
        if (event.key === "ArrowDown" || event.key === "ArrowUp") {
          event.preventDefault(); open(true);
        }
      }}>
      <span className="engine-label"><EngineIcon engine={engine} />
        <span className="engine-name">{ENGINE_LABELS[engine]}</span></span>
    </button>
    {menu !== null && <Suspense fallback={null}><EngineMenu engine={engine} anchor={button}
      keyboard={menu === "keyboard"} altShortcuts={altShortcuts} onClose={close} onSelect={(next, keyboard) => {
        close(keyboard);
        if (next !== engine) onChange(next);
      }} /></Suspense>}
  </span>;
}
