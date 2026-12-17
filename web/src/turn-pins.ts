import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { assistantContinuations } from "./assistant-continuations.ts";
import type { Turn } from "./domain/conversation";
import { finalTextBlocks } from "./process-blocks.ts";
import type { Engine } from "./protocol";
import type { NotificationRoute } from "./notification-route";
import type { TurnIdentity } from "./turn-navigation.ts";

const API = "/api/pinned-turns";
const EMPTY: PinnedTurn[] = [];
const PIN_ID = /^[a-f0-9]{32}$/;
const REFRESH_RETRY_DELAYS = [500, 1500];

function accountPrefix(account: string | null): string {
  return account === null ? "ccr:pinned-qa:v1:" : `ccr:pinned-qa:v2:${JSON.stringify(account)}:`;
}

export interface PinSource extends NotificationRoute {
  title: string;
}

interface PinSnapshot {
  key: string;
  ids: string[];
  prompt: string;
  reply: string;
  done: boolean;
  promptTruncated: boolean;
  answerTruncated: boolean;
}

export interface PinnedTurn extends PinSnapshot {
  id: string;
  source: PinSource;
  saved_at: number;
}

interface PinRefresh {
  base: PinnedTurn;
  snapshot: PinSnapshot;
  controller: AbortController;
  timer?: number;
  failed: boolean;
}

export function samePinSource(left: NotificationRoute | null, right: NotificationRoute): boolean {
  return left !== null && left.machine_id === right.machine_id && left.engine === right.engine
    && left.space === right.space && left.session_id === right.session_id;
}

function turnIds(turn: TurnIdentity): string[] {
  return [...new Set([turn.historyTurnId, turn.id, turn.clientMsgId]
    .filter((id): id is string => !!id))];
}

export function matchesPinnedTurn(pin: PinSnapshot, turn: TurnIdentity): boolean {
  return turnIds(turn).some(id => pin.ids.includes(id));
}

function wireSnapshot(snapshot: PinSnapshot): PinSnapshot {
  return {
    key: snapshot.key, ids: [...new Set([snapshot.key, ...snapshot.ids])].slice(0, 64),
    prompt: snapshot.prompt, reply: snapshot.reply, done: snapshot.done,
    promptTruncated: snapshot.promptTruncated, answerTruncated: snapshot.answerTruncated,
  };
}

function pinSnapshot(turn: Turn, engine: Engine, prior?: PinSnapshot): PinSnapshot {
  const answerTruncated = !!turn.detailReasons?.includes("answer_truncated");
  const promptTruncated = !!turn.detailReasons?.includes("prompt_truncated");
  const answers = finalTextBlocks(turn.blocks)
    .filter(block => !block.background && block.delivery !== "async");
  const reply = assistantContinuations(turn.blocks, answers, engine, turn).answers
    .map(block => block.text).join("\n\n");
  const keepPrompt = prior && (!turn.prompt || (promptTruncated && !prior.promptTruncated));
  const keepReply = prior?.reply && (!reply || (prior.done && (!turn.done
    || (answerTruncated && !prior.answerTruncated))));
  return wireSnapshot({
    key: prior?.key ?? turn.id,
    ids: [...(prior?.ids ?? []), ...turnIds(turn)],
    prompt: (keepPrompt ? prior.prompt : turn.prompt) || "图片或附件",
    reply: keepReply ? prior.reply : reply,
    done: turn.done || prior?.done === true,
    promptTruncated: keepPrompt ? prior.promptTruncated : promptTruncated,
    answerTruncated: keepReply ? prior.answerTruncated : answerTruncated,
  });
}

function sameSnapshot(left: PinSnapshot, right: PinSnapshot): boolean {
  return left.key === right.key && left.prompt === right.prompt && left.reply === right.reply
    && left.done === right.done && left.promptTruncated === right.promptTruncated
    && left.answerTruncated === right.answerTruncated && left.ids.length === right.ids.length
    && left.ids.every((id, index) => id === right.ids[index]);
}

function legacySnapshot(value: unknown): value is PinSnapshot {
  if (!value || typeof value !== "object") return false;
  const pin = value as Partial<PinSnapshot>;
  return typeof pin.key === "string" && pin.key.length > 0 && typeof pin.prompt === "string"
    && typeof pin.reply === "string" && typeof pin.done === "boolean"
    && typeof pin.promptTruncated === "boolean" && typeof pin.answerTruncated === "boolean"
    && Array.isArray(pin.ids) && pin.ids.length > 0 && pin.ids.every(id => typeof id === "string" && id.length > 0);
}

