import { useEffect, useMemo, useState } from "react";
import { asyncQuestionKey, type AsyncQuestionEntry } from "./async-question-state";
import type { Space } from "./protocol";

export interface AsyncQuestionSource {
  account: string | null | undefined;
  machineId: string;
  space: Space;
  sessionId: string;
}

interface Dismissals {
  binding: string;
  keys: Set<string>;
  localOnly: boolean;
  verifiedActivation: symbol | null;
}

const ENDPOINT = "/api/async-question-dismissals";
const ACCOUNT_HEADER = "X-CC-Remote-Question-Account";
const REFRESH_MS = 5_000;

function dismissalKeys(body: unknown): Set<string> | null {
  if (!body || typeof body !== "object" || !("dismissed" in body)
      || !Array.isArray(body.dismissed)) return null;
  const keys = new Set<string>();
  for (const row of body.dismissed) {
    if (!Array.isArray(row) || row.length !== 2 || typeof row[0] !== "string"
        || !Number.isInteger(row[1]) || row[1] < 0 || row[1] >= 16) return null;
    keys.add(asyncQuestionKey(row[0], row[1]));
  }
  return keys;
}

export function useAsyncQuestionDismissals(
  source: AsyncQuestionSource | undefined,
  enabled: boolean,
  entries: readonly AsyncQuestionEntry[],
) {
  const [dismissals, setDismissals] = useState<Dismissals | null>(null);
  const { machineId, sessionId, space } = source ?? {};
  const url = useMemo(() => machineId && sessionId && space
    ? ENDPOINT + "?" + new URLSearchParams({ machine_id: machineId, session_id: sessionId, space })
    : null, [machineId, sessionId, space]);
  const account = source?.account === undefined ? null
    : encodeURIComponent(JSON.stringify(source.account));
  const binding = url && account !== null ? JSON.stringify([account, url]) : null;
  // A retained side chat keeps its known dismissals when hidden, but must
  // verify the current activation before displaying questions again.
  const activation = useMemo(() => enabled && binding ? Symbol() : null, [binding, enabled]);
  const current = dismissals?.binding === binding ? dismissals : null;
  const shouldRead = activation !== null && !current?.localOnly
    && entries.some(entry => !current?.keys.has(entry.key));

  useEffect(() => {
    if (!shouldRead || activation === null || !binding || !url || account === null) return;
    let inFlight: AbortController | null = null;
    const reload = () => {
      if (document.hidden || inFlight) return;
      const request = new AbortController();
      inFlight = request;
      const signal = AbortSignal.any([request.signal, AbortSignal.timeout(REFRESH_MS)]);
      void (async () => {
        try {
          const response = await fetch(url, {
            credentials: "same-origin", cache: "no-store", signal,
            headers: { [ACCOUNT_HEADER]: account },
          });
          const localOnly = response.status === 404;
          const keys = localOnly ? new Set<string>()
            : response.ok ? dismissalKeys(await response.json()) : null;
          if (!keys || signal.aborted) return;
          setDismissals(previous => {
            if (previous?.binding !== binding) return { binding, keys, localOnly, verifiedActivation: activation };
            // A stale read or temporary route loss cannot undo an ignore.
            if (localOnly) return previous;
            const added = [...keys].filter(key => !previous.keys.has(key));
            if (previous.verifiedActivation === activation && !previous.localOnly && !added.length) return previous;
            return { binding, keys: new Set([...previous.keys, ...added]), localOnly: false,
              verifiedActivation: activation };
          });
        } catch { /* Visibility, reconnect or the next check will retry. */ }
        finally { if (inFlight === request) inFlight = null; }
      })();
    };
    const visibilityChanged = () => {
      if (!document.hidden) {
        reload();
        return;
      }
      inFlight?.abort();
      inFlight = null;
      // A backgrounded PWA may miss a dismissal for hours. Revalidate before
      // showing its old dialog when it comes back to the foreground.
      setDismissals(previous => previous?.verifiedActivation === activation
        ? { ...previous, verifiedActivation: null } : previous);
    };
    visibilityChanged();
    // Reconcile another device's dismissal while a question is still pending.
    const timer = window.setInterval(reload, REFRESH_MS);
    document.addEventListener("visibilitychange", visibilityChanged);
    window.addEventListener("focus", reload);
    window.addEventListener("online", reload);
    return () => {
      inFlight?.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", visibilityChanged);
      window.removeEventListener("focus", reload);
      window.removeEventListener("online", reload);
    };
  }, [account, activation, binding, shouldRead, url]);

  async function dismiss(entry: AsyncQuestionEntry): Promise<boolean> {
    if (!source || current?.localOnly) return true;
    if (!current || !url || account === null) return false;
    try {
      const response = await fetch(url, {
        method: "PUT", credentials: "same-origin", cache: "no-store",
        headers: { [ACCOUNT_HEADER]: account, "Content-Type": "application/json" },
        body: JSON.stringify({ message_id: entry.messageId, index: entry.index }),
        signal: AbortSignal.timeout(10_000),
      });
      return response.status === 204;
    } catch { return false; }
  }

  const ready = !source || (activation !== null
    && (current?.localOnly === true || current?.verifiedActivation === activation));
  return { ready, keys: current?.keys, dismiss };
}
