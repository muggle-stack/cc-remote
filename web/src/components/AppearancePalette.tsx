import { appearanceColors, appearancePaletteLabel, isCustomPalette, type AppearanceLook } from "../appearance";
import { THEME_PALETTES, type PaletteId, type ThemeEngine, type ThemeMode } from "../themes";
import { AppearanceSelect } from "./AppearanceSelect";

export function AppearancePalette({ engine, mode, look, onChange }: {
  engine: ThemeEngine; mode: ThemeMode; look: AppearanceLook; onChange: (preset?: PaletteId) => void;
}) {
  const custom = isCustomPalette(engine, mode, look);
  const palettes = THEME_PALETTES.filter(palette => palette.mode === mode);
  const swatches: { id?: PaletteId; name: string }[] = [{ name: "默认配色" }, ...palettes];
  return <div className="appearance-presets">
    <AppearanceSelect label="配色方案" value={custom ? undefined : look.preset}
      displayValue={appearancePaletteLabel(engine, mode, look)} width={280}
      onChange={preset => onChange(preset as PaletteId)}
      options={palettes.map(palette => {
        const colors = appearanceColors(engine, mode, { preset: palette.id });
        return { value: palette.id, label: palette.name, sample: <span className="appearance-palette-samples" aria-hidden="true">
          {[colors.background, colors.accent, colors.foreground].map((color, index) =>
            <i key={index} style={{ backgroundColor: color }} />)}
        </span> };
      })} />
    <div className="appearance-quick-picks" role="group" aria-label="快速配色">
      {swatches.map(({ id, name }) => <button key={name} type="button" aria-pressed={!custom && id === look.preset}
        aria-label={name} title={name} onClick={() => onChange(id)}>
        <span style={{ backgroundColor: appearanceColors(engine, mode, { preset: id }).accent }} />
      </button>)}
    </div>
  </div>;
}
