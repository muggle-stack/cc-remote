import { createContext, useContext } from "react";
import type { ProcessStyle } from "./appearance";
import type { Engine } from "./protocol";

// Main chat, side chats and agent panels share preferences, but each timeline
// decides how to render based on its own engine.
interface ProcessPreferences {
  claudeStyle: ProcessStyle;
  codexStyle?: ProcessStyle;
  antigravityStyle?: ProcessStyle;
  keepReplies: boolean;
}

export function compactProcess(engine: Engine | undefined, prefs: ProcessPreferences) {
  return (engine === "claude" && prefs.claudeStyle === "grouped")
    || (engine === "codex" && prefs.codexStyle === "grouped")
    || (engine === "antigravity" && prefs.antigravityStyle === "grouped");
}

export const ProcessAppearance = createContext<ProcessPreferences>({
  claudeStyle: "classic", keepReplies: false,
});

export function useProcessAppearance(engine: Engine | undefined) {
  const prefs = useContext(ProcessAppearance);
  return {
    grouped: engine === "dsh" || compactProcess(engine, prefs),
    keepReplies: engine === "dsh" && prefs.keepReplies,
  };
}
