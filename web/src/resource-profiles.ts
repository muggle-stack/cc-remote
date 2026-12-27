import type { ResourceMode } from "./protocol.ts";

// These targets only affect recoverable, inactive content. Keep frame, viewer
// and attachment limits independent of browser preferences.
export const WEB_RESOURCE_PROFILES = {
  performance: { historyImages: 48, inlineImages: 24, runtimes: 64, previews: 8, prefetch: true },
  balanced:    { historyImages: 24, inlineImages: 12, runtimes: 24, previews: 3, prefetch: true },
  low_memory:  { historyImages: 12, inlineImages:  6, runtimes: 10, previews: 1, prefetch: false },
} satisfies Record<ResourceMode, object>;

const KEY = "cc-remote:browser-resource-mode";
const listeners = new Set<() => void>();
let current: ResourceMode | undefined;

function read(): ResourceMode {
  try {
    const value = localStorage.getItem(KEY);
    if (value && Object.hasOwn(WEB_RESOURCE_PROFILES, value)) return value as ResourceMode;
  } catch { /* Blocked storage still allows a tab-local selection. */ }
  return "performance";
}

export function browserResourceMode(): ResourceMode {
  return current ??= read();
}

function publish(mode: ResourceMode) {
  if (current === mode) return;
  current = mode;
  for (const listener of listeners) listener();
}

function onStorage(event: StorageEvent) {
  if ((event.key === KEY || event.key === null) && event.storageArea === localStorage) publish(read());
}

export function subscribeResourceMode(listener: () => void) {
  if (!listeners.size) window.addEventListener("storage", onStorage);
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (!listeners.size) window.removeEventListener("storage", onStorage);
  };
}

export function setBrowserResourceMode(mode: ResourceMode): boolean {
  let persisted = true;
  try { localStorage.setItem(KEY, mode); } catch { persisted = false; }
  publish(mode);
  return persisted;
}
