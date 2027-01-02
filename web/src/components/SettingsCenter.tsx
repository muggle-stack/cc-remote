import { useEffect, useRef, useState, type RefObject } from "react";
import { Icon } from "../icons";
import { ENGINE_LABELS, type Engine } from "../protocol";
import type { NotificationMode } from "../notification-mode";
import type { PushBindingState } from "../push";
import { APPEARANCE_FONTS, supportsProcessStyle, supportsQuestionHistory } from "../appearance";
import { THEME_PALETTES } from "../themes";
import { CenteredSheet } from "./CenteredSheet";
import { ENGINE_SHORTCUTS, usesAltEngineShortcuts } from "../engine-shortcuts";
import ThemePicker, { type ThemePickerProps, type AppearanceTab } from "./ThemePicker";
import { ResourceSettings, type ResourceDevice } from "./ResourceSettings";
import { SearchSettings } from "./SearchControls";
import { labels, useSearchStyle } from "../use-session-search";
import "./SettingsCenter.css";

interface NotificationProps {
  notificationMode: NotificationMode;
  notificationBinding: PushBindingState;
  notificationAvailable: boolean;
  notificationNative?: boolean;
  notificationError?: string;
  onNotificationMode: (mode: NotificationMode) => Promise<boolean>;
}

export interface SettingsProps extends ThemePickerProps, NotificationProps {
  onOpenDevices?: () => void;
  deviceLabel?: string;
  resourceDevice?: ResourceDevice;
  onOpenUpdates?: () => void;
  updateAvailable?: boolean;
  currentVersion?: string;
}

interface Props extends SettingsProps {
  initialPage?: Page;
  hasPins: boolean;
  hasBtw: boolean;
  changingMode: boolean;
  notificationFailed: boolean;
  onClose: () => void;
  returnFocusRef: RefObject<HTMLElement | null>;
}

const MODES = {
  off: "关闭",
  generic: "通用提醒",
  session: "显示会话名称",
};

function Notifications({ notificationMode: mode, notificationBinding: binding, notificationError: error,
  notificationAvailable: available, notificationNative: native, changingMode, notificationFailed,
  onNotificationMode }: Props) {
  const state = changingMode ? "正在同步" : mode === "off" ? "已关闭" : error ? "推送未连接"
    : binding === "remote" ? native ? "鸿蒙推送" : "后台 Push"
    : binding === "binding" ? "正在同步" : native ? "推送未连接" : "页面后台提醒";
  return <section className="settings-notifications">
    <h3>会话通知 <small role="status">{state}</small></h3>
    <p>会话完成、失败、中断或需要你回答时发送通知。</p>
    {native && <p>开启后，华为 Push Kit 会收到设备推送标识和所选模式的通知内容。</p>}
    <div className="settings-modes" role="radiogroup" aria-label="通知隐私模式" aria-busy={changingMode}>
      {(["off", "generic", "session"] as const).map(value => (
        <label key={value}>
          <input type="radio" name="notification-mode" value={value} checked={value === mode}
            disabled={changingMode || (!available && value !== "off")}
            onChange={() => void onNotificationMode(value)} />
          <span><b>{MODES[value]}</b><small>{value === "off" ? "不发送系统通知。"
            : value === "generic" ? "仅提醒任务状态，不向推送服务发送会话名称或编号。"
            : "显示截断后的会话名称，点击通知可直接打开对应会话。"}</small></span>
        </label>
      ))}
    </div>
    {(error || !available || notificationFailed) && <p role="alert">
      {error || (!available ? "当前浏览器不支持系统通知。" : "通知设置未更改，请检查通知权限和连接。")}
    </p>}
    <h3>通知预览</h3>
    <div className="settings-notice-preview" aria-live="polite">
      <Icon name="notify" size={21} />
      <span><b>{mode === "off" ? "通知已关闭" : mode === "session" ? "示例会话 · 项目构建" : "cc·remote"}</b>
        <small>{mode === "off" ? "此设备不会收到系统提醒。" : "任务已完成，点击查看。"}</small></span>
    </div>
  </section>;
}

