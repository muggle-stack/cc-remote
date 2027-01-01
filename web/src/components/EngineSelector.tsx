import { useEffect, useRef } from "react";
import { ENGINE_LABELS, type Engine } from "../protocol";
import { EngineIcon } from "../icons";
import { ENGINE_SHORTCUTS, usesAltEngineShortcuts } from "../engine-shortcuts";
import { useHeaderMenu } from "../use-header-menu";
import EngineMenu from "./EngineMenu";

export function EngineSelector({ engine, onChange }: {
  engine: Engine;
  onChange: (engine: Engine) => void;
}) {
  const button = useRef<HTMLButtonElement>(null);
  const { mode: menu, setMode: setMenu, hover, cancelHover } = useHeaderMenu<"click" | "keyboard">(button);
  const altShortcuts = usesAltEngineShortcuts();
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.isComposing || event.keyCode === 229 || event.repeat || event.shiftKey) return;
      if (altShortcuts
          ? !event.altKey || event.ctrlKey || event.metaKey
          : !(event.metaKey || event.ctrlKey) || event.altKey) return;
      const next = ENGINE_SHORTCUTS[Number(event.key) - 1];
      if (!next) return;
      // Harness navigation belongs to the app, even inside a modal or editor.
      // Capture before their key handlers; never submit or dismiss their work.
      event.preventDefault();
      event.stopPropagation();
      setMenu(null);
      if (next !== engine) onChange(next);
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [engine, onChange, altShortcuts, setMenu]);
  const close = (restoreFocus: boolean) => {
    setMenu(null);
    if (restoreFocus && menu !== "hover") button.current?.focus();
  };
  const open = (keyboard: boolean) => {
    if (!keyboard) button.current?.blur();
    setMenu(keyboard ? "keyboard" : "click");
  };
  // React's pointer boundary includes the portaled menu as well as its trigger.
  return <span className="engine-selector" {...hover}>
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
    {menu !== null && <EngineMenu engine={engine} anchor={button} mode={menu}
      altShortcuts={altShortcuts} onClose={close} onSelect={(next, keyboard) => {
        close(keyboard);
        if (next !== engine) onChange(next);
      }} />}
  </span>;
}
