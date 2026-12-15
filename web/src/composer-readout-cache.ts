import type { ContextReport, Engine } from "./protocol.ts";

export type ContextReadout = Pick<ContextReport, "total_tokens" | "max_tokens" | "percentage"
  | "session_tokens" | "session_percentage">;

/** Saved labels can paint immediately. Session commands still use live state. */
export interface ComposerReadout {
  model?: string;
  effort?: string;
  perm?: string;
  permissionProfile?: string;
  context?: ContextReadout;
}

const STORAGE_KEY = "cc_remote_composer_readout_v1";
const MAX_SESSIONS = 64;
type Entries = [string, unknown][];

function readEntries(storage: Pick<Storage, "getItem">): Entries {
  try {
    const raw = storage.getItem(STORAGE_KEY);
    if (!raw || raw.length > 256 * 1024) return [];
    const entries: unknown = JSON.parse(raw);
    return Array.isArray(entries) ? entries.slice(-MAX_SESSIONS).filter(entry =>
      Array.isArray(entry) && typeof entry[0] === "string") : [];
  } catch {
    return [];
  }
}

const label = (value: unknown): string | undefined =>
  typeof value === "string" && value.trim() && value.length <= 256 ? value : undefined;
const nonnegative = (value: unknown): number | undefined =>
  typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;

function contextReadout(raw: Partial<ContextReadout> | undefined): ContextReadout | undefined {
  const total = nonnegative(raw?.total_tokens);
  const max = nonnegative(raw?.max_tokens);
  const percentage = nonnegative(raw?.percentage);
  if (total === undefined || max === undefined || percentage === undefined) return;
  return {
    total_tokens: total, max_tokens: max, percentage,
    session_tokens: nonnegative(raw?.session_tokens),
    session_percentage: nonnegative(raw?.session_percentage),
  };
}

export function composerContextReadout(engine: Engine, report: ContextReport | null) {
  return report && report.available !== false
    && (engine !== "codex" || report.source === "native_estimate")
    ? contextReadout(report) : undefined;
}

function sanitizeReadout(value: unknown): ComposerReadout {
  const raw = value && typeof value === "object" ? value as ComposerReadout : {};
  return {
    model: label(raw.model), effort: label(raw.effort), perm: label(raw.perm),
    permissionProfile: label(raw.permissionProfile),
    context: contextReadout(raw.context),
  };
}

export function readComposerReadout(
  storage: Pick<Storage, "getItem">, key: string,
): ComposerReadout {
  return sanitizeReadout(readEntries(storage).find(entry => entry[0] === key)?.[1]);
}

export function saveComposerReadout(
  storage: Pick<Storage, "getItem" | "setItem">, key: string, state: ComposerReadout,
): void {
  const entries = readEntries(storage);
  const previous = sanitizeReadout(entries.find(entry => entry[0] === key)?.[1]);
  const current = sanitizeReadout(state);
  const model = current.model ?? previous.model;
  const sameModel = model === previous.model;
  const reading: ComposerReadout = {
    model,
    effort: current.effort ?? (sameModel ? previous.effort : undefined),
    perm: current.perm ?? previous.perm,
    permissionProfile: current.perm ? current.permissionProfile : previous.permissionProfile,
    context: model ? current.context ?? (sameModel ? previous.context : undefined) : undefined,
  };
  if (!reading.model && !reading.effort && !reading.perm) return;
  if (JSON.stringify(previous) === JSON.stringify(reading)) return;
  const retained = entries.filter(entry => entry[0] !== key).slice(1 - MAX_SESSIONS);
  try { storage.setItem(STORAGE_KEY, JSON.stringify([...retained, [key, reading]])); }
  catch { /* Browsing and live settings still work when storage is unavailable. */ }
}

export function clearComposerReadouts(storage: Pick<Storage, "removeItem">): void {
  try { storage.removeItem(STORAGE_KEY); }
  catch { /* Best-effort removal on logout. */ }
}
