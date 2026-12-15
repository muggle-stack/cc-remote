import type { Engine } from "../protocol";
import { lazy, Suspense, useEffect, useRef, useState, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import { Icon } from "../icons";
import { SideChatIcon } from "./SideChatIcon";
import { DSH_SIDECHAT_UNAVAILABLE } from "../data";
import type { NotificationMode } from "../notification-mode";
import type { PushBindingState } from "../push";
import type { AppearanceController } from "../use-theme";

const ThemePicker = lazy(() => import("./ThemePicker"));

interface Props {
  engine: Engine;
  appearance: AppearanceController;
  boldText: boolean;
  onBoldText: (enabled: boolean) => void;
  onOpenUpdates?: () => void;
  updateAvailable?: boolean;
  currentVersion?: string;
  notificationMode: NotificationMode;
  notificationBinding: PushBindingState;
  notificationAvailable: boolean;
  notificationNative?: boolean;
  notificationError?: string;
  onNotificationMode: (mode: NotificationMode) => Promise<boolean>;
  onOpenUsageActivity: () => void;
  onOpenBtw?: () => void;
  onOpenPins?: () => void;
  onOpenTurnNavigation?: () => void;
  turnNavigationStatus?: string;
  onRetryTurnNavigation?: () => void;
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

const MODE_LABELS: Record<NotificationMode, string> = {
  off: "关闭",
  generic: "通用提醒",
  session: "显示会话名称",
};

export function HeaderMenu({
  engine,
  appearance,
  boldText,
  onBoldText,
  onOpenUpdates,
  updateAvailable = false,
  currentVersion,
  notificationMode,
  notificationBinding,
  notificationAvailable,
  notificationNative = false,
  notificationError = "",
  onNotificationMode,
  onOpenUsageActivity,
  onOpenBtw,
  onOpenPins,
  onOpenTurnNavigation,
  turnNavigationStatus,
  onRetryTurnNavigation,
  pinnedTurnCount = 0,
  onOpenViewer,
  onOpenFiles,
  onOpenArtifacts,
  onOpenDshTools,
  onOpenGeminiAuth,
  onLogout,
}: Props) {
  const triggerRef = useRef<HTMLButtonElement>(null);
  const cardRef = useRef<HTMLElement>(null);
  const firstRef = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const [themeOpen, setThemeOpen] = useState(false);
  const [page, setPage] = useState<"main" | "notifications">("main");
  const [changingMode, setChangingMode] = useState(false);
  const [position, setPosition] = useState<Position>({ top: 58, right: 8 });

  const close = () => setOpen(false);
  const show = () => {
    const rect = triggerRef.current?.getBoundingClientRect();
    if (rect) {
      setPosition({
        top: Math.min(rect.bottom + 8, window.innerHeight - 24),
        right: Math.max(8, window.innerWidth - rect.right),
      });
    }
    setPage("main");
    setOpen(true);
  };

  useEffect(() => {
    if (!open) return;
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
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const focusFrame = window.requestAnimationFrame(() => firstRef.current?.focus());
    return () => window.cancelAnimationFrame(focusFrame);
  }, [open, page]);

  const selectMode = async (mode: NotificationMode) => {
    if (changingMode || mode === notificationMode) return;
    setChangingMode(true);
    try {
      await onNotificationMode(mode);
    } finally {
      setChangingMode(false);
    }
  };

  const style = {
    "--header-menu-top": `${position.top}px`,
    "--header-menu-right": `${position.right}px`,
  } as CSSProperties;
  const bindingLabel = notificationMode === "off"
    ? "已关闭"
    : notificationError ? "推送未连接"
    : notificationBinding === "remote"
      ? notificationNative ? "鸿蒙推送" : "后台 Push"
      : notificationBinding === "binding"
        ? "正在同步"
        : notificationNative ? "推送未连接" : "页面后台提醒";

  return (
    <>
      <button ref={triggerRef} type="button" className="iconbtn header-menu-trigger"
        data-lock-horizontal-swipe onClick={() => open ? close() : show()}
        title="设置" aria-label="更多设置" aria-haspopup="dialog" aria-expanded={open}>
        <Icon name="settings" />
      </button>
      {open && typeof document !== "undefined" && createPortal(
        <div className="header-menu-scrim" data-lock-horizontal-swipe
          onClick={(event) => {
            if (event.target === event.currentTarget) close();
          }}>
          <section ref={cardRef} className={`header-menu-card${page === "main" ? " compact" : ""}`} style={style}
            role="dialog" aria-modal="true" aria-label="应用设置" tabIndex={-1}
            onPointerDown={(event) => event.stopPropagation()}>
            {page === "main" ? (
              <div className="header-menu-items">
                {engine === "dsh" && <button type="button" className="header-menu-item"
                  disabled aria-label="侧边聊天暂未开放" title={DSH_SIDECHAT_UNAVAILABLE}>
                  <SideChatIcon size={18} />
                  <b>侧边聊天 · 暂未开放</b>
                </button>}
                {onOpenBtw && <button ref={firstRef} type="button"
                  className="header-menu-item" aria-label="打开侧边聊天" onClick={() => {
                    close();
                    onOpenBtw();
                  }}>
                  <SideChatIcon size={18} />
                  <b>侧边聊天</b>
                  <Icon name="chevron-right" size={16} />
                </button>}
                {onOpenPins && <button ref={onOpenBtw ? undefined : firstRef} type="button"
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
                {(onOpenTurnNavigation || turnNavigationStatus) && <button type="button"
                  className={"header-menu-item" + (turnNavigationStatus ? "" : " header-menu-turn-navigation")}
                  disabled={appearance.turnNavigation && !onOpenTurnNavigation && !onRetryTurnNavigation}
                  onClick={() => {
                    if (onRetryTurnNavigation) onRetryTurnNavigation();
                    else {
                      close();
                      if (onOpenTurnNavigation) onOpenTurnNavigation();
                      else setThemeOpen(true);
                    }
                  }}>
                  <Icon name="history" size={18} />
                  <span><b>会话导航</b>{turnNavigationStatus && <small>{turnNavigationStatus}</small>}</span>
                  {(!appearance.turnNavigation || onOpenTurnNavigation || onRetryTurnNavigation) &&
                    <Icon name="chevron-right" size={16} />}
                </button>}
                {onOpenViewer && <button ref={onOpenBtw || onOpenPins ? undefined : firstRef} type="button" className="header-menu-item" onClick={() => {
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
                {onOpenGeminiAuth && <button ref={onOpenBtw || onOpenPins || onOpenViewer ? undefined : firstRef}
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
                {onOpenFiles && <button ref={onOpenBtw || onOpenPins || onOpenViewer || onOpenGeminiAuth ? undefined : firstRef} type="button"
                  className="header-menu-item" aria-label="打开会话文件" onClick={() => {
                    close();
                    onOpenFiles();
                  }}>
                  <Icon name="file-text" size={18} />
                  <b>会话文件</b>
                  <Icon name="chevron-right" size={16} />
                </button>}
                {engine === "codex" && <button ref={onOpenBtw || onOpenPins || onOpenViewer || onOpenFiles ? undefined : firstRef} type="button"
                  className="header-menu-item" onClick={() => {
                    close();
                    onOpenUsageActivity();
                  }}>
                  <Icon name="activity" size={18} />
                  <b>使用活动</b>
                  <Icon name="chevron-right" size={16} />
                </button>}
                <button ref={engine === "codex" || onOpenBtw || onOpenPins || onOpenViewer || onOpenGeminiAuth || onOpenFiles ? undefined : firstRef}
                  type="button" className="header-menu-item"
                  onClick={() => setPage("notifications")}>
                  <Icon name="notify" size={18} />
                  <b>通知</b>
                  <Icon name="chevron-right" size={16} />
                </button>
                <button type="button" className="header-menu-item"
                  onClick={() => { close(); setThemeOpen(true); }}>
                  <Icon name="palette" size={18} />
                  <b>外观</b>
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
            ) : (
              <>
                <header className="header-menu-title">
                  <button ref={firstRef} type="button" className="header-menu-back"
                    onClick={() => setPage("main")} aria-label="返回设置">
                    <Icon name="back" size={17} />
                  </button>
                  <b>会话通知</b>
                  <small>{bindingLabel}</small>
                </header>
                <p className="header-menu-help">
                  会话完成、失败、中断或需要你回答时发送通知。
                  通用提醒不会把会话名称或编号发送给 Push 服务；会话提醒可从通知精确打开对应对话。
                </p>
                {notificationNative && <p className="header-menu-help">
                  使用华为 Push Kit 发送系统通知；开启后会向华为提供设备推送标识及所选模式的通知内容。
                </p>}
                {notificationError && <p className="header-menu-warning">{notificationError}</p>}
                {!notificationAvailable && (
                  <p className="header-menu-warning">当前浏览器不支持系统通知。</p>
                )}
                <div className="header-menu-modes" role="radiogroup" aria-label="通知隐私模式">
                  {(["off", "generic", "session"] as const).map((mode) => (
                    <button key={mode} type="button" role="radio"
                      aria-checked={notificationMode === mode}
                      disabled={changingMode || (!notificationAvailable && mode !== "off")}
                      onClick={() => void selectMode(mode)}>
                      <span className="header-menu-radio" aria-hidden="true" />
                      <span>
                        <b>{MODE_LABELS[mode]}</b>
                        <small>{mode === "off"
                          ? "不发送系统通知"
                          : mode === "generic"
                            ? "仅提醒任务状态或等待回答，不显示会话名称"
                            : "显示安全截断的会话名称，并支持精确跳转"}</small>
                      </span>
                    </button>
                  ))}
                </div>
              </>
            )}
          </section>
        </div>,
        document.body,
      )}
      {themeOpen && <Suspense fallback={null}>
        <ThemePicker key={engine} engine={engine} appearance={appearance}
          boldText={boldText} onBoldText={onBoldText}
          onClose={() => setThemeOpen(false)} returnFocusRef={triggerRef} />
      </Suspense>}
    </>
  );
}
