import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import { Icon } from "../icons";
import { SideChatIcon } from "./SideChatIcon";
import { DSH_SIDECHAT_UNAVAILABLE } from "../data";
import { hasOtherOverlay, useHeaderMenu } from "../use-header-menu";
import type { NotificationMode } from "../notification-mode";
import type { SettingsProps } from "./SettingsCenter";

const SettingsCenter = lazy(() => import("./SettingsCenter"));

interface Props extends SettingsProps {
  onOpenUsageActivity: () => void;
  onOpenBtw?: () => void;
  dshSidechatProblem?: string;
  onOpenPins?: () => void;
  pinnedTurnCount?: number;
  onOpenViewer?: () => void;
  onOpenDshTools?: () => void;
  onOpenGeminiAuth?: () => void;
  onOpenArtifacts?: () => void;
  onOpenFiles?: () => void;
  onLogout: () => void;
}

interface Position {
  top: number;
  right: number;
}

export function HeaderMenu({
  engine,
  onOpenUpdates,
  updateAvailable = false,
  currentVersion,
  onNotificationMode,
  onOpenUsageActivity,
  onOpenBtw,
  dshSidechatProblem,
  onOpenPins,
  pinnedTurnCount = 0,
  onOpenViewer,
  onOpenFiles,
  onOpenArtifacts,
  onOpenDshTools,
  onOpenGeminiAuth,
  onLogout,
  ...settings
}: Props) {
  const triggerRef = useRef<HTMLButtonElement>(null);
  const cardRef = useRef<HTMLElement>(null);
  const { mode: panel, setMode: setPanel, hover, cancelHover } = useHeaderMenu<"menu" | "settings" | "search">(triggerRef);
  const modal = panel === "menu";
  const open = modal || panel === "hover";
  const [changingMode, setChangingMode] = useState(false);
  const [notificationFailed, setNotificationFailed] = useState(false);
  const [position, setPosition] = useState<Position>({ top: 58, right: 8 });

  const close = useCallback(() => setPanel(null), [setPanel]);
  const openSettings = useCallback(() => {
    setNotificationFailed(false);
    setPanel("settings");
  }, [setPanel]);
  useLayoutEffect(() => {
    if (!open) return;
    const rect = triggerRef.current?.getBoundingClientRect();
    if (rect) {
      setPosition({
        top: Math.min(rect.bottom + 8, window.innerHeight - 24),
        right: Math.max(8, window.innerWidth - rect.right),
      });
    }
  }, [open]);

  useEffect(() => {
    if (!modal) return;
    const trigger = triggerRef.current;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        close();
        return;
      }
      if (event.key !== "Tab") return;
      const focusable = Array.from(cardRef.current?.querySelectorAll<HTMLElement>(
        'button:not([disabled]),a[href],[tabindex]:not([tabindex="-1"])',
      ) ?? []).filter((element) => !element.hasAttribute("hidden"));
      if (focusable.length === 0) {
        event.preventDefault();
        cardRef.current?.focus();
        return;
      }
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && (document.activeElement === first
          || !cardRef.current?.contains(document.activeElement))) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("resize", close);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("resize", close);
      if (trigger && document.contains(trigger)) trigger.focus();
    };
  }, [modal, close]);

  useEffect(() => {
    if (!modal) return;
    const focusFrame = window.requestAnimationFrame(() =>
      cardRef.current?.querySelector<HTMLButtonElement>("button:not(:disabled)")?.focus());
    return () => window.cancelAnimationFrame(focusFrame);
  }, [modal]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "," || !(event.metaKey || event.ctrlKey) || event.shiftKey || event.altKey
          || event.defaultPrevented || event.isComposing || event.keyCode === 229 || event.repeat) return;
      if (!triggerRef.current?.getClientRects().length) return;
      if (hasOtherOverlay(cardRef.current)) return;
      event.preventDefault();
      openSettings();
    };
    const search = () => setPanel("search");
    window.addEventListener("cc-search-settings", search);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("cc-search-settings", search);
      window.removeEventListener("keydown", onKey);
    };
  }, [openSettings, setPanel]);

  const selectMode = async (mode: NotificationMode) => {
    if (changingMode || mode === settings.notificationMode) return false;
    setNotificationFailed(false);
    setChangingMode(true);
    try {
      const ok = await onNotificationMode(mode);
      setNotificationFailed(!ok);
      return ok;
    } catch {
      setNotificationFailed(true);
      return false;
    } finally {
      setChangingMode(false);
    }
  };

  const style = {
    "--header-menu-top": `${position.top}px`,
    "--header-menu-right": `${position.right}px`,
  } as CSSProperties;
  return (
    <>
      <button ref={triggerRef} type="button" className="iconbtn header-menu-trigger"
        data-lock-horizontal-swipe {...hover} onPointerDown={cancelHover}
        onClick={() => modal ? close() : setPanel("menu")}
        title={open ? undefined : "设置"} aria-label="更多设置" aria-haspopup="dialog" aria-expanded={open}>
        <Icon name="settings" />
      </button>
      {open && typeof document !== "undefined" && createPortal(
        <div className="header-menu-scrim" data-lock-horizontal-swipe style={style}
          data-hover={panel === "hover" || undefined} {...hover}
          onClick={(event) => {
            if (event.target === event.currentTarget) close();
          }}>
          <section ref={cardRef} className="header-menu-card compact"
            role={modal ? "dialog" : "group"} aria-modal={modal || undefined} aria-label="应用设置" tabIndex={-1}
            onPointerDown={(event) => event.stopPropagation()}>
            <div className="header-menu-items">
              {engine === "dsh" && !onOpenBtw && <button type="button" className="header-menu-item"
                disabled aria-label="侧边聊天暂不可用" title={dshSidechatProblem ?? DSH_SIDECHAT_UNAVAILABLE}>
                <SideChatIcon size={18} />
                <span><b>侧边聊天 · 暂不可用</b>
                  <small>{dshSidechatProblem ?? DSH_SIDECHAT_UNAVAILABLE}</small>
                </span>
              </button>}
              {onOpenBtw && <button type="button"
                className="header-menu-item" aria-label="打开侧边聊天" onClick={() => {
                  close();
                  onOpenBtw();
                }}>
                <SideChatIcon size={18} />
                <b>侧边聊天</b>
                <Icon name="chevron-right" size={16} />
              </button>}
              {onOpenPins && <button type="button"
                className="header-menu-item" aria-keyshortcuts="Meta+Shift+L Alt+Shift+L" aria-label={pinnedTurnCount
                  ? `置顶问答，${pinnedTurnCount} 条` : "置顶问答"} onClick={() => {
                  close();
                  onOpenPins();
                }}>
                <Icon name="pin" size={18} />
                <b>置顶问答</b>
                {pinnedTurnCount > 0 && <span className="header-menu-count" aria-hidden="true">{pinnedTurnCount}</span>}
                <Icon name="chevron-right" size={16} />
              </button>}
              {onOpenViewer && <button type="button" className="header-menu-item" onClick={() => {
                close();
                onOpenViewer();
              }}>
                <Icon name="monitor" size={18} />
                <b>远程预览</b>
                <Icon name="chevron-right" size={16} />
              </button>}
              {onOpenDshTools && <button type="button" className="header-menu-item" onClick={() => {
                close(); onOpenDshTools();
              }}><Icon name="sliders" size={18} /><b>DSH 会话工具</b><Icon name="chevron-right" size={16} /></button>}
              {onOpenGeminiAuth && <button
                type="button" className="header-menu-item" onClick={() => { close(); onOpenGeminiAuth(); }}>
                <Icon name="shield" size={18} />
                <b>Gemini 登录</b>
                <Icon name="chevron-right" size={16} />
              </button>}
              {onOpenArtifacts && <button type="button" className="header-menu-item" aria-label="打开 Artifacts" onClick={() => {
                close(); onOpenArtifacts();
              }}><Icon name="layers" size={18} />
                <b>Artifacts</b>
                <Icon name="chevron-right" size={16} />
              </button>}
              {onOpenFiles && <button type="button"
                className="header-menu-item" aria-label="打开会话文件" onClick={() => {
                  close();
                  onOpenFiles();
                }}>
                <Icon name="file-text" size={18} />
                <b>会话文件</b>
                <Icon name="chevron-right" size={16} />
              </button>}
              {engine === "codex" && <button type="button"
                className="header-menu-item" onClick={() => {
                  close();
                  onOpenUsageActivity();
                }}>
                <Icon name="activity" size={18} />
                <b>使用活动</b>
                <Icon name="chevron-right" size={16} />
              </button>}
              <button type="button" className="header-menu-item" aria-keyshortcuts="Meta+, Control+,"
                onClick={openSettings}>
                <Icon name="sliders" size={18} />
                <b>设置</b>
                <Icon name="chevron-right" size={16} />
              </button>
              {onOpenUpdates && <button type="button" className="header-menu-item"
                title={currentVersion ? `当前版本 ${currentVersion}` : undefined}
                onClick={() => { close(); onOpenUpdates(); }}>
                <Icon name="sync" size={18} />
                <b>检查更新</b>
                {updateAvailable && <span className="header-menu-indicator" aria-label="有新版本" title="有新版本" />}
                <Icon name="chevron-right" size={16} />
              </button>}
              <button type="button" className="header-menu-item danger"
                onClick={onLogout}>
                <Icon name="logout" size={18} />
                <b>退出登录</b>
              </button>
            </div>
          </section>
        </div>,
        document.body,
      )}
      {(panel === "settings" || panel === "search") && <Suspense fallback={null}>
        <SettingsCenter {...settings} initialPage={panel === "search" ? "search" : undefined} engine={engine} currentVersion={currentVersion}
          updateAvailable={updateAvailable} onOpenUpdates={onOpenUpdates}
          hasPins={!!onOpenPins} hasBtw={!!onOpenBtw}
          changingMode={changingMode} notificationFailed={notificationFailed}
          onNotificationMode={selectMode} onClose={close} returnFocusRef={triggerRef} />
      </Suspense>}
    </>
  );
}