function legacySource(key: string): PinSource | null {
  const scope: unknown = JSON.parse(key);
  if (!Array.isArray(scope) || scope.length !== 4) return null;
  const [machine_id, space, engine, session_id] = scope;
  if (typeof machine_id !== "string" || !/^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$/.test(machine_id)
      || typeof session_id !== "string" || !session_id
      || (space !== "code" && space !== "work")
      || (engine !== "claude" && engine !== "codex" && engine !== "antigravity" && engine !== "dsh")) return null;
  return { machine_id, space, engine, session_id, title: "" };
}

async function pinRequest(account: string | null, path: string, options: RequestInit = {}): Promise<Response> {
  const { signal, ...rest } = options;
  const response = await fetch(API + path, {
    ...rest, credentials: "same-origin", cache: "no-store",
    signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(15000)]) : AbortSignal.timeout(15000),
    headers: { "X-CC-Remote-Pin-Account": encodeURIComponent(JSON.stringify(account)),
      ...(options.body ? { "Content-Type": "application/json" } : {}) },
  });
  if (!response.ok) throw new PinRequestError(response.status);
  return response;
}

class PinRequestError extends Error {
  readonly status: number;

  constructor(status: number) {
    super(`Pin request failed (${status})`);
    this.status = status;
  }
}

function canRetryPinRefresh(error: unknown): boolean {
  if (error instanceof PinRequestError) return error.status === 408 || error.status >= 500;
  return error instanceof TypeError || (error instanceof DOMException
    && (error.name === "TimeoutError" || error.name === "AbortError"));
}

function cancelPinRefresh(refresh: PinRefresh): void {
  window.clearTimeout(refresh.timer);
  refresh.controller.abort();
}

async function savedPin(response: Response): Promise<PinnedTurn | null> {
  const result = await response.json();
  if (result?.pin === null) return null;
  if (!validPin(result?.pin)) throw new Error("Invalid pin response");
  return result.pin;
}

export async function migrateLegacyPins(
  account: string | null, signal: AbortSignal, storage?: Storage,
): Promise<boolean> {
  const prefix = accountPrefix(account);
  let local: Storage;
  let keys: string[];
  try {
    local = storage ?? localStorage;
    keys = Object.keys(local).filter(key => key.startsWith(prefix));
  } catch { return true; }
  let success = true;
  for (const key of keys) {
    if (signal.aborted) return false;
    try {
      const raw = local.getItem(key);
      const source = legacySource(key.slice(prefix.length));
      const pins: unknown = raw === null ? [] : JSON.parse(raw);
      if (!source || !Array.isArray(pins) || !pins.every(legacySnapshot)) {
        success = false;
        continue;
      }
      for (const pin of pins.slice().reverse()) {
        await savedPin(await pinRequest(account, "", { method: "POST", signal,
          body: JSON.stringify({ source, snapshot: wireSnapshot(pin), importing: true }) }));
      }
      // A rollback or older open tab may have written new pins during import.
      if (!signal.aborted && local.getItem(key) === raw) local.removeItem(key);
    } catch { success = false; }
  }
  return success;
}

function orderedPins(pins: PinnedTurn[]): PinnedTurn[] {
  return pins.sort((left, right) => right.saved_at - left.saved_at || right.id.localeCompare(left.id));
}

function validPin(value: unknown): value is PinnedTurn {
  if (!legacySnapshot(value)) return false;
  const pin = value as Partial<PinnedTurn>;
  const source = pin.source;
  return typeof pin.id === "string" && PIN_ID.test(pin.id) && typeof pin.saved_at === "number"
    && !!source && typeof source.title === "string"
    && typeof source.machine_id === "string" && typeof source.session_id === "string"
    && (source.space === "code" || source.space === "work")
    && (source.engine === "claude" || source.engine === "codex" || source.engine === "dsh" || source.engine === "antigravity");
}

async function fetchPins(account: string | null, signal: AbortSignal): Promise<PinnedTurn[]> {
  const pins: PinnedTurn[] = [];
  let after = "";
  for (;;) {
    const response = await pinRequest(account, after ? `?after=${encodeURIComponent(after)}` : "", { signal });
    const page = await response.json();
    if (!Array.isArray(page?.pins) || !page.pins.every(validPin)
        || (page.next !== null && (typeof page.next !== "string" || !PIN_ID.test(page.next) || page.next <= after))) {
      throw new Error("Invalid pin list");
    }
    pins.push(...page.pins);
    if (page.next === null) return orderedPins(pins);
    after = page.next;
  }
}

