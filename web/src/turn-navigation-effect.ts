import type { TurnNavigationEffect } from "./appearance";

// The rail and the settings samples use the same profile. Distances are in
// rows, including the fraction of a row between the finger and its centre.
const shortTick = { width: 7, opacity: .6, backgroundColor: "var(--dim)" };
const longTick = { ...shortTick, width: 10 };
const selected = { width: 15, opacity: 1, backgroundColor: "var(--accent-ink)" };

export function turnTickStyle(effect: TurnNavigationEffect, distance: number, major = false) {
  const base = major ? longTick : shortTick;
  if (effect === "plain") return distance === 0 ? selected : base;
  if (distance >= 6) return base;

  // Fade the five-turn markers back in beyond the shoulder of the curve.
  const wide = effect === "wide";
  const spread = Math.exp(-.5 * (distance / (wide ? 2.12 : 1.78)) ** 2);
  const width = 7 + (wide ? 13 : 10) * spread + (base.width - 7) * Math.max(0, distance - 4) / 2;
  const tone = Math.exp(-.5 * (distance / 1.14) ** 2);
  // Blend from high contrast through the theme accent to the regular tick.
  // Keep a single colour mix: nested light-dark() can crash mobile WebKit.
  const t = Math.min(1, distance / .7);
  const ink = t < 1
    ? `color-mix(in srgb, var(--text) ${(76 * (1 - t * t * (3 - 2 * t))).toFixed(1)}%, var(--accent-ink))`
    : `color-mix(in srgb, var(--accent-ink) ${(100 * Math.exp(-.5 * ((distance - .7) / .85) ** 2)).toFixed(1)}%, var(--dim))`;
  return {
    width: Number(width.toFixed(2)),
    opacity: .6 + .4 * Math.sqrt(tone),
    backgroundColor: ink,
  };
}