function shortcuts({ engine, hasPins, hasBtw }: Props): [string, string, string][] {
  const mac = /^(Mac|iPhone|iPad)/i.test(navigator.platform);
  const mod = mac ? "⌘" : "Ctrl", alt = mac ? "⌥" : "Alt";
  const mode = engine === "codex" ? "切换协作模式" : engine === "antigravity" ? "切换当前模式" : "切换权限模式";
  const rows: [string, string, string][] = [
    ["输入", "聚焦输入框", "/"],
    ["输入", "发送消息或补充当前任务", "Enter"],
    ["输入", "换行", "Shift Enter"],
    ["输入", "运行时将草稿排队", "Tab"],
    ["输入", mode, "Shift Tab"],
    ["会话", "搜索会话与消息", mod + " F"],
    ["会话", "展开或收起会话栏", mod + " B"],
    ["会话", "查看最近的文件改动", mod + " Shift B"],
  ];
  if (hasPins) rows.push(["会话", "置顶问答", (mac ? mod : alt) + " Shift L"]);
  if (hasBtw) {
    rows.push(["会话", "展开或收起侧边聊天", mod + " Shift K"], ["会话", "切换侧聊居中显示", mod + " Shift E"]);
    if (engine === "dsh") rows.push(["会话", "新建侧边聊天", mod + " " + alt + " S"]);
  }
  const shortcut = usesAltEngineShortcuts() ? "Alt" : mod;
  ENGINE_SHORTCUTS.forEach((item, i) =>
    rows.push(["切换引擎", ENGINE_LABELS[item], shortcut + " " + (i + 1)]));
  rows.push(["设置", "打开设置", mod + " ,"], ["设置", "在设置中搜索", "/"], ["设置", "关闭当前窗口", "Esc"]);
  return rows;
}

function ShortcutList({ rows }: { rows: ReturnType<typeof shortcuts> }) {
  return rows.map(([group, label, keys], i) => <div key={label}>
    {rows[i - 1]?.[0] !== group && <h3>{group}</h3>}
    <div className="settings-command"><span>{label}</span>
      <span>{keys.split(" ").map(key => <kbd key={key}>{key}</kbd>)}</span>
    </div>
  </div>);
}

const categories = {
  search: { name: "搜索", icon: "search" },
  appearance: { name: "外观", icon: "palette" },
  notifications: { name: "通知", icon: "notify" },
  shortcuts: { name: "快捷键", icon: "keyboard" },
  resources: { name: "性能与资源", icon: "cpu" },
  devices: { name: "设备管理", icon: "devices" },
  about: { name: "关于与更新", icon: "info" },
};
type Page = keyof typeof categories;
type Entry = { page: Page; tab?: AppearanceTab; title?: string; keywords?: string; summary?: string };
const PHONE = "(max-width: 699px)";

function appearanceResults(engine: Engine): Entry[] {
  return [
    { page: "appearance", tab: "colors", title: "配色与字体",
      keywords: ["主题 外观 模式 深色 浅色 跟随系统 配色方案 背景色 强调色 文字色 自定义 HEX 恢复默认",
        ...Object.values(APPEARANCE_FONTS).map(font => font.label), ...THEME_PALETTES.map(palette => palette.name)].join(" ") },
    { page: "appearance", tab: "process", title: "会话与过程", keywords: "会话栏排布 舒展 紧凑 过程高度 限高 不限高 标题吸顶" +
      (supportsProcessStyle(engine) ? " 处理过程样式 经典 简洁" : "") +
      (supportsQuestionHistory(engine) ? " 顶栏 提问记录" : "") },
    { page: "appearance", tab: "reading", title: "阅读与输入", keywords: "加粗字体 会话导航 历史刻度 输入框 雪景" +
      (engine === "dsh" ? " 完成后保留全部回复" : "") },
  ];
}