export function usePinnedTurns(account: string | null | undefined, source: PinSource | null, turns: Turn[]) {
  const scope = useMemo(() => account === undefined ? null : { account }, [account]);
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const [saved, setSaved] = useState<{ scope: typeof scope; pins: PinnedTurn[] } | null>(null);
  const [failure, setFailure] = useState<{ scope: typeof scope; text: string } | null>(null);
  const [failedRefreshes, setFailedRefreshes] = useState(() => new Set<string>());
  const loading = useRef<AbortController | null>(null);
  const editRevision = useRef(0);
  const refreshes = useRef(new Map<string, PinRefresh>());
  const rejectedScope = useRef<typeof scope>(null);
  const pins = scope && saved?.scope === scope ? saved.pins : EMPTY;
  const sourcePins = useMemo(() => pins.filter(pin => samePinSource(source, pin.source)), [pins, source]);

  const rejectStaleAccount = useCallback((error: unknown): boolean => {
    if (!scope || scopeRef.current !== scope || !(error instanceof PinRequestError)
        || (error.status !== 401 && error.status !== 409)) return false;
    rejectedScope.current = scope;
    setSaved(null);
    setFailure({ scope, text: "登录状态已变化，重新登录后可查看置顶问答。" });
    return true;
  }, [scope]);

  const reload = useCallback(async () => {
    if (!scope) return;
    loading.current?.abort();
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 30000);
    loading.current = controller;
    const revision = editRevision.current;
    try {
      const migrated = await migrateLegacyPins(scope.account, controller.signal);
      const remote = await fetchPins(scope.account, controller.signal);
      if (scopeRef.current !== scope || controller.signal.aborted) return;
      rejectedScope.current = null;
      if (revision === editRevision.current) setSaved({ scope, pins: remote });
      setFailure(migrated ? null : { scope, text: "部分原有置顶尚未同步，重新打开面板可重试。" });
    } catch (error) {
      if (scopeRef.current === scope && loading.current === controller && !rejectStaleAccount(error)) {
        setFailure({ scope, text: "置顶问答暂不可用，重新打开面板可重试。" });
      }
    } finally {
      window.clearTimeout(timer);
    }
  }, [scope, rejectStaleAccount]);

  useEffect(() => {
    setFailedRefreshes(previous => previous.size ? new Set() : previous);
    if (!scope) {
      setSaved(null);
      setFailure(null);
      return;
    }
    void reload();
    const onFocus = () => void reload();
    window.addEventListener("focus", onFocus);
    const pending = refreshes.current;
    return () => {
      loading.current?.abort();
      loading.current = null;
      window.removeEventListener("focus", onFocus);
      for (const refresh of pending.values()) cancelPinRefresh(refresh);
      pending.clear();
    };
  }, [scope, reload]);

  const apply = useCallback((updated: PinnedTurn | null, previousId?: string) => {
    if (!scope || scopeRef.current !== scope || rejectedScope.current === scope) return;
    editRevision.current += 1;
    setSaved(current => {
      const existing = current?.scope === scope ? current.pins : EMPTY;
      // A delayed refresh response cannot recreate a pin removed locally.
      if (previousId && updated && !existing.some(pin => pin.id === previousId)) return current;
      const prior = updated && existing.find(pin => pin.id === updated.id);
      if (prior && prior.source.title === updated.source.title && sameSnapshot(prior, updated)) return current;
      const retained = existing.filter(pin => pin.id !== previousId && pin.id !== updated?.id);
      return { scope, pins: updated ? orderedPins([...retained, updated]) : retained };
    });
  }, [scope]);

  const discardRefresh = useCallback((id: string) => {
    const refresh = refreshes.current.get(id);
    if (!refresh) return;
    refreshes.current.delete(id);
    cancelPinRefresh(refresh);
    setFailedRefreshes(previous => {
      if (!previous.has(id)) return previous;
      const next = new Set(previous);
      next.delete(id);
      return next;
    });
  }, []);

  const loadedTurns = useMemo(() => pins.map(pin => samePinSource(source, pin.source)
    ? turns.find(turn => matchesPinnedTurn(pin, turn)) : undefined), [pins, source, turns]);
  const current = useMemo(() => pins.map((pin, index) => {
    const turn = loadedTurns[index];
    if (!turn) return pin;
    const projected = pinSnapshot(turn, pin.source.engine, pin);
    return sameSnapshot(pin, projected) ? pin : { ...pin, ...projected };
  }), [pins, loadedTurns]);

  useEffect(() => {
    if (!scope) return;
    if (refreshes.current.size) {
      const savedIds = new Set(pins.map(pin => pin.id));
      for (const id of refreshes.current.keys()) {
        if (!savedIds.has(id)) discardRefresh(id);
      }
    }

    const writeRefresh = (id: string, refresh: PinRefresh, attempt = 0) => {
      const signal = refresh.controller.signal;
      const active = () => scopeRef.current === scope && rejectedScope.current !== scope && !signal.aborted;
      if (!active()) return;
      refresh.timer = undefined;
      const sent = refresh.snapshot;
      void pinRequest(scope.account, `/${id}`, { method: "PATCH", signal, body: JSON.stringify(sent) })
        .then(savedPin).then(pin => {
          if (!active()) return;
          apply(pin, id);
          if (pin && !sameSnapshot(sent, refresh.snapshot) && !sameSnapshot(pin, refresh.snapshot)) {
            writeRefresh(id, refresh);
          } else {
            discardRefresh(id);
          }
        }).catch(error => {
          if (!active() || rejectStaleAccount(error)) return;
          const delay = REFRESH_RETRY_DELAYS[attempt];
          if (delay !== undefined && canRetryPinRefresh(error)) {
            refresh.timer = window.setTimeout(() => writeRefresh(id, refresh, attempt + 1), delay);
          } else {
            refresh.failed = true;
            setFailedRefreshes(previous => previous.has(id) ? previous : new Set([...previous, id]));
          }
        });
    };

    pins.forEach((before, index) => {
      const { id } = before;
      let refresh = refreshes.current.get(id);
      if (refresh && sameSnapshot(before, refresh.snapshot)) {
        discardRefresh(id);
        refresh = undefined;
      }
      const projected = current[index];
      const turn = loadedTurns[index];
      let snapshot: PinSnapshot | undefined;
      if (before !== projected && (projected.done || before.ids.length !== projected.ids.length)) {
        const latest = refresh && turn ? pinSnapshot(turn, before.source.engine, refresh.snapshot) : projected;
        snapshot = wireSnapshot(latest.done ? latest : { ...before, ids: latest.ids });
      }
      if (refresh) {
        // Keep queued content when the source turn is no longer in the current view.
        const changed = snapshot && !sameSnapshot(refresh.snapshot, snapshot);
        const reloaded = refresh.base !== before;
        refresh.snapshot = snapshot ?? refresh.snapshot;
        refresh.base = before;
        if (refresh.failed && (changed || reloaded)) {
          refresh.failed = false;
          writeRefresh(id, refresh);
        }
      } else if (snapshot) {
        const pending = { base: before, snapshot, controller: new AbortController(), failed: false };
        refreshes.current.set(id, pending);
        writeRefresh(id, pending);
      }
    });
  }, [scope, pins, current, loadedTurns, apply, discardRefresh, rejectStaleAccount]);

  const remove = async (id: string): Promise<boolean> => {
    if (!scope) return false;
    try {
      await pinRequest(scope.account, `/${id}`, { method: "DELETE" });
      if (scopeRef.current !== scope) return false;
      discardRefresh(id);
      apply(null, id);
      return true;
    } catch (error) { rejectStaleAccount(error); return false; }
  };

  return {
    pins: current, reload, remove,
    isPinned: (turn: TurnIdentity) => sourcePins.some(pin => matchesPinnedTurn(pin, turn)),
    ready: !!scope && saved?.scope === scope,
    loading: !!scope && saved?.scope !== scope && failure?.scope !== scope,
    error: failure?.scope === scope ? failure?.text ?? ""
      : pins.some(pin => failedRefreshes.has(pin.id)) ? "部分置顶问答尚未同步，重新打开面板可重试。" : "",
    toggle: async (turn: Turn): Promise<boolean> => {
      if (!scope || !source) return false;
      const previous = sourcePins.find(pin => matchesPinnedTurn(pin, turn));
      if (previous) return remove(previous.id);
      try {
        const snapshot = pinSnapshot(turn, source.engine);
        const pin = await savedPin(await pinRequest(scope.account, "", { method: "POST",
          body: JSON.stringify({ source, snapshot: snapshot.done ? snapshot : { ...snapshot, reply: "" } }) }));
        if (!pin) return false;
        apply(pin);
        return scopeRef.current === scope;
      } catch (error) { rejectStaleAccount(error); return false; }
    },
  };
}

export function pinnedTurnsShortcut(event: KeyboardEvent, platform: string): boolean {
  if (!event.shiftKey || event.ctrlKey || event.repeat || event.isComposing
      || (event.code !== "KeyL" && event.key.toLowerCase() !== "l")) return false;
  if (/^(Mac|iPhone|iPad)/i.test(platform)) return event.metaKey && !event.altKey;
  return event.altKey && !event.metaKey;
}
