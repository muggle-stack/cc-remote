import { ENGINE_LABELS, isCodeOnlyEngine, type Engine, type Space } from "./protocol.ts";

export const LEGACY_SPACE_KEY = "cc_remote_space";
export const ENGINE_SPACES_KEY = "cc_remote_spaces_by_engine_v1";

export type EngineSpaces = Record<Engine, Space>;

export interface DeviceSurfacePreference {
  engine: Engine;
  space: Space;
  sid?: string;
}

interface ReadableStorage {
  getItem(key: string): string | null;
}

const normalizeSpace = (value: unknown): Space =>
  value === "work" ? "work" : "code";

export function readEngineSpaces(
  storage: ReadableStorage,
  currentEngine: Engine,
): EngineSpaces {
  const legacySpace = normalizeSpace(storage.getItem(LEGACY_SPACE_KEY));
  try {
    const saved = JSON.parse(storage.getItem(ENGINE_SPACES_KEY) ?? "null") as
      Partial<Record<Engine, unknown>> | null;
    if (saved) return {
      claude: normalizeSpace(saved.claude),
      codex: normalizeSpace(saved.codex),
      dsh: "code", antigravity: "code",
    };
  } catch { /* migrate malformed/legacy storage below */ }
  return {
    claude: currentEngine === "claude" ? legacySpace : "code",
    codex: currentEngine === "codex" ? legacySpace : "code",
    dsh: "code", antigravity: "code",
  };
}

export function rememberEngineSpace(
  spaces: EngineSpaces,
  engine: Engine,
  space: Space,
): EngineSpaces {
  return { ...spaces, [engine]: isCodeOnlyEngine(engine) ? "code" : space };
}

const deviceSurfaceKey = (account: string | null, machineId: string): string =>
  "cc_remote_device_surface_v1:" + JSON.stringify([account, machineId]);

export function readDeviceSurface(
  storage: ReadableStorage, account: string | null, machineId: string,
): DeviceSurfacePreference | undefined {
  try {
    const raw = JSON.parse(storage.getItem(deviceSurfaceKey(account, machineId)) ?? "null") as
      Partial<Record<keyof DeviceSurfacePreference, unknown>> | null;
    if (typeof raw?.engine !== "string" || !Object.hasOwn(ENGINE_LABELS, raw.engine)) return;
    const engine = raw.engine as Engine;
    const space = isCodeOnlyEngine(engine) ? "code" : normalizeSpace(raw.space);
    const sid = raw.space === space && typeof raw.sid === "string" && raw.sid
      && !raw.sid.startsWith("tmp-") ? raw.sid : undefined;
    return { engine, space, sid };
  } catch { return undefined; }
}

export function writeDeviceSurface(
  storage: Pick<Storage, "setItem">, account: string | null, machineId: string,
  surface: DeviceSurfacePreference,
): void {
  try { storage.setItem(deviceSurfaceKey(account, machineId), JSON.stringify(surface)); }
  catch { /* Keep the in-memory preference when storage is unavailable. */ }
}