export default function SettingsCenter(props: Props) {
  const { engine, appearance, onClose, onOpenDevices, onOpenUpdates, currentVersion } = props;
  const [narrow, setNarrow] = useState(() => window.matchMedia(PHONE).matches);
  const [page, setPage] = useState<Page | null>(props.initialPage ?? null);
  const [tab, setTab] = useState<AppearanceTab>("colors");
  const [query, setQuery] = useState("");
  const search = useRef<HTMLInputElement>(null);
  const [searchStyle, setSearchStyle] = useSearchStyle();
  const heading = useRef<HTMLHeadingElement>(null);
  const nav = useRef<HTMLElement>(null);
  const active = page ?? "appearance";
  const list = !narrow || !page;
  const detail = !narrow || !!page;
  const rows = shortcuts(props);
  const entries: Entry[] = [
    { page: "appearance", summary: appearance.choice === "system" ? "跟随系统" : appearance.mode === "dark" ? "深色" : "浅色" },
    { page: "search", keywords: "搜索窗口 快捷小窗 分栏预览 搜索样式", summary: labels[searchStyle] },
    { page: "notifications", summary: MODES[props.notificationMode],
      keywords: "会话通知 推送 消息 隐私 " + Object.values(MODES).join(" ") },
    { page: "shortcuts", keywords: rows.map(row => row.join(" ")).join(" ") },
    { page: "resources", keywords: "高性能 平衡 节省内存 运行设备 浏览器 图片缓存 回放 详情缓存 历史预取 后台预览 Claude Code 空闲回收 休眠" },
  ];
  if (onOpenDevices) entries.push({ page: "devices", keywords: "设备中心 主机 连接", summary: props.deviceLabel });
  if (onOpenUpdates || currentVersion) entries.push({ page: "about", keywords: "版本 检查更新 cc-remote", summary: currentVersion });
  const term = query.trim().toLowerCase();
  const visible = term ? [...appearanceResults(engine), ...entries.slice(1)].filter(entry =>
    [categories[entry.page].name, entry.title, entry.keywords, entry.summary].join(" ").toLowerCase().includes(term)) : entries;

  function open(entry: Entry) {
    if (entry.page === "devices") { onClose(); onOpenDevices?.(); return; }
    setPage(entry.page);
    setTab(entry.tab ?? "colors");
    setQuery("");
    if (narrow || term) requestAnimationFrame(() => heading.current?.focus({ preventScroll: true }));
  }

  useEffect(() => {
    const media = window.matchMedia(PHONE);
    const change = () => setNarrow(media.matches);
    media.addEventListener("change", change);
    return () => media.removeEventListener("change", change);
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || e.keyCode === 229 || e.ctrlKey || e.metaKey || e.altKey
          || e.key !== "/" || e.repeat || document.querySelector(".appearance-popover")) return;
      if (e.target instanceof HTMLElement && (e.target.matches("input,textarea,select") || e.target.isContentEditable)) return;
      e.preventDefault();
      if (narrow) setPage(null);
      requestAnimationFrame(() => search.current?.focus());
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [narrow]);

  return <CenteredSheet open viewport header={false} label="设置" onClose={onClose}
    maxWidth={846} maxHeight={narrow ? Infinity : 608} gutter={narrow ? 0 : 16}
    className="settings-center theme-picker" returnFocusRef={props.returnFocusRef}>
    {list && <aside className="settings-rail">
      <header><h2>设置</h2>{narrow && <Close onClose={onClose} />}</header>
      <label className="settings-search">
        <Icon name="search" size={16} />
        <input type="search" aria-label="搜索设置" placeholder="搜索设置" autoComplete="off"
          ref={search} value={query} onChange={e => setQuery(e.target.value)}
          onKeyDown={e => {
            if (e.nativeEvent.isComposing || e.keyCode === 229) return;
            if (e.key === "Enter" && visible.length) open(visible[0]);
            if (e.key === "Escape" && query) { e.preventDefault(); setQuery(""); }
          }} />
        {!query && <kbd>/</kbd>}
      </label>
      <nav ref={nav} aria-label="设置分类">
        {visible.map(entry => {
          const { page: id, title, summary } = entry;
          const { name, icon } = categories[id];
          const group = term ? "" : id === "appearance" ? "偏好设置" : id === "resources" ? "设备与服务" : id === "about" ? "系统" : "";
          return <div key={entry.tab ?? id}>
            {group && <small>{group}</small>}
            <button type="button" aria-label={title ?? name} data-page={id}
              aria-current={!term && !narrow && id === active ? "page" : undefined} onClick={() => open(entry)}>
              <Icon name={icon} size={18} />
              <span>{title ?? name}{title && <small>{name}</small>}</span>
              {narrow && <><em>{summary}</em><Icon name="chevron-right" size={15} /></>}
            </button>
          </div>;
        })}
        {!visible.length && <p role="status">未找到相关设置</p>}
      </nav>
    </aside>}
    {detail && <div className="settings-body">
      <header>
        {narrow && <button type="button" aria-label="返回设置" onClick={() => {
          setPage(null);
          requestAnimationFrame(() => nav.current?.querySelector<HTMLButtonElement>('[data-page="' + active + '"]')?.focus());
        }}><Icon name="back" /></button>}
        <h2 tabIndex={-1} ref={heading}>{categories[active].name}</h2>
        <Close onClose={onClose} />
      </header>
      {active === "appearance" && <ThemePicker {...props} tab={tab} onTab={setTab} />}
      {active !== "appearance" && <div className="settings-page" key={active}>
        {active === "search" && <SearchSettings style={searchStyle} setStyle={setSearchStyle} dismiss={onClose} />}
        {active === "resources" && <ResourceSettings device={props.resourceDevice} name={props.deviceLabel} />}
        {active === "notifications" && <Notifications {...props} />}
        {active === "shortcuts" && <ShortcutList rows={rows} />}
        {active === "about" && <>
          <h3>cc·remote</h3>
          <div className="settings-command"><span>当前网页版本</span><span>{currentVersion ?? "未知"}</span></div>
          {onOpenUpdates && <button className="settings-check" type="button"
            onClick={() => { onClose(); onOpenUpdates(); }}>
            <Icon name="sync" size={16} />检查更新{props.updateAvailable && <small>有新版本</small>}
          </button>}
        </>}
      </div>}
    </div>}
  </CenteredSheet>;
}

function Close({ onClose }: { onClose: () => void }) {
  return <button type="button" className="settings-close" aria-label="关闭设置" onClick={onClose}><Icon name="close" size={18} /></button>;
}
