import { useEffect, useRef, useState } from "react";
import { Icon } from "../icons";
import type { Space } from "../protocol";
import { label, labels } from "../use-session-search";
import "./SessionSearch.css";

const shortcut = /Mac|iPhone|iPad|iPod/.test(navigator.platform) ? "⌘ F" : "Ctrl + F";
export function SmallIcon({ name }: { name: "compact" | "split" | "down" | "up" | "enter" | "clear" }) {
  const paths = {
    compact: "M6 9h12M6 14h7",
    split: "M11 4v16M6 9h1M6 13h1",
    down: "M6 9l6 6 6-6",
    up: "M6 15l6-6 6 6",
    enter: "M20 5v11H4m5-5-5 5 5 5",
    clear: "M8 8l8 8M8 16l8-8",
  };
  return (
    <svg
      width="18"
      height="18"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {["compact", "split"].includes(name) && <rect x="2.5" y="4" width="19" height="16" rx="3" />}
      {name === "clear" && <circle cx="12" cy="12" r="10" fill="currentColor" fillOpacity=".18" stroke="none" />}
      <path d={paths[name]} />
    </svg>
  );
}
export function SearchToolbar({
  onClose,
  space,
  onSpaceChange,
  open,
  disabled,
  onSearch,
}: {
  onClose: () => void;
  space: Space;
  onSpaceChange: (v: Space) => void;
  open: boolean;
  disabled: boolean;
  onSearch: () => void;
}) {
  const [pop, set] = useState(""),
    box = useRef<HTMLDivElement>(null),
    timer = useRef(0),
    trigger = useRef<HTMLButtonElement>(null);
  const menu = pop === "hover" || pop === "click";
  const cancel = () => clearTimeout(timer.current);
  const close = () => {
    cancel();
    set("");
  };
  useEffect(() => {
    if (!open) close();
  }, [open]);
  useEffect(() => {
    if (!pop) return;
    const outside = (e: Event) => {
      if (!box.current?.contains(e.target as Node)) close();
    };
    const key = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        close();
        if (menu) trigger.current?.focus();
      }
    };
    document.addEventListener("pointerdown", outside);
    document.addEventListener("focusin", outside);
    document.addEventListener("keydown", key);
    return () => {
      cancel();
      document.removeEventListener("pointerdown", outside);
      document.removeEventListener("focusin", outside);
      document.removeEventListener("keydown", key);
    };
  }, [pop, menu]);
  const keys = (e: React.KeyboardEvent) => {
    if (!["ArrowUp", "ArrowDown"].includes(e.key)) return;
    e.preventDefault();
    cancel();
    set("click");
    requestAnimationFrame(() => {
      if (!box.current) return;
      const opts = [...box.current.querySelectorAll<HTMLButtonElement>("[data-space]:not(:disabled)")],
        i = opts.indexOf(document.activeElement as HTMLButtonElement);
      opts[i === -1 ? (e.key === "ArrowUp" ? opts.length - 1 : 0) : (i + 1) % opts.length]?.focus();
    });
  };
  return (
    <div className="cc-find mode-row" data-lock-horizontal-swipe="" ref={box}>
      <div
        className="space-control"
        onKeyDown={keys}
        // Opening the drawer beneath a stationary pointer fires pointerenter.
        // Only a real hover movement should open the menu over session cards.
        onPointerMove={(e) => {
          if (e.pointerType === "mouse" && !e.buttons && matchMedia("(any-hover: hover)").matches) {
            cancel();
            if (!pop) set("hover");
          }
        }}
        onPointerLeave={(e) => {
          if (e.pointerType === "mouse" && pop === "hover") timer.current = setTimeout(close, 150);
        }}
      >
        <button
          id="spaceButton"
          ref={trigger}
          aria-haspopup="menu"
          aria-expanded={menu}
          onClick={(e) => {
            cancel();
            if (pop === "click") close();
            else {
              set("click");
              if (e.detail === 0)
                requestAnimationFrame(() =>
                  box.current?.querySelector<HTMLButtonElement>("[aria-checked=true]")?.focus(),
                );
            }
          }}
        >
          {label(space)}
          <SmallIcon name="down" />
        </button>
        {menu && (
          <div className="popup" id="spaces" role="menu" aria-label="切换空间">
            {(["work", "code"] as const).map((id) => (
              <button
                className="choice"
                key={id}
                role="menuitemradio"
                aria-checked={space === id}
                data-space={label(id)}
                disabled={id === "work" && disabled}
                onClick={() => {
                  close();
                  onSpaceChange(id);
                  trigger.current?.focus({ preventScroll: true });
                }}
              >
                <span>
                  <strong>{label(id)}</strong>
                  <small>
                    {id === "work"
                      ? disabled
                        ? "切到 Claude 或 Codex 后可用"
                        : "写作、整理和探索"
                      : "开发、调试和发布"}
                  </small>
                </span>
                {space === id ? (
                  <Icon name="check" size={19} />
                ) : id === "work" && disabled ? (
                  <Icon name="lock" size={16} />
                ) : null}
              </button>
            ))}
          </div>
        )}
      </div>
      <button
        id="find"
        className="icon"
        aria-label="搜索会话与消息"
        aria-keyshortcuts="Meta+F Control+F"
        title={"搜索会话与消息  " + shortcut}
        onClick={() => {
          close();
          onSearch();
        }}
      >
        <Icon name="search" size={20} />
      </button>
      <button
        type="button"
        id="collapseSidebar"
        className="icon"
        aria-label="收起"
        title="收起侧栏"
        onClick={() => {
          close();
          onClose();
        }}
      >
        <Icon name="chevrons-left" size={20} />
      </button>
    </div>
  );
}
export function SearchSettings({ style, setStyle, dismiss }: {
  style: keyof typeof labels;
  setStyle: (value: keyof typeof labels) => void;
  dismiss: () => void;
}) {
  return (
    <div className="cc-find search-setup">
      <div className="h spread">
        <h3>搜索窗口样式</h3>
        <kbd>{shortcut}</kbd>
      </div>
      <div className="styleOptions" role="group" aria-label="搜索窗口样式">
        {(["compact", "split"] as const).map((k) => (
          <button type="button" data-kind={k} key={k} aria-pressed={style === k} onClick={() => setStyle(k)}>
            <span className="mini">
              <span className="mini-window">
                <i />
                <i />
                <i />
                <i />
                {k === "split" && <em />}
              </span>
            </span>
            <span className="h spread">
              <strong>{labels[k]}</strong>
              <span className="radio" />
            </span>
            <small>{k === "compact" ? "单列结果，点选直接打开" : "先看上下文，再进入会话"}</small>
          </button>
        ))}
      </div>
      <div className="h spread settings-default">
        <span>适用于此浏览器</span>
        <button
          id="defaultStyle"
          type="button"
          title="按选中的样式打开搜索"
          className="primary"
          onClick={() => {
            dismiss();
            requestAnimationFrame(() => window.dispatchEvent(new Event("cc-open-search")));
          }}
        >
          <Icon name="search" size={16} />
          默认样式
        </button>
      </div>
    </div>
  );
}
