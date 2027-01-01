import { ENGINE_LABELS } from "../protocol";
import { EngineIcon } from "../icons";
import type { ThemeEngine } from "../themes";
import { APPEARANCE_FONTS, appearanceColors, colorContrast, isCustomPalette, supportsProcessStyle,
  type AppearanceColors } from "../appearance";
import type { AppearanceController } from "../use-theme";
import { turnTickStyle } from "../turn-navigation-effect";
import { AppearanceColor } from "./AppearanceColor";
import { AppearanceFont } from "./AppearanceFont";
import { AppearancePalette } from "./AppearancePalette";
import { AppearanceSessionLayout } from "./AppearanceSessionLayout";
import { ClaudeProcessPreview, ProcessHeightPicker } from "./ClaudeProcessPreview";
import "./ThemePicker.css";

export type AppearanceTab = "colors" | "process" | "reading";
export interface ThemePickerProps {
  engine: ThemeEngine;
  appearance: AppearanceController;
  turnNavigationStatus?: string;
  onRetryTurnNavigation?: () => void;
  boldText?: boolean;
  onBoldText?: (enabled: boolean) => void;
}

export default function ThemePicker({ engine, appearance, boldText, onBoldText, turnNavigationStatus,
  onRetryTurnNavigation, touchRail, tab, onTab }: ThemePickerProps & {
    touchRail: boolean; tab: AppearanceTab; onTab: (tab: AppearanceTab) => void;
  }) {
  const { choice, mode, look, colors, sessionLayout, selectTheme, updateLook, replaceLook, selectSessionLayout } = appearance;
  const custom = isCustomPalette(engine, mode, look);
  const baseColors = appearanceColors(engine, mode, { preset: look.preset });
  const lowContrast = colorContrast(colors.background, colors.foreground) < 4.5;
  const modeLabel = mode === "light" ? "浅色" : "深色";
  return <>
    <div className="theme-picker-intro" role="group" aria-label="外观选项">
      {([["colors", "配色与字体"], ["process", "会话与过程"], ["reading", "阅读与输入"]] as const)
        .map(([id, label]) => <button key={id} type="button" aria-pressed={tab === id}
          onClick={() => onTab(id)}>{label}</button>)}
      <span><EngineIcon engine={engine} size={16} />{ENGINE_LABELS[engine]}</span>
    </div>
    <div className="settings-page theme-picker-scroll" key={tab}>
      {tab === "colors" && <>
        <div className="appearance-mode-section">
          <div className="theme-basics" aria-label="外观模式">
            {(["system", "light", "dark"] as const).map(id => <button type="button" key={id}
              aria-label={id === "system" ? "跟随系统" : id === "light" ? "浅色" : "深色"}
              aria-pressed={choice === id} onClick={() => selectTheme(id)}>
              <span className={`appearance-miniature ${id}`} aria-hidden="true">
                <span className="appearance-mini-sidebar"><i /><i /><i /></span>
                <span className="appearance-mini-chat"><b /><i /><i /><span><b /></span></span>
              </span>
              <span>{id === "system" ? "跟随系统" : id === "light" ? "浅色" : "深色"}</span>
            </button>)}
          </div>
        </div>
        <p className="appearance-mode-help">正在调整{modeLabel}外观 · 浅色与深色分别记住配色</p>
        <div className="appearance-fields">
          <AppearancePalette key={`palette:${engine}:${mode}`} engine={engine} mode={mode} look={look}
            onChange={preset => updateLook({ preset, accent: undefined, background: undefined, foreground: undefined })} />
          <div className="appearance-colors">
            {([['accent', '强调色'], ['background', '背景色'], ['foreground', '文字色']] as const).map(([key, label]) =>
              <AppearanceColor key={`${engine}:${mode}:${look.preset ?? "classic"}:${key}`} label={label} value={colors[key]}
                onChange={value => {
                  if (value !== colors[key]) updateLook({ [key]: value === baseColors[key] ? undefined : value } as Partial<AppearanceColors>);
                }} onReset={() => updateLook({ [key]: undefined })} />)}
          </div>
          <AppearanceFont key={`font:${engine}:${mode}`} value={look.font ?? "system"}
            onChange={font => updateLook({ font })} />
        </div>
        <p className="appearance-help">{custom ? "手动调色后，自动标记为自定义。" : "点击色块选色，也可输入 HEX 色值。调整即时预览。"}</p>
        {lowContrast && <p className="appearance-contrast" role="status">文字与背景较接近，建议拉开明暗差距，便于阅读。</p>}
        <div className="appearance-preview" style={{ background: colors.background, color: colors.foreground,
          fontFamily: APPEARANCE_FONTS[look.font ?? "system"].stack }}>
          <span style={{ color: colors.accent }}><EngineIcon engine={engine} size={16} />{ENGINE_LABELS[engine]}</span>
          你好，有什么可以帮你？
        </div>
      </>}
      {tab === "process" && <>
        <AppearanceSessionLayout value={sessionLayout} onChange={selectSessionLayout} />
        {supportsProcessStyle(engine) && <ClaudeProcessPreview key={engine} engine={engine} appearance={appearance} />}
        {engine === "dsh" && <section className="proc-look" aria-label="处理过程">
          <ProcessHeightPicker appearance={appearance} />
        </section>}
      </>}
      {tab === "reading" && <>
        <section className="appearance-reading-section" aria-label="输入框效果">
          <h3>输入框效果</h3>
          <button type="button" className="header-menu-item" role="switch" aria-label="雪景"
            aria-checked={appearance.snowEffect} onClick={() => appearance.setSnowEffect(!appearance.snowEffect)}>
            <span><b>雪景</b><small>在 Code 输入框显示薄雪、霜纹和飘雪</small></span>
            <span className="header-menu-switch" aria-hidden="true" />
          </button>
        </section>
        <section className="appearance-reading-section" aria-label="阅读设置">
          <h3>阅读设置 <small>适用于所有引擎</small></h3>
          {onBoldText && <button type="button" className="header-menu-item" role="switch" aria-label="加粗字体"
            aria-checked={!!boldText} onClick={() => onBoldText(!boldText)}>
            <span><b>加粗字体</b><small>整页文字加粗，更易阅读</small></span>
            <span className="header-menu-switch" aria-hidden="true" />
          </button>}
          {engine === "dsh" && <button type="button" className="header-menu-item" role="switch" aria-label="完成后保留全部回复"
            aria-checked={appearance.processAppearance.keepReplies} onClick={() => appearance.setKeepReplies(!appearance.processAppearance.keepReplies)}>
            <span><b>完成后保留全部回复</b><small>保留中间回复，思考和工具详情仍然收起</small></span>
            <span className="header-menu-switch" aria-hidden="true" />
          </button>}
          <button type="button" className="header-menu-item" role="switch" aria-label="会话导航"
            aria-checked={appearance.turnNavigation} onClick={() => appearance.setTurnNavigation(!appearance.turnNavigation)}>
            <span><b>会话导航</b><small>在主会话和侧聊左侧显示历史刻度，手机滑动时浮现</small></span>
            <span className="header-menu-switch" aria-hidden="true" />
          </button>
          {appearance.turnNavigation && turnNavigationStatus && (
            <div className="appearance-navigation-status">
              <span role="status">{turnNavigationStatus}</span>
              {onRetryTurnNavigation && <button type="button" aria-label="重试会话导航" onClick={onRetryTurnNavigation}>重试</button>}
            </div>
          )}
          {touchRail && appearance.turnNavigation && <div className="appearance-navigation-gesture">
            <div className="proc-choice">
              <b>导航手势</b>
              <div className="proc-tabs" role="group" aria-label="导航手势">
                <button type="button" aria-pressed={!appearance.turnNavigationDrag}
                  onClick={() => appearance.setTurnNavigationDrag(false)}>点按预览</button>
                <button type="button" aria-pressed={appearance.turnNavigationDrag}
                  onClick={() => appearance.setTurnNavigationDrag(true)}>拖动预览</button>
              </div>
            </div>
            <p className="proc-note">{appearance.turnNavigationDrag
              ? "按住刻度上下拖动，越靠近两端翻得越快。松手后点卡片跳转。"
              : "上下滑动刻度条，轻点刻度预览，再点卡片跳转。"}</p>
            <h3>刻度效果</h3>
            <div className="appearance-tick-choices" role="group" aria-label="刻度效果">
              {([["plain", "原样"], ["gentle", "轻柔"], ["wide", "舒展"]] as const).map(([id, label]) =>
                <button key={id} type="button" className="appearance-layout-option"
                  aria-pressed={appearance.turnNavigationEffect === id}
                  onClick={() => appearance.setTurnNavigationEffect(id)}>
                  <span aria-hidden="true">
                    {[-4, -3, -2, -1, 0, 1, 2, 3, 4].map(row =>
                      <i key={row} style={turnTickStyle(id, Math.abs(row))} />)}
                  </span>
                  {label}
                </button>)}
            </div>
          </div>}
        </section>
      </>}
    </div>
    {tab === "colors" && <footer className="theme-picker-footer">
      <span>仅重置 {ENGINE_LABELS[engine]} 的{modeLabel}配色与字体</span>
      <button type="button" className="appearance-reset" onClick={() => replaceLook({})}>恢复默认</button>
    </footer>}
  </>;
}
