import { useEffect, useMemo, useState } from "react";
import { assistantContinuations } from "./assistant-continuations.ts";
import type { Turn } from "./domain/conversation";
import { finalTextBlocks } from "./process-blocks.ts";
import type { Engine, Space } from "./protocol";

const EMPTY: PinnedTurn[] = [];

function accountPrefix(account: string | null): string {
  // A relay that uses one shared password retains its original bookmarks.
  return account === null ? "ccr:pinned-qa:v1:" : `ccr:pinned-qa:v2:${JSON.stringify(account)}:`;
}

export function turnPinScope(
  machineId: string, space: Space, engine: Engine, sid: string, account: string | null,
): string {
  return accountPrefix(account) + JSON.stringify([machineId, space, engine, sid]);
}

export interface PinnedTurn {
  key: string;
  ids: string[];
  prompt: string;
  reply: string;
  done: boolean;
  promptTruncated: boolean;
  answerTruncated: boolean;
}

function turnIds(turn: Turn): string[] {
  return [...new Set([turn.historyTurnId, turn.id, turn.clientMsgId]
    .filter((id): id is string => !!id))];
}

export function matchesPinnedTurn(pin: PinnedTurn, turn: Turn): boolean {
  return turnIds(turn).some(id => pin.ids.includes(id));
}

function pinSnapshot(turn: Turn, engine: Engine, prior?: PinnedTurn): PinnedTurn {
  const answerTruncated = !!turn.detailReasons?.includes("answer_truncated");
  const promptTruncated = !!turn.detailReasons?.includes("prompt_truncated");
  const answers = finalTextBlocks(turn.blocks)
    .filter(block => !block.background && block.delivery !== "async");
  const reply = assistantContinuations(turn.blocks, answers, engine).answers
    .map(block => block.text).join("\n\n");
  const keepPrompt = prior && (!turn.prompt || (promptTruncated && !prior.promptTruncated));
  const keepReply = prior?.reply && (!reply || (prior.done && (!turn.done
    || (answerTruncated && !prior.answerTruncated))));
  return {
    key: prior?.key ?? turn.id,
    ids: [...new Set([...(prior?.ids ?? []), ...turnIds(turn)])],
    prompt: (keepPrompt ? prior.prompt : turn.prompt) || "图片或附件",
    reply: keepReply ? prior.reply : reply,
    done: turn.done || prior?.done === true,
    promptTruncated: keepPrompt ? prior.promptTruncated : promptTruncated,
    answerTruncated: keepReply ? prior.answerTruncated : answerTruncated,
  };
}

function samePin(left: PinnedTurn, right: PinnedTurn): boolean {
  return left.key === right.key && left.prompt === right.prompt && left.reply === right.reply
    && left.done === right.done && left.promptTruncated === right.promptTruncated
    && left.answerTruncated === right.answerTruncated && left.ids.length === right.ids.length
    && left.ids.every((id, index) => id === right.ids[index]);
}

export function readPinnedTurns(scope: string | null, storage?: Pick<Storage, "getItem">): PinnedTurn[] {
  if (!scope) return EMPTY;
  try {
    const raw: unknown = JSON.parse((storage ?? localStorage).getItem(scope) ?? "[]");
    return Array.isArray(raw) ? raw.filter((pin): pin is PinnedTurn =>
      pin && typeof pin.key === "string" && typeof pin.prompt === "string"
      && typeof pin.reply === "string" && typeof pin.done === "boolean"
      && typeof pin.promptTruncated === "boolean" && typeof pin.answerTruncated === "boolean"
      && Array.isArray(pin.ids)
      && pin.ids.length > 0 && pin.ids.every((id: unknown) => typeof id === "string")) : EMPTY;
  } catch {
    return EMPTY;
  }
}

function write(scope: string, pins: PinnedTurn[]): void {
  if (pins.length) localStorage.setItem(scope, JSON.stringify(pins));
  else localStorage.removeItem(scope);
}

export function clearPinnedTurns(scope: string): void {
  try {
    localStorage.removeItem(scope);
  } catch { /* Storage may be unavailable in a private window. */ }
}

export function clearAccountPinnedTurns(account: string | null, storage?: Pick<Storage, "removeItem">): void {
  try {
    const local = storage ?? localStorage;
    const prefix = accountPrefix(account);
    for (const key of Object.keys(local)) {
      if (key.startsWith(prefix)) local.removeItem(key);
    }
  } catch { /* Storage may be unavailable in a private window. */ }
}

export function usePinnedTurns(scope: string | null, turns: Turn[], engine: Engine) {
  const [saved, setSaved] = useState(() => ({ scope, pins: readPinnedTurns(scope) }));
  if (saved.scope !== scope) setSaved({ scope, pins: readPinnedTurns(scope) });
  const pins = saved.scope === scope ? saved.pins : EMPTY;

  useEffect(() => {
    const onStorage = (event: StorageEvent) => {
      if (scope && (event.key === scope || event.key === null)) {
        setSaved({ scope, pins: readPinnedTurns(scope) });
      }
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [scope]);

  const current = useMemo(() => pins.map(pin => {
    const turn = turns.find(candidate => matchesPinnedTurn(pin, candidate));
    if (!turn) return pin;
    const projected = pinSnapshot(turn, engine, pin);
    return samePin(pin, projected) ? pin : projected;
  }), [pins, turns, engine]);

  useEffect(() => {
    if (!scope || !pins.length) return;
    // Refresh identities as the native prompt is bound, and write the final
    // answer once. Intermediate deltas are only projected in the open panel.
    const next = pins.map((pin, index) => {
      const update = current[index];
      if (!update.done) return update.ids.length === pin.ids.length ? pin : { ...pin, ids: update.ids };
      return update;
    });
    if (next.every((pin, index) => pin === pins[index])) return;
    try {
      // Another tab may have removed or added a pin before this render settled.
      const latest = readPinnedTurns(scope);
      const merged = latest.map(pin => {
        const at = pins.findIndex(before => before.key === pin.key);
        return at >= 0 && next[at] !== pins[at] && samePin(pins[at], pin) ? next[at] : pin;
      });
      if (merged.some((pin, index) => pin !== latest[index])) write(scope, merged);
      setSaved({ scope, pins: merged });
    } catch { /* Keep the saved bookmark and paint the live reply. */ }
  }, [scope, pins, current]);

  const update = (mutate: (current: PinnedTurn[]) => PinnedTurn[]): boolean => {
    if (!scope) return false;
    try {
      const next = mutate(readPinnedTurns(scope));
      write(scope, next);
      setSaved({ scope, pins: next });
      return true;
    } catch {
      return false;
    }
  };
  return {
    pins: current,
    toggle: (turn: Turn) => update(items => {
      const remaining = items.filter(pin => !matchesPinnedTurn(pin, turn));
      if (remaining.length !== items.length) return remaining;
      const pin = pinSnapshot(turn, engine);
      return [pin.done ? pin : { ...pin, reply: "" }, ...items];
    }),
    remove: (key: string) => update(items => items.filter(pin => pin.key !== key)),
  };
}

export function pinnedTurnsShortcut(event: KeyboardEvent, platform: string): boolean {
  if (!event.shiftKey || event.ctrlKey || event.repeat || event.isComposing
      || (event.code !== "KeyL" && event.key.toLowerCase() !== "l")) return false;
  if (/^(Mac|iPhone|iPad)/i.test(platform)) return event.metaKey && !event.altKey;
  return event.altKey && !event.metaKey;
}
