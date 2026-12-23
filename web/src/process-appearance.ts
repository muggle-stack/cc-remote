import { createContext, useContext } from "react";
import type { ProcessStyle } from "./appearance";
import type { Engine } from "./protocol";

// Main chat, side chats and agent panels share preferences, but each timeline
// decides how to render based on its own engine.
export const ProcessAppearance = createContext<{ claudeStyle: ProcessStyle; keepReplies: boolean }>({
  claudeStyle: "classic", keepReplies: false,
});

export function useProcessAppearance(engine: Engine | undefined) {
  const { claudeStyle, keepReplies } = useContext(ProcessAppearance);
  return {
    grouped: engine === "dsh" || (engine === "claude" && claudeStyle === "grouped"),
    keepReplies: engine === "dsh" && keepReplies,
  };
}
