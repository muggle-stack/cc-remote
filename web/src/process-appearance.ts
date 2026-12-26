import { createContext, useContext, type RefObject } from "react";
import { resolveProcessLayout, type AppearancePreferences, type ProcessStyle } from "./appearance";
import type { Engine } from "./protocol";

// Main chat, side chats and agent panels share preferences, but each timeline
// decides how to render based on its own engine.
interface ProcessPreferences {
  claudeStyle: ProcessStyle;
  codexStyle?: ProcessStyle;
  antigravityStyle?: ProcessStyle;
  keepReplies: boolean;
  preferences?: AppearancePreferences;
}

export function compactProcess(engine: Engine | undefined, prefs: ProcessPreferences) {
  return (engine === "claude" && prefs.claudeStyle === "grouped")
    || (engine === "codex" && prefs.codexStyle === "grouped")
    || (engine === "antigravity" && prefs.antigravityStyle === "grouped");
}

export const ProcessAppearance = createContext<ProcessPreferences>({
  claudeStyle: "classic", keepReplies: false,
});

// Keep a card open while it moves into another batch or PTC wrapper.
// Each mounted process viewport owns its own set.
export const OpenProcessTools = createContext<RefObject<Set<string>> | null>(null);

export function useProcessAppearance(engine: Engine | undefined) {
  const prefs = useContext(ProcessAppearance);
  const grouped = engine === "dsh" || compactProcess(engine, prefs);
  const { processHeight, processSticky } = resolveProcessLayout(engine && prefs.preferences?.[engine]);
  const full = grouped && processHeight === "full";
  return {
    grouped, full, sticky: full && processSticky,
    keepReplies: engine === "dsh" && prefs.keepReplies,
  };
}
