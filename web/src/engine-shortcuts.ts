// The selector, engine menu and settings reference must agree on numeric shortcuts.
export const ENGINE_SHORTCUTS = ["claude", "codex", "dsh", "antigravity"] as const;

export function usesAltEngineShortcuts() {
  return typeof navigator !== "undefined" && navigator.platform.startsWith("Linux")
    && !/Android|CrOS/.test(navigator.userAgent);
}
